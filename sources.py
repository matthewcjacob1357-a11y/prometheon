"""Discovery sources. Public search pages / free APIs only; robots.txt respected; per-domain rate limit; results cached.
Sites that block automated access, need a login, or show a captcha are skipped and listed in SKIPPED (never evaded)."""
import base64, ipaddress, json, os, re, socket, threading, time, urllib.parse, urllib.robotparser
import requests
from bs4 import BeautifulSoup
import db

UA = "Mozilla/5.0 (compatible; BrandGuard/1.0; brand-protection research; +https://brand-guard-rrja.onrender.com/about)"
CACHE_TTL = 6 * 3600
MIN_INTERVAL = 4.0  # seconds between requests to the same marketplace host
_last = {}
_robots = {}
_lock = threading.Lock()
S = requests.Session()
S.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.8"})

# Checked 2026-12-10 from a US datacenter IP. Re-test before enabling any of these.
SKIPPED = [
    ("KakoBuy (agent site)", "Cloudflare Turnstile challenge on every page; search is a JS app with no public results page"),
    ("LoloBuy (agent site)", "Search runs through a private app API behind a login-oriented JS app; no public results page"),
    ("Taobao", "robots.txt disallows /search for all crawlers"),
    ("Weidian", "Search page is a JS shell with no server-rendered results"),
    ("eBay (web search)", "robots.txt disallows /sch/ — use the eBay Browse API instead (needs free developer keys)"),
    ("DHgate", "Akamai 'Access Denied' (403) to automated requests"),
    ("Alibaba.com", "robots.txt disallows search; anti-bot 'punish' page"),
    ("Etsy", "403 + captcha"),
    ("Mercari", "403 to automated requests"),
    ("Depop", "403 to automated requests"),
    ("Poshmark", "robots.txt disallows /search"),
    ("Lazada / Shopee / Joom / Shein / Wish", "captcha / anti-bot challenge pages"),
    ("Walmart / Carousell", "robots.txt disallows search"),
    ("Yupoo", "Album search is a JS console app; no public results page"),
]


class Blocked(Exception):
    pass


def _robots_ok(url):
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    rp = _robots.get(base)
    if rp is None or time.time() - rp[1] > 86400:
        r = urllib.robotparser.RobotFileParser()
        try:
            resp = S.get(base + "/robots.txt", timeout=10)
            if resp.status_code >= 400:
                r.parse([])  # no robots file -> allowed
            else:
                r.parse(resp.text.splitlines())
        except requests.RequestException:
            r.parse([])
        rp = (r, time.time())
        _robots[base] = rp
    return rp[0].can_fetch(UA, url)


def _polite_wait(host):
    with _lock:
        wait = _last.get(host, 0) + MIN_INTERVAL - time.time()
        _last[host] = max(time.time(), _last.get(host, 0) + MIN_INTERVAL)
    if wait > 0:
        time.sleep(wait)


def fetch_page(url):
    if not _robots_ok(url):
        raise Blocked("disallowed by robots.txt")
    _polite_wait(urllib.parse.urlsplit(url).netloc)
    r = S.get(url, timeout=25)
    low = r.text[:200000].lower()
    if r.status_code in (401, 403, 429, 503) or "captcha" in low[:5000] or "/punish" in low[:20000]:
        raise Blocked(f"blocked (HTTP {r.status_code} / challenge page) — skipped")
    r.raise_for_status()
    return r.text


def cached(key, fn):
    row = db.one("SELECT body, at FROM http_cache WHERE ckey=?", (key,))
    if row and time.time() - row["at"] < CACHE_TTL:
        return json.loads(row["body"]), True
    val = fn()
    body = json.dumps(val)
    if db.IS_PG:
        db.x("INSERT INTO http_cache(ckey, body, at) VALUES(?,?,?) ON CONFLICT(ckey) DO UPDATE SET body=EXCLUDED.body, at=EXCLUDED.at",
             (key, body, time.time()))
    else:
        db.x("INSERT OR REPLACE INTO http_cache(ckey, body, at) VALUES(?,?,?)", (key, body, time.time()))
    return val, False


def _public_host(url):
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    try:
        for info in socket.getaddrinfo(p.hostname, None):
            ip = ipaddress.ip_address(info[4][0])
            if os.environ.get("LOCAL_DEV") and ip in ipaddress.ip_network("198.18.0.0/15"):
                continue  # sandbox DNS proxy used during local development only
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
                return False
    except (socket.gaierror, ValueError):
        return False
    return True


def fetch_image(url, max_bytes=6_000_000):
    """Download an image (SSRF-guarded: public hosts only, size-capped)."""
    if not _public_host(url):
        raise ValueError("image URL must be a public http(s) address")
    with S.get(url, timeout=20, stream=True, allow_redirects=True) as r:
        if not _public_host(r.url):
            raise ValueError("redirected to a non-public address")
        r.raise_for_status()
        buf = b""
        for chunk in r.iter_content(65536):
            buf += chunk
            if len(buf) > max_bytes:
                raise ValueError("image too large")
        return buf


def _money(s):
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*\.?\d*", s or "")]
    return (nums[0], nums[-1] if len(nums) > 1 else None) if nums else (None, None)


# ---------------- AliExpress (public search results page, server-rendered JSON) ----------------
def aliexpress(query, limit=30):
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    url = f"https://www.aliexpress.com/w/wholesale-{slug}.html"
    html = fetch_page(url)
    i = html.find("_init_data_= { data: ")
    if i < 0:
        raise Blocked("no server-rendered results (layout changed or challenge)")
    data, _ = json.JSONDecoder().raw_decode(html[i + len("_init_data_= { data: "):])
    items = (((data.get("data") or {}).get("root") or {}).get("fields") or {}).get("mods", {}).get("itemList", {}).get("content", [])
    out = []
    for it in items[:limit]:
        log = (it.get("trace") or {}).get("utLogMap") or {}
        pid = str(log.get("x_object_id") or it.get("productId") or "")
        if not pid:
            continue
        img = ((it.get("image") or {}).get("imgUrl") or "")
        if img.startswith("//"):
            img = "https:" + img
        sp = ((it.get("prices") or {}).get("salePrice") or {})
        out.append({
            "platform": "AliExpress", "item_id": pid, "url": f"https://www.aliexpress.com/item/{pid}.html",
            "title": ((it.get("title") or {}).get("displayTitle") or "").strip(),
            "price": sp.get("minPrice"), "price_max": None, "currency": sp.get("currencyCode") or "USD",
            "image_url": img, "seller_key": None, "seller_name": None, "seller_url": None,
        })
    return out


# ---------------- Made-in-China.com (public B2B search results, includes supplier) ----------------
def made_in_china(query, limit=30):
    slug = re.sub(r"[^A-Za-z0-9]+", "_", query).strip("_")
    url = f"https://www.made-in-china.com/products-search/hot-china-products/{slug}.html"
    soup = BeautifulSoup(fetch_page(url), "lxml")
    out = []
    for it in soup.select("div.products-item")[:limit]:
        a = it.select_one("h2.product-name a")
        if not a or not a.get("href"):
            continue
        href = a["href"]
        m = re.search(r"/product/([A-Za-z0-9]+)/", href)
        img = ""
        for im in it.select("img"):
            src = im.get("data-original") or im.get("data-src") or im.get("src") or ""
            if "image.made-in-china.com" in src:
                img = ("https:" + src) if src.startswith("//") else src
                break
        pr = it.select_one("strong.price")
        lo, hi = _money(pr.get_text(" ", strip=True) if pr else "")
        co = it.select_one(".company-name a")
        seller_url = co.get("href") if co else None
        seller_key = urllib.parse.urlsplit(seller_url).netloc.split(".")[0] if seller_url else None
        out.append({
            "platform": "Made-in-China", "item_id": m.group(1) if m else href, "url": href,
            "title": (a.get("title") or a.get_text(" ", strip=True)).strip(),
            "price": lo, "price_max": hi, "currency": "USD", "image_url": img,
            "seller_key": seller_key, "seller_name": co.get_text(strip=True) if co else None, "seller_url": seller_url,
        })
    return out


# ---------------- eBay Browse API (official, free developer tier; needs EBAY_CLIENT_ID / EBAY_CLIENT_SECRET) ----------------
_ebay_tok = {"t": None, "exp": 0}


def ebay_enabled():
    return bool(os.environ.get("EBAY_CLIENT_ID") and os.environ.get("EBAY_CLIENT_SECRET"))


def _ebay_token():
    if _ebay_tok["t"] and time.time() < _ebay_tok["exp"] - 60:
        return _ebay_tok["t"]
    auth = base64.b64encode(f"{os.environ['EBAY_CLIENT_ID']}:{os.environ['EBAY_CLIENT_SECRET']}".encode()).decode()
    r = requests.post("https://api.ebay.com/identity/v1/oauth2/token", timeout=20,
                      headers={"Authorization": f"Basic {auth}", "Content-Type": "application/x-www-form-urlencoded"},
                      data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"})
    r.raise_for_status()
    j = r.json()
    _ebay_tok.update(t=j["access_token"], exp=time.time() + int(j.get("expires_in", 7200)))
    return _ebay_tok["t"]


def ebay(query, limit=30):
    r = requests.get("https://api.ebay.com/buy/browse/v1/item_summary/search", timeout=20,
                     params={"q": query, "limit": min(limit, 50)},
                     headers={"Authorization": f"Bearer {_ebay_token()}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US"})
    r.raise_for_status()
    out = []
    for it in r.json().get("itemSummaries", []):
        s = it.get("seller") or {}
        out.append({
            "platform": "eBay", "item_id": it.get("itemId"), "url": it.get("itemWebUrl"), "title": it.get("title", ""),
            "price": float((it.get("price") or {}).get("value") or 0) or None, "price_max": None,
            "currency": (it.get("price") or {}).get("currency", "USD"),
            "image_url": (it.get("image") or {}).get("imageUrl", ""),
            "seller_key": s.get("username"), "seller_name": s.get("username"),
            "seller_url": f"https://www.ebay.com/usr/{s['username']}" if s.get("username") else None,
        })
    return out


def active_sources():
    src = [("AliExpress", aliexpress), ("Made-in-China", made_in_china)]
    if ebay_enabled():
        src.append(("eBay", ebay))
    return src
