"""Community lead sources: rep 'finds' catalogs, public Telegram channel previews, public Google Sheets and
(optionally) Reddit's official Data API. They yield *leads* — marketplace item IDs and store IDs that rep
communities link to — plus mention counts. Leads are then resolved to marketplace item pages where robots.txt
allows (Weidian item pages, 1688 offer pages). Taobao/Tmall item pages are robots-disallowed, so Taobao leads
keep the finds-site title/image only.  Same rules as sources.py: robots.txt, per-host delay, caching, no evasion."""
import html, json, os, re, time, urllib.parse
import requests
import sources
from sources import Blocked, fetch_page, cached

CNY_USD = float(os.environ.get("CNY_USD", "0.14"))
TELEGRAM_CHANNELS = [c.strip() for c in os.environ.get(
    "TELEGRAM_CHANNELS", "kakobuyfinds,cnfansofficial,weidianfinds,kakobuy_finds,oopbuyfinds").split(",") if c.strip()]
PUBLIC_SHEETS = [s.strip() for s in os.environ.get("PUBLIC_SHEETS", "1xQgcheMaXn8xw-9u6-ijNNf_z3-DWUClR4gZ5bX8-Q4").split(",") if s.strip()]
REDDIT_SUBS = ["FashionReps", "Repsneakers", "DesignerReps", "QualityReps", "RepBudgetSneakers", "1to1reps",
               "fashionreps2", "fashionrepsv2", "CoutureReps", "LuxuryReps", "Reps", "rep"]

# Checked 2026-12-10. Shown on the About page and in each scan's source status.
COMMUNITY_SKIPPED = [
    ("Reddit public .json / .rss / old.reddit", "robots.txt is 'Disallow: /' for all agents and .json returns 403; only the official "
     "Data API is allowed (enabled automatically once REDDIT_CLIENT_ID/SECRET are set)"),
    ("Reddit leads: Brave Search API / Mojeek API", "Brave needs a credit card and forbids storing results; Mojeek's API is paid and needs a card"),
    ("Reddit leads: Google Programmable Search JSON API", "closed to new customers and being shut down on 2027-01-01"),
    ("Reddit leads: Marginalia, public SearXNG instances", "Marginalia's public key is rate-limited (429) and doesn't index Reddit; SearXNG instances return 429/non-JSON and just re-scrape search engines"),
    ("Reddit leads: PullPush archive", "tested: works but data stops Oct 2026 and queries take ~26 s; Arctic Shift is fresher"),
    ("Reddit leads: monthly dumps (Academic Torrents / Arctic Shift)", "17+ GB per month of submissions alone (3.8 TB total) — too big for a free host"),
    ("Reddit leads: Bright Data Reddit datasets", "proxy-scraping of reddit.com (the subject of Reddit's lawsuits) and paid beyond 5,000 free credits; not used"),
    ("Reddit leads: Lemmy rep communities", "checked: a handful of tiny, near-empty communities (0-11 posts)"),
    ("Reddit Devvit apps", "an app only sees subreddits whose moderators install it"),
    ("Reddit via Wayback Machine", "not used: would sidestep Reddit's robots.txt / Public Content Policy (CDX API also timing out)"),
    ("FashionReps & agent Discords", "needs an official bot invited by a server admin; self-bots/user tokens are not used"),
    ("Kakobuy", "HTTP 451 / Cloudflare Turnstile; item pages are a JS app with no server-rendered data"),
    ("Oopbuy, CSSBuy", "Cloudflare Turnstile challenge"),
    ("Superbuy", "Cloudflare 'Just a moment' (403); robots.txt also disallows /page/search"),
    ("USFans, Basetao", "captcha pages"),
    ("Hoobuy, Mulebuy", "TLS error / timeouts to automated requests"),
    ("Lolobuy, Sugargoo, Joyagoo, MyCNBox, LoveGoBuy, Hipobuy, Litbuy, Orientdig, Eastmallbuy, Loongbuy, Itaobuy, Fishgoo",
     "JS-only apps: item and search data come from private APIs (no public API, sitemap items or server-rendered pages). "
     "Their item links are still decoded when they appear in community sources"),
    ("Taobao / Tmall item pages", "robots.txt 'Disallow: /' — Taobao leads keep the finds-site title and image"),
    ("DuckDuckGo site: search", "returns an anti-bot 'anomaly' page (HTTP 202); duckduckgo.com robots.txt disallows /html"),
    ("Bing Web Search API", "retired by Microsoft in 2025; no free replacement"),
    ("QCRadar", "Cloudflare Turnstile on pages"),
    ("rep.tools catalog API", "robots.txt disallows /api/ (homepage list + product pages are used instead)"),
]

# ---------- link extraction ----------
RX = [
    ("Weidian", re.compile(r"weidian\.com/(?:item\.html\?(?:[^\s\"'<>]*&)?itemI[dD]=|fastorder\.html\?itemid=)(\d{6,})", re.I)),
    ("Taobao", re.compile(r"(?:item\.taobao\.com|detail\.tmall\.com|world\.taobao\.com)/item\.htm\?(?:[^\s\"'<>]*&)?id=(\d{6,})", re.I)),
    ("1688", re.compile(r"(?:detail\.)?1688\.com/offer/(\d{6,})\.html", re.I)),
    ("Weidian", re.compile(r"/product/weidian/(\d{6,})", re.I)),
    ("Taobao", re.compile(r"/product/taobao/(\d{6,})", re.I)),
    ("1688", re.compile(r"/product/(?:1688|ali_1688)/(\d{6,})", re.I)),
]
SHOP_RX = re.compile(r"weidian\.com/\?userid=(\d{5,})", re.I)


def item_url(platform, iid):
    return {"Weidian": f"https://weidian.com/item.html?itemID={iid}", "Taobao": f"https://item.taobao.com/item.htm?id={iid}",
            "1688": f"https://detail.1688.com/offer/{iid}.html"}[platform]


def extract_links(text):
    """Return {(platform, item_id)} found in text, decoding agent links (url= params, percent-encoding)."""
    out, t = set(), text or ""
    for _ in range(3):  # agent links nest URL-encoded marketplace URLs
        t2 = urllib.parse.unquote(t)
        if t2 == t:
            break
        t = t + " " + t2
    for plat, rx in RX:
        for m in rx.finditer(t):
            out.add((plat, m.group(1)))
    return out


def lead(platform, iid, title, source, src_url, price_usd=None, image=None, shop_key=None, shop_name=None, context=None):
    return {"platform": platform, "item_id": str(iid), "title": (title or "").strip()[:300], "source": source,
            "source_url": src_url, "price": price_usd, "image_url": image, "shop_key": shop_key, "shop_name": shop_name,
            "context": (context or "")[:300]}


def _terms(s):
    return [w for w in re.split(r"[^a-z0-9]+", (s or "").lower()) if len(w) >= 3]


def matches(text, brand, name, keywords=""):
    """A lead is relevant when it names the brand and at least one model/keyword term (or brand only if no model terms)."""
    t = (text or "").lower()
    b = _terms(brand)
    if not b or not any(w in t for w in b):
        return False
    model = [w for w in _terms(name) + _terms(keywords) if w not in b and not w.isdigit() and w not in ("the", "and", "with")]
    return not model or any(w in t for w in model)


# ---------- sources ----------
def puroclassico(brand, name, keywords):
    """Public static catalog (catalog.js) behind puroclassico.com's rep spreadsheet. ~14k entries, cached 24 h."""
    def load():
        home = fetch_page("https://www.puroclassico.com/")
        parts = sorted(set(html.unescape(m) for m in re.findall(r'(/catalog\.js\?[^"\']+)', home)))
        items = []
        for p in parts[:6]:
            js = fetch_page("https://www.puroclassico.com" + p)
            for m in re.finditer(r"JSON\.parse\('(.*?)'\)\)", js, re.S):
                raw = m.group(1).encode().decode("unicode_escape").encode("latin-1").decode("utf-8", "ignore")
                for it in json.loads(raw):
                    items.append([it.get("platform"), it.get("id"), it.get("brand"), it.get("title"), it.get("price"), it.get("img"), it.get("qc")])
        return items
    items, _ = cached("puroclassico|catalog", load, ttl=86400)
    out = []
    plat = {"weidian": "Weidian", "taobao": "Taobao", "1688": "1688", "tmall": "Taobao"}
    for p, iid, br, title, price, img, qc in items:
        if p in plat and matches(f"{br} {title}", brand, name, keywords):
            if img and img.startswith("/"):
                img = "https://www.puroclassico.com" + img
            full = title if (br or "").lower() in (title or "").lower() else f"{br} {title}"
            out.append(lead(plat[p], iid, full, "Puroclassico spreadsheet", "https://www.puroclassico.com/spreadsheet",
                            round(price * CNY_USD, 2) if price else None, img, context=f"{qc or 0} QC photos"))
    return out


def kakofinds(brand, name, keywords):
    """kakofinds.net item sitemap: slugs carry the title and the Weidian item ID."""
    def load():
        xml = fetch_page("https://kakofinds.net/sitemaps/en-items-1.xml")
        return re.findall(r"<loc>(https://kakofinds\.net/item/([a-z0-9-]+)-(\d{6,})/)</loc>", xml)
    rows, _ = cached("kakofinds|sitemap", load, ttl=86400)
    out = []
    for url, slug, iid in rows:
        title = slug.replace("-", " ")
        if matches(title, brand, name, keywords):
            out.append(lead("Weidian", iid, title, "KakoFinds", url, image=f"https://kakofinds.net/i/{iid}-640.webp"))
    return out


def kakobuy_sheet(brand, name, keywords):
    """thekakobuyspreadsheet.com server-rendered search (/products?q=) with embedded catalog JSON."""
    q = f"{brand} {re.sub(re.escape(brand), '', name, flags=re.I).split()[0] if name.split() else ''}".strip()
    out = []
    for query in dict.fromkeys([q, brand]):
        def load(query=query):
            t = fetch_page("https://thekakobuyspreadsheet.com/products?q=" + urllib.parse.quote(query))
            i = t.find("window.__CATALOG_DATA__=")
            if i < 0:
                return []
            d, _ = json.JSONDecoder().raw_decode(t[i + len("window.__CATALOG_DATA__="):])
            return [[x.get("source"), x.get("externalId"), x.get("name"), x.get("price"), x.get("image"), x.get("seller"),
                     x.get("sellerUrl"), x.get("slug")] for x in d.get("items", [])]
        rows, _ = cached(f"kakobuysheet|{query.lower()}", load)
        for src, iid, nm, price, img, seller, surl, slug in rows:
            if src in ("weidian", "taobao", "1688") and iid and matches(nm, brand, name, keywords):
                m = SHOP_RX.search(surl or "")
                out.append(lead({"weidian": "Weidian", "taobao": "Taobao", "1688": "1688"}[src], iid, nm, "Kakobuy Spreadsheet",
                                f"https://thekakobuyspreadsheet.com/products/{slug}", price, img,
                                shop_key=m.group(1) if m else None, shop_name=seller))
        if out:
            break
    return out


def reptools(brand, name, keywords, max_pages=6):
    """rep.tools homepage product list (title + USD price), then matching product pages for the marketplace link."""
    def load():
        t = fetch_page("https://rep.tools/")
        rows = []
        for href, inner in re.findall(r'<a[^>]+href="(/product/[a-z-]+/[a-z]+\d+)"[^>]*>(.*?)</a>', t, re.S):
            txt = " ".join(re.sub(r"<[^>]+>", " ", inner).split())
            pm = re.search(r"\$([\d.]+)", txt)
            rows.append([href, re.sub(r"\$[\d.]+.*$", "", txt).strip(), float(pm.group(1)) if pm else None])
        return rows
    rows, _ = cached("reptools|home", load, ttl=86400)
    out = []
    for href, title, price in [r for r in rows if matches(r[1], brand, name, keywords)][:max_pages]:
        def page(href=href):
            return sorted(extract_links(fetch_page("https://rep.tools" + href)))
        links, _ = cached(f"reptools|{href}", page, ttl=86400)
        for plat, iid in links[:1]:
            out.append(lead(plat, iid, title, "rep.tools", "https://rep.tools" + href, price))
    return out


def telegram(brand, name, keywords):
    """Public channel web previews (t.me/s/<channel>?q=...). Only public channels; no login, no API keys."""
    out = []
    q = brand.split()[-1] if brand else name
    for ch in TELEGRAM_CHANNELS:
        def load(ch=ch):
            t = fetch_page(f"https://t.me/s/{ch}?q=" + urllib.parse.quote(q))
            posts = []
            for m in re.finditer(r'<div class="tgme_widget_message_wrap.*?data-post="([^"]+)"(.*?)</time>', t, re.S):
                post, body = m.group(1), m.group(2)
                txt = re.search(r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', body, re.S)
                text = html.unescape(re.sub(r"<[^>]+>", " ", txt.group(1))) if txt else ""
                hrefs = " ".join(html.unescape(h) for h in re.findall(r'href="([^"]+)"', body))
                img = re.search(r"background-image:url\('(https://cdn[^']+)'\)", body)
                posts.append([post, " ".join(text.split())[:400], hrefs, img.group(1) if img else None])
            return posts
        try:
            posts, _ = cached(f"telegram|{ch}|{q.lower()}", load)
        except Blocked:
            continue
        for post, text, hrefs, img in posts:
            if not matches(text, brand, name, keywords):
                continue
            pm = re.search(r"\$\s*([\d.]+)|([\d.]+)\s*\$", text.replace(". ", "."))
            price = float(pm.group(1) or pm.group(2)) if pm else None
            for plat, iid in sorted(extract_links(hrefs + " " + text)):
                out.append(lead(plat, iid, text[:160], f"Telegram @{ch}", f"https://t.me/{post}", price, img, context=text[:300]))
    return out


def google_sheets(brand, name, keywords):
    """Publicly shared Google Sheets via their CSV export. Cells that hold links as hyperlinks don't export the URL."""
    import csv, io
    out = []
    for sid in PUBLIC_SHEETS:
        def load(sid=sid):
            r = sources.S.get(f"https://docs.google.com/spreadsheets/d/{sid}/export?format=csv", timeout=25)
            if r.status_code != 200 or "text/csv" not in r.headers.get("content-type", ""):
                raise Blocked(f"sheet not public (HTTP {r.status_code})")
            return r.text
        try:
            body, _ = cached(f"sheet|{sid}", load, ttl=86400)
        except Blocked:
            continue
        for row in csv.reader(io.StringIO(body)):
            line = " ".join(row)
            if matches(line, brand, name, keywords):
                for plat, iid in extract_links(line):
                    out.append(lead(plat, iid, line[:160], "Google Sheet", f"https://docs.google.com/spreadsheets/d/{sid}"))
    return out


_reddit_tok = {"t": None, "exp": 0}


def reddit_enabled():
    return bool(os.environ.get("REDDIT_CLIENT_ID") and os.environ.get("REDDIT_CLIENT_SECRET"))


def reddit(brand, name, keywords):
    """Reddit official Data API (application-only OAuth). W2C posts + top-level comments; links and store IDs extracted."""
    ua = "web:prometheon:v1.0 (brand-protection research; +https://prometheon.onrender.com/about)"
    if not _reddit_tok["t"] or time.time() > _reddit_tok["exp"] - 60:
        r = requests.post("https://www.reddit.com/api/v1/access_token", auth=(os.environ["REDDIT_CLIENT_ID"], os.environ["REDDIT_CLIENT_SECRET"]),
                          data={"grant_type": "client_credentials"}, headers={"User-Agent": ua}, timeout=20)
        r.raise_for_status()
        j = r.json()
        _reddit_tok.update(t=j["access_token"], exp=time.time() + int(j.get("expires_in", 3600)))
    hdr = {"Authorization": f"bearer {_reddit_tok['t']}", "User-Agent": ua}
    q = f"{brand} {' '.join(_terms(name)[:2])}".strip()

    def load():
        r = requests.get(f"https://oauth.reddit.com/r/{'+'.join(REDDIT_SUBS)}/search", headers=hdr, timeout=25,
                         params={"q": q, "restrict_sr": 1, "sort": "new", "limit": 50, "raw_json": 1})
        r.raise_for_status()
        posts = []
        for c in r.json().get("data", {}).get("children", []):
            d = c["data"]
            posts.append([d.get("permalink"), d.get("title", ""), (d.get("selftext") or "") + " " + (d.get("url") or ""), d.get("subreddit")])
        return posts
    posts, _ = cached(f"reddit|{q.lower()}", load)
    out = []
    for perm, title, body, sub in posts:
        for plat, iid in extract_links(body):
            out.append(lead(plat, iid, title, f"Reddit r/{sub}", "https://www.reddit.com" + perm, context=title))
    return out


def community_sources():
    s = [("Puroclassico spreadsheet", puroclassico), ("KakoFinds", kakofinds), ("Kakobuy Spreadsheet", kakobuy_sheet),
         ("rep.tools", reptools), ("Telegram public channels", telegram), ("Public Google Sheets", google_sheets)]
    import reddit_leads  # imported here: reddit_leads imports this module
    s += [("Reddit (Arctic Shift)", reddit_leads.reddit_arctic), ("Reddit via search", reddit_leads.reddit_search)]
    if reddit_enabled():
        s.append(("Reddit (official API)", reddit))
    return s


# ---------- resolving leads to marketplace item pages ----------
def resolve_weidian(iid):
    t = fetch_page(item_url("Weidian", iid))
    m = re.search(r'id="__rocker-render-inject__" data-obj="([^"]*)"', t)
    if not m:
        raise Blocked("no server-rendered item data")
    dm = json.loads(html.unescape(m.group(1))).get("result", {}).get("default_model", {})
    ii, si = dm.get("item_info", {}), dm.get("shop_info", {})
    if not ii.get("item_id"):
        return None
    low = ii.get("itemLowPrice")
    return {"title": ii.get("item_name"), "price_cny": (int(low) / 100) if str(low).isdigit() else None,
            "image_url": ii.get("item_head"), "shop_key": str(si.get("shop_id") or ii.get("shop_id") or "") or None,
            "shop_name": si.get("shopName"), "shop_url": si.get("shop_url"), "sold": ii.get("soldText")}


def resolve_1688(iid):
    r = sources.S.get(item_url("1688", iid), timeout=20)
    if not sources._robots_ok(r.url):
        raise Blocked("robots.txt")
    t = r.content.decode("gbk", "ignore")
    title = re.search(r"<title>(.*?)</title>", t, re.S)
    comp = re.search(r'"companyName"\s*:\s*"([^"]{1,80})"', t)
    img = re.search(r'og:image" content="([^"]+)"', t)
    pr = re.search(r'[pP]rice"\s*:\s*"?([0-9.]+)', t)
    if not title or "login" in r.url:
        raise Blocked("login wall")
    return {"title": re.sub(r"-阿里巴巴$", "", title.group(1).strip()), "price_cny": float(pr.group(1)) if pr else None,
            "image_url": img.group(1) if img else None, "shop_key": comp.group(1) if comp else None,
            "shop_name": comp.group(1) if comp else None, "shop_url": None, "sold": None}


RESOLVERS = {"Weidian": resolve_weidian, "1688": resolve_1688}


def resolve(platform, iid):
    fn = RESOLVERS.get(platform)
    if not fn:
        return None
    try:
        val, _ = cached(f"resolve|{platform}|{iid}", lambda: fn(iid), ttl=3 * 86400)
        return val
    except Exception:
        return None
