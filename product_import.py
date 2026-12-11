"""Import product details (name, brand, price, official images) from an official product page URL.

Extraction order: schema.org Product JSON-LD -> Shopify product endpoint (.js/.json) -> OpenGraph/Twitter meta ->
microdata -> a light heuristic. Fetching is polite and safe: http/https on ports 80/443 only, public IPs only (checked
on every redirect hop), robots.txt respected, size/time limits, results cached. Sites that answer with 401/403/429/5xx or
a bot-challenge page are reported as blocked; there is no proxying, header spoofing or challenge solving.
"""
import ipaddress, json, os, re, socket, time, urllib.parse, urllib.robotparser
import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 "
      "Prometheon/1.0 (+https://prometheon.onrender.com/about)")
ROBOTS_AGENT = "Prometheon"
MAX_HTML = 3_000_000
MAX_JSON = 1_000_000
MAX_IMAGES = 6
TIMEOUT = (5, 12)
CACHE_TTL = 6 * 3600


class ImportError_(Exception):
    """Base: message is safe to show to the user."""


class Unsafe(ImportError_):
    pass


class Blocked(ImportError_):
    pass


class NoData(ImportError_):
    pass


# ---------------- safe fetching ----------------
def _ip_ok(ip):
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    if os.environ.get("LOCAL_DEV") and ip in ipaddress.ip_network("198.18.0.0/15"):
        return True  # sandbox DNS proxy used during local development only
    return ip.is_global and not ip.is_multicast


def check_url(url):
    """Raise Unsafe unless url is http(s) on a standard port and every resolved address is public."""
    try:
        p = urllib.parse.urlsplit(url)
        port = p.port
    except ValueError:
        raise Unsafe("That doesn't look like a valid web address.")
    if p.scheme not in ("http", "https") or not p.hostname:
        raise Unsafe("Only http(s) product page links are supported.")
    if p.username or p.password:
        raise Unsafe("Links with embedded credentials aren't supported.")
    if port not in (None, 80, 443):
        raise Unsafe("Only standard web ports (80/443) are supported.")
    try:
        infos = socket.getaddrinfo(p.hostname, port or (443 if p.scheme == "https" else 80), proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise Unsafe("Couldn't find that website (DNS lookup failed).")
    if not infos:
        raise Unsafe("Couldn't find that website.")
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            raise Unsafe("Couldn't resolve that website to a public address.")
        if not _ip_ok(ip):
            raise Unsafe("That address points to a private or internal network, so it can't be fetched.")


def _http(url, accept, max_bytes, session=None):
    """GET with manual redirect handling (each hop re-validated). Returns (status, final_url, headers, body_bytes)."""
    s = session or requests
    headers = {"User-Agent": UA, "Accept": accept, "Accept-Language": "en-US,en;q=0.8"}
    for _ in range(6):
        check_url(url)
        try:
            r = s.get(url, headers=headers, timeout=TIMEOUT, stream=True, allow_redirects=False)
        except requests.exceptions.SSLError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise ImportError_("The site's security certificate couldn't be verified.")
            raise Blocked(BLOCK_MSG.format(host=urllib.parse.urlsplit(url).hostname, status="a dropped connection"))
        except requests.exceptions.RequestException:
            raise ImportError_("The site didn't respond in time.")
        try:
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
                url = urllib.parse.urljoin(url, r.headers["Location"])
                continue
            buf = bytearray()
            for chunk in r.iter_content(65536):
                buf += chunk
                if len(buf) > max_bytes:
                    break
            return r.status_code, url, r.headers, bytes(buf[:max_bytes])
        finally:
            r.close()
    raise ImportError_("Too many redirects.")


_robots = {}


def robots_allows(url, session=None):
    p = urllib.parse.urlsplit(url)
    base = f"{p.scheme}://{p.netloc}"
    ent = _robots.get(base)
    if ent is None or time.time() - ent[1] > 86400:
        rp = urllib.robotparser.RobotFileParser()
        try:
            status, _, _, body = _http(base + "/robots.txt", "text/plain", 500_000, session)
        except Unsafe:
            raise
        except ImportError_:
            status, body = 404, b""  # unreachable robots.txt: treat like "none"
        if status >= 500:
            raise Blocked("The site's robots.txt couldn't be read (server error), so Prometheon didn't fetch the page.")
        rp.parse(body.decode("utf-8", "replace").splitlines() if status < 400 else [])
        ent = (rp, time.time())
        _robots[base] = ent
    path = (p.path or "/") + (("?" + p.query) if p.query else "")
    return ent[0].can_fetch(ROBOTS_AGENT, url) and ent[0].can_fetch(ROBOTS_AGENT, base + path)


BLOCK_MARKERS = ("just a moment...", "attention required! | cloudflare", "cf-chl", "px-captcha", "captcha-delivery",
                 "access denied", "are you a robot", "verify you are a human", "_incapsula_", "akamai")


def _looks_blocked(status, body):
    if status in (401, 403, 407, 429, 503):
        return True
    if status == 200 and len(body) < 60000:
        low = body[:20000].decode("utf-8", "replace").lower()
        title = re.search(r"<title[^>]*>(.*?)</title>", low, re.S)
        t = title.group(1) if title else ""
        if any(m in t for m in ("just a moment", "access denied", "attention required", "robot", "captcha")):
            return True
        if any(m in low for m in ("cf-chl", "px-captcha", "captcha-delivery", "_incapsula_")) and "application/ld+json" not in low:
            return True
    return False


BLOCK_MSG = ("{host} blocked the automated fetch (HTTP {status} or a bot-check page). Prometheon doesn't try to get around "
             "that, so please enter the details manually (or paste direct image URLs).")


def fetch_html(url, session=None):
    if not robots_allows(url, session):
        raise Blocked("That site's robots.txt asks automated tools not to fetch this page, so please enter the details manually.")
    status, final, headers, body = _http(url, "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5", MAX_HTML, session)
    host = urllib.parse.urlsplit(final).hostname
    if _looks_blocked(status, body):
        raise Blocked(BLOCK_MSG.format(host=host, status=status))
    if status == 404 or status == 410:
        raise NoData("That page wasn't found (404). Check the link.")
    if status >= 400:
        raise ImportError_(f"The site returned an error (HTTP {status}).")
    ctype = (headers.get("Content-Type") or "").lower()
    if ctype and "html" not in ctype and "xml" not in ctype:
        raise NoData("That link isn't a web page (it returned " + ctype.split(";")[0] + "). Paste the product page link.")
    return body, final


# ---------------- parsing helpers ----------------
CUR_SYMBOLS = {"$": "USD", "US$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "₩": "KRW", "A$": "AUD", "C$": "CAD", "CA$": "CAD",
               "₹": "INR", "CHF": "CHF", "CHF.": "CHF"}


def parse_price(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v > 0 else None
    s = re.sub(r"[^\d.,]", "", str(v))
    if not re.search(r"\d", s):
        return None
    s = s.strip(".,")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".") if re.search(r",\d{1,2}$", s) and s.count(",") == 1 else s.replace(",", "")
    elif s.count(".") > 1:
        s = s.replace(".", "")
    try:
        f = float(s)
    except ValueError:
        return None
    return f if f > 0 else None


def _norm_cur(c):
    c = (c or "").strip().upper()
    return c if re.fullmatch(r"[A-Z]{3}", c) else None


def _txt(x):
    if isinstance(x, dict):
        x = x.get("name") or x.get("@value")
    if isinstance(x, list):
        x = x[0] if x else None
    return re.sub(r"\s+", " ", str(x)).strip() if x else None


def _listify(x):
    return x if isinstance(x, list) else ([] if x is None else [x])


def _abs(base, u):
    u = (u or "").strip()
    if not u or u.startswith(("data:", "javascript:", "blob:")):
        return None
    u = urllib.parse.urljoin(base, u)
    return u if u.startswith(("http://", "https://")) else None


def _img_key(u):
    p = urllib.parse.urlsplit(u)
    path = re.sub(r"_(\d+x\d*|x\d+|\d+x)(?=\.\w+$)", "", p.path)  # Shopify size suffix
    if p.netloc.endswith("cdn.shopify.com") or "/cdn/shop/" in path:
        return ("shopify", path.rsplit("/", 1)[-1].lower())  # same file served from the shop domain and cdn.shopify.com
    path = re.sub(r"/(?:w_\d+|h_\d+|c_[a-z]+|q_\w+|f_\w+|t_[\w.]+|dpr_[\d.]+)(?:,[a-z]_[\w.]+)*(?=/)", "", path)
    return (p.netloc.lower(), path.lower())


BAD_IMG = re.compile(r"(sprite|logo|favicon|icon|placeholder|blank|pixel|spacer|badge|payment|trustpilot|loading|swatch|\.svg(\?|$)|\.gif(\?|$))", re.I)


def _upgrade_img(u):
    p = urllib.parse.urlsplit(u)
    if p.netloc.endswith("cdn.shopify.com"):
        path = re.sub(r"_(\d+x\d*|x\d+)(?=\.\w+$)", "", p.path)
        q = urllib.parse.parse_qsl(p.query)
        q = [(k, v) for k, v in q if k not in ("width", "height", "crop")] + [("width", "1200")]
        return urllib.parse.urlunsplit((p.scheme, p.netloc, path, urllib.parse.urlencode(q), ""))
    return u


def add_images(acc, base, candidates):
    seen = {_img_key(u) for u in acc}
    for c in candidates:
        if isinstance(c, dict):
            c = c.get("url") or c.get("contentUrl") or c.get("src")
        u = _abs(base, c if isinstance(c, str) else None)
        if not u or BAD_IMG.search(urllib.parse.urlsplit(u).path):
            continue
        k = _img_key(u)
        if k in seen:
            continue
        seen.add(k)
        acc.append(_upgrade_img(u))
        if len(acc) >= MAX_IMAGES:
            break


def _norm(x):
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


GENERIC_SUFFIXES = {"shop", "store", "onlinestore", "officialsite", "officialstore", "officialwebsite", "home", "homepage", "shoponline"}


def clean_title(title, brand=None, site=None, host=None):
    """Drop site/brand suffixes such as 'Hoodie | Stussy' or 'Air Force 1 - Nike.com'; keep the brand if it is part of the name."""
    t = re.sub(r"\s+", " ", title or "").strip()
    if not t:
        return t
    labels = {_norm(brand), _norm(site)}
    if host:
        h = host.lower().removeprefix("www.")
        labels |= {_norm(h), _norm(h.split(".")[0])}
    labels.discard("")
    parts = re.split(r"\s+[|\u2013\u2014\-:\u00b7\u2022]\s+", t)
    if len(parts) > 1:
        def is_label(p):
            n = _norm(p)
            return n in labels or n in GENERIC_SUFFIXES or any(n.startswith(l) and len(n) <= len(l) + 20 and re.search(r"official|store|shop|online|\.com|us|uk", p.lower()) for l in labels)
        keep = [p for p in parts if not is_label(p)]
        if keep and len(keep) < len(parts):
            t = " - ".join(keep)
    if host:
        t = re.sub(r"[\s.|\-]+" + re.escape(host.lower().removeprefix("www.")) + r"$", "", t, flags=re.I)
    t = re.sub(r"^(buy|shop)\s+", "", t, flags=re.I)
    t = re.sub(r"[\u00ae\u2122]", "", t)
    return t.strip(" -|\u2013\u2014")


def strip_brand_prefix(name, brand):
    if brand and name and name.lower().startswith(brand.lower() + " "):
        rest = name[len(brand):].strip(" -–—:")
        if len(rest) >= 2:
            return rest
    return name


# ---------------- extractors ----------------
def _walk_ld(node, out):
    if isinstance(node, list):
        for n in node:
            _walk_ld(n, out)
    elif isinstance(node, dict):
        t = node.get("@type")
        types = [t] if isinstance(t, str) else (t or [])
        if any(x in ("Product", "ProductGroup", "IndividualProduct") for x in types):
            out.append(node)
        for k in ("@graph", "mainEntity", "itemListElement", "item", "hasVariant", "isVariantOf"):
            if k in node:
                _walk_ld(node[k], out)


def _offer_price(offers):
    for o in _listify(offers):
        if not isinstance(o, dict):
            continue
        for sub in [o] + [x for x in _listify(o.get("offers")) if isinstance(x, dict)]:
            for key in ("price", "lowPrice"):
                p = parse_price(sub.get(key))
                if p:
                    return p, _norm_cur(sub.get("priceCurrency"))
            for spec in _listify(sub.get("priceSpecification")):
                if isinstance(spec, dict) and parse_price(spec.get("price")):
                    return parse_price(spec["price"]), _norm_cur(spec.get("priceCurrency"))
    return None, None


def from_jsonld(soup, base):
    prods = []
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        raw = (tag.string or tag.get_text() or "").strip()
        if not raw:
            continue
        try:
            _walk_ld(json.loads(raw), prods)
        except (ValueError, RecursionError):
            try:
                _walk_ld(json.loads(re.sub(r"[\x00-\x1f]", " ", raw)), prods)
            except ValueError:
                continue
    best = {}
    imgs = []
    for p in prods:
        price, cur = _offer_price(p.get("offers"))
        add_images(imgs, base, _listify(p.get("image")))
        if not best and (_txt(p.get("name")) or price):
            best = {"name": _txt(p.get("name")), "brand": _txt(p.get("brand")), "price": price, "currency": cur}
        else:
            for k, v in (("name", _txt(p.get("name"))), ("brand", _txt(p.get("brand"))), ("price", price), ("currency", cur)):
                if best and not best.get(k) and v:
                    best[k] = v
        if best and best.get("price") and best.get("name") and imgs:
            break
    if best and imgs:
        best["images"] = imgs
    return best or None


SHOPIFY_PATH = re.compile(r"^(.*?/products/[^/?#]+)")


def looks_shopify(html_text):
    return "cdn.shopify.com" in html_text or "Shopify.shop" in html_text or "shopify-features" in html_text


def shopify_currency(html_text):
    for pat in (r"Shopify\.currency\s*=\s*\{[^}]*?\"active\"\s*:\s*\"([A-Za-z]{3})\"", r"\"currencyCode\"\s*:\s*\"([A-Z]{3})\"",
                r"\"currency\"\s*:\s*\"([A-Z]{3})\"", r"<meta[^>]+itemprop=\"priceCurrency\"[^>]+content=\"([A-Z]{3})\""):
        m = re.search(pat, html_text)
        if m:
            return m.group(1).upper()
    return None


def from_shopify(final_url, currency_hint=None, session=None):
    p = urllib.parse.urlsplit(final_url)
    m = SHOPIFY_PATH.match(p.path)
    if not m:
        return None
    prefix, handle = m.group(1).rsplit("/products/", 1)
    prefix = prefix.split("/collections/")[0]  # /collections/x/products/y -> /products/y
    base = f"{p.scheme}://{p.netloc}{prefix}/products/{handle}"
    data = None
    for suffix in (".js", ".json"):
        url = base + suffix
        try:
            if not robots_allows(url, session):
                continue
            status, _, _, body = _http(url, "application/json", MAX_JSON, session)
            if status != 200:
                continue
            data = json.loads(body.decode("utf-8", "replace"))
            data = data.get("product", data)
            if isinstance(data, dict) and data.get("title"):
                break
            data = None
        except (ImportError_, ValueError):
            data = None
    if not data:
        return None
    price = None
    if suffix == ".js":
        cents = data.get("price") or min([v.get("price") for v in data.get("variants", []) if v.get("price")] or [0])
        price = round(float(cents) / 100, 2) if cents else None
    else:
        vs = [parse_price(v.get("price")) for v in data.get("variants", [])]
        vs = [v for v in vs if v]
        price = min(vs) if vs else None
    imgs = []
    add_images(imgs, final_url, [i.get("src") if isinstance(i, dict) else i for i in _listify(data.get("images"))] +
               [data.get("featured_image")])
    return {"name": _txt(data.get("title")), "brand": _txt(data.get("vendor")), "price": price,
            "currency": currency_hint, "images": imgs}


def _meta(soup, *names):
    out = []
    for n in names:
        for t in soup.find_all("meta", attrs={"property": n}) + soup.find_all("meta", attrs={"name": n}):
            c = (t.get("content") or "").strip()
            if c:
                out.append(c)
    return out


def from_meta(soup, base):
    title = (_meta(soup, "og:title", "twitter:title") or [None])[0]
    price = parse_price((_meta(soup, "product:price:amount", "og:price:amount", "product:sale_price:amount") or [None])[0])
    cur = _norm_cur((_meta(soup, "product:price:currency", "og:price:currency", "product:sale_price:currency") or [None])[0])
    imgs = []
    add_images(imgs, base, _meta(soup, "og:image:secure_url", "og:image", "og:image:url", "twitter:image", "twitter:image:src"))
    brand = (_meta(soup, "product:brand", "og:brand") or [None])[0]
    if not (title or price or imgs):
        return None
    return {"name": title, "brand": brand, "price": price, "currency": cur, "images": imgs, "site": (_meta(soup, "og:site_name") or [None])[0]}


def from_microdata(soup, base):
    node = soup.find(attrs={"itemtype": re.compile(r"schema\.org/Product", re.I)})
    if not node:
        return None

    def prop(name):
        t = node.find(attrs={"itemprop": name})
        if not t:
            return None
        return (t.get("content") or t.get("src") or t.get("href") or t.get_text(" ", strip=True) or None)

    imgs = []
    add_images(imgs, base, [t.get("src") or t.get("content") or t.get("href") for t in node.find_all(attrs={"itemprop": "image"})])
    price, cur = parse_price(prop("price")), _norm_cur(prop("priceCurrency"))
    res = {"name": prop("name"), "brand": prop("brand"), "price": price, "currency": cur, "images": imgs}
    return res if (res["name"] or price or imgs) else None


PRICE_RE = re.compile(r"(US\$|CA\$|A\$|\$|€|£|¥|₩|₹)\s?(\d[\d.,]*)|(\d[\d.,]*)\s?(USD|EUR|GBP|CAD|AUD)\b")


EMBEDDED_PRICE_RE = re.compile(r'"price"\s*:\s*\{\s*"amount"\s*:\s*"?([\d.]+)"?\s*,\s*"currencyCode"\s*:\s*"([A-Z]{3})"')


def from_heuristic(soup, base, html_text=""):
    h1 = soup.find("h1")
    name = h1.get_text(" ", strip=True) if h1 else (soup.title.get_text(strip=True) if soup.title else None)
    price = cur = None
    cands = soup.find_all(class_=re.compile(r"price", re.I))[:20] + soup.find_all(attrs={"data-price": True})[:5]
    for el in cands:
        m = PRICE_RE.search(el.get_text(" ", strip=True))
        if m:
            if m.group(1):
                price, cur = parse_price(m.group(2)), CUR_SYMBOLS.get(m.group(1))
            else:
                price, cur = parse_price(m.group(3)), m.group(4)
            if price:
                break
    if not price:  # headless Shopify storefronts embed {"price":{"amount":188.0,"currencyCode":"USD"}} in the page state
        m = EMBEDDED_PRICE_RE.search(html_text)
        if m:
            price, cur = parse_price(m.group(1)), m.group(2)
    imgs = []
    scope = soup.find("main") or soup
    cands = [i.get("data-zoom-image") or i.get("data-src") or i.get("src") for i in scope.find_all("img")
             if re.search(r"product|gallery|zoom|pdp|main", " ".join([i.get("class") and " ".join(i.get("class")) or "", i.get("id") or "",
                                                                      (i.parent.get("class") and " ".join(i.parent.get("class"))) or ""]), re.I)]
    add_images(imgs, base, cands)
    res = {"name": name, "price": price, "currency": cur, "images": imgs}
    return res if (price or imgs) else None


def _domain_brand(host):
    h = (host or "").lower().removeprefix("www.")
    parts = h.split(".")
    core = parts[-3] if len(parts) >= 3 and parts[-2] in ("co", "com", "org", "net") else (parts[-2] if len(parts) >= 2 else h)
    return core.capitalize()


# ---------------- orchestration ----------------
def extract(html_bytes, final_url, session=None):
    soup = BeautifulSoup(html_bytes, "lxml")
    html_text = html_bytes.decode("utf-8", "replace")
    host = urllib.parse.urlsplit(final_url).hostname
    res = {"name": None, "brand": None, "price": None, "currency": None, "images": []}
    used, site = [], None

    def merge(part, label):
        nonlocal site
        if not part:
            return
        got = False
        for k in ("name", "brand", "price", "currency"):
            if not res[k] and part.get(k):
                res[k] = part[k]
                got = True
        before = len(res["images"])
        add_images(res["images"], final_url, part.get("images") or [])
        if len(res["images"]) > before:
            got = True
        site = site or part.get("site")
        if got:
            used.append(label)

    merge(from_jsonld(soup, final_url), "json-ld")
    meta = from_meta(soup, final_url)
    site = (meta or {}).get("site")
    if SHOPIFY_PATH.match(urllib.parse.urlsplit(final_url).path) and (looks_shopify(html_text) or not res["name"]):
        hint = res["currency"] or (meta or {}).get("currency") or shopify_currency(html_text)
        sh = from_shopify(final_url, hint, session)
        if sh:
            # Shopify's endpoint has the full gallery and exact variant price; JSON-LD wins on conflicting fields already set.
            merge(sh, "shopify")
    merge(meta, "opengraph")
    merge(from_microdata(soup, final_url), "microdata")
    if not (res["name"] and res["price"] and res["images"]):
        merge(from_heuristic(soup, final_url, html_text), "heuristic")

    if not (res["name"] or res["price"] or res["images"]):
        raise NoData("Couldn't find product details on that page (it may load them with JavaScript). Please enter them manually.")
    brand = res["brand"] or site or _domain_brand(host)
    name = clean_title(res["name"], brand, site, host)
    name = strip_brand_prefix(name, brand)
    warnings = []
    if not res["price"]:
        warnings.append("No price found on the page; enter the retail price manually.")
    elif not res["currency"]:
        warnings.append("The page doesn't state a currency; assumed USD. Check the price.")
        res["currency"] = "USD"
    if not res["images"]:
        warnings.append("No product images found; upload or paste image URLs.")
    path = urllib.parse.urlsplit(final_url).path.lower()
    if "shopify" not in used and "json-ld" not in used and (re.search(r"/(collections?|category|categories|c|shop|search)(/|$)", path) or path in ("", "/")):
        warnings.append("This looks like a category or home page rather than a single product page; check the details or paste the product's own link.")
    return {"name": name[:120] if name else "", "brand": brand[:80] if brand else "", "price": res["price"],
            "currency": res["currency"], "images": res["images"][:MAX_IMAGES], "sources": used, "warnings": warnings}


FX_URL = "https://api.frankfurter.dev/v1/latest"


def to_usd(amount, currency):
    """Return (usd_amount, rate) or (None, None) if the rate can't be fetched. Uses the free ECB-based Frankfurter API."""
    if not amount or not currency:
        return None, None
    if currency == "USD":
        return round(amount, 2), 1.0
    try:
        import sources

        def get():
            r = requests.get(FX_URL, params={"base": currency, "symbols": "USD"}, timeout=8, headers={"User-Agent": UA})
            r.raise_for_status()
            return r.json()["rates"]["USD"]

        rate, _ = sources.cached(f"fx:{currency}", get, ttl=12 * 3600)
        return round(amount * float(rate), 2), float(rate)
    except Exception:
        return None, None


def import_url(url, session=None):
    url = (url or "").strip()
    if not url:
        raise ImportError_("Paste a product page link.")
    if len(url) > 2000:
        raise ImportError_("That link is too long.")
    if "://" not in url:
        url = "https://" + url
    import sources

    def work():
        body, final = fetch_html(url, session)
        return extract(body, final, session)

    # Only successful imports are cached (failures raise before sources.cached stores anything).
    data, hit = sources.cached("import:" + url, work, ttl=CACHE_TTL)
    data = dict(data, cached=hit, url=url)
    usd, rate = to_usd(data.get("price"), data.get("currency"))
    data["price_usd"] = usd
    if data.get("price") and usd is None:
        data["warnings"] = list(data.get("warnings", [])) + [
            f"Couldn't convert {data['currency']} to USD automatically; enter the USD retail price."]
    return data
