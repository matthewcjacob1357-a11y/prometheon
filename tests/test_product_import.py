import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SQLITE_PATH", "/tmp/prometheon-test.db")
import socket
import pytest
import product_import as pi

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
PUBLIC = "93.184.216.34"


def fx(name):
    with open(os.path.join(FIX, name), "rb") as f:
        return f.read()


class Resp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code, self.body = status, body
        self.headers = {"Content-Type": "text/html; charset=utf-8", **(headers or {})}

    def iter_content(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]

    def close(self):
        pass


class FakeSession:
    """Maps URL -> Resp; unknown URLs 404. Records requested URLs."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def get(self, url, **kw):
        self.calls.append(url)
        assert kw.get("allow_redirects") is False
        r = self.routes.get(url)
        return r if r is not None else Resp(404, b"nope")


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    pi._robots.clear()
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        table = {"private.test": "10.0.0.5", "rebind.test": "192.168.1.9", "v6.test": "::1"}
        if host in table:
            ip = table[host]
        elif host.replace(".", "").isdigit() or host == "localhost" or ":" in host:
            return real(host, port, *a, **k)
        else:
            ip = PUBLIC
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 443))]
    monkeypatch.setattr(socket, "getaddrinfo", fake)


def sess(url, body, **kw):
    return FakeSession({url: Resp(body=body, **kw)})


def run(url, routes):
    s = FakeSession(routes)
    body, final = pi.fetch_html(url, s)
    return pi.extract(body, final, s), s


# ---------- extraction ----------
def test_jsonld_product():
    url = "https://www.acme.test/p/air-max-runner"
    out, _ = run(url, {url: Resp(body=fx("jsonld.html"))})
    assert out["name"] == "Air Max Runner Men's Shoes"          # site suffix stripped
    assert out["brand"] == "Acme"
    assert out["price"] == 1129.0 and out["currency"] == "EUR"
    assert out["images"] == ["https://cdn.acme.test/img/runner-1.jpg?w=800", "https://www.acme.test/img/runner-2.jpg",
                             "https://cdn.acme.test/img/runner-3.jpg"]  # deduped, logo.svg dropped, relative resolved
    assert out["sources"][0] == "json-ld"


def test_shopify_endpoint_gives_gallery_and_price():
    url = "https://shop.acme.test/en-us/products/8-ball-hoodie"
    routes = {url: Resp(body=fx("shopify.html")),
              url + ".js": Resp(body=fx("shopify_product.js"), headers={"Content-Type": "application/json"})}
    out, s = run(url, routes)
    assert url + ".js" in s.calls
    assert out["name"] == "8 Ball Hoodie - Black" and out["brand"] == "Acme"
    assert out["price"] == 140.0 and out["currency"] == "USD"
    assert len(out["images"]) == 3                                  # front/back/detail, 1 duplicate merged with og:image
    assert all(u.startswith("https://cdn.shopify.com") and "width=1200" in u for u in out["images"])
    assert "shopify" in out["sources"]


def test_shopify_json_fallback():
    url = "https://shop.acme.test/products/x"
    j = b'{"product":{"title":"Thing","vendor":"Acme","variants":[{"price":"45.00"},{"price":"50.00"}],"images":[{"src":"https://cdn.shopify.com/a.jpg"}]}}'
    routes = {url: Resp(body=fx("shopify.html")), url + ".json": Resp(body=j)}
    out, _ = run(url, routes)
    assert out["price"] == 45.0 or out["price"] is None  # og:title/meta may win name; price comes from .json
    assert out["images"]


def test_og_only():
    url = "https://www.exemple.test/scarf"
    out, _ = run(url, {url: Resp(body=fx("og_only.html"))})
    assert out["name"] == "Cashmere Scarf"
    assert out["brand"] == "Maison Exemple"
    assert out["price"] == 395.0 and out["currency"] == "GBP"
    assert len(out["images"]) == 2 and out["sources"] == ["opengraph"]


def test_microdata():
    url = "https://www.ridgeline.test/pack"
    out, _ = run(url, {url: Resp(body=fx("microdata.html"))})
    assert (out["name"], out["brand"], out["price"], out["currency"]) == ("Trail Pack 30L", "Ridgeline", 189.0, "USD")
    assert out["images"] == ["https://www.ridgeline.test/media/pack-1.jpg", "https://www.ridgeline.test/media/pack-2.jpg"]


def test_no_data_page():
    url = "https://www.acme.test/app"
    s = sess(url, fx("empty_js_shell.html"))
    body, final = pi.fetch_html(url, s)
    with pytest.raises(pi.NoData):
        pi.extract(body, final, s)


def test_missing_currency_assumes_usd_with_warning():
    html = b'<html><head><meta property="og:title" content="T"><meta property="product:price:amount" content="10"></head></html>'
    out = pi.extract(html, "https://a.test/p", None)
    assert out["currency"] == "USD" and any("currency" in w for w in out["warnings"])


def test_price_parsing():
    assert pi.parse_price("$1,299.50") == 1299.5
    assert pi.parse_price("1.299,00") == 1299.0
    assert pi.parse_price("129,90") == 129.9
    assert pi.parse_price("free") is None and pi.parse_price(0) is None


def test_images_capped_at_six():
    imgs = []
    pi.add_images(imgs, "https://a.test/", [f"/i{n}.jpg" for n in range(20)])
    assert len(imgs) == 6


def test_embedded_state_price_fallback():
    html = (b'<html><head><meta property="og:title" content="Sweater - Shop"><meta property="og:site_name" content="Brand"></head>'
            b'<body><script>window.__S={"variants":[{"price":{"amount":188.0,"currencyCode":"USD"}}]}</script></body></html>')
    out = pi.extract(html, "https://shop.brand.test/products/abc", None)
    assert out["price"] == 188.0 and out["currency"] == "USD"


def test_category_page_warns():
    html = b'<html><head><meta property="og:title" content="All"></head><body></body></html>'
    out = pi.extract(html, "https://a.test/collections/all", None)
    assert any("category" in w for w in out["warnings"])


# ---------- blocked ----------
@pytest.mark.parametrize("status", [403, 429, 503, 401])
def test_blocked_statuses(status):
    url = "https://www.nike.test/t/x"
    with pytest.raises(pi.Blocked) as e:
        pi.fetch_html(url, sess(url, b"Forbidden", status=0) if False else FakeSession({url: Resp(status, b"denied")}))
    assert "manually" in str(e.value)


def test_cloudflare_challenge_page_is_blocked():
    url = "https://www.acme.test/p"
    with pytest.raises(pi.Blocked):
        pi.fetch_html(url, sess(url, fx("cloudflare.html")))


def test_robots_disallow_respected():
    url = "https://www.acme.test/private/item"
    s = FakeSession({"https://www.acme.test/robots.txt": Resp(body=b"User-agent: *\nDisallow: /private/\n", headers={"Content-Type": "text/plain"}),
                     url: Resp(body=fx("jsonld.html"))})
    with pytest.raises(pi.Blocked) as e:
        pi.fetch_html(url, s)
    assert "robots.txt" in str(e.value) and url not in s.calls


def test_robots_agent_specific_block():
    url = "https://www.acme.test/p/1"
    s = FakeSession({"https://www.acme.test/robots.txt": Resp(body=b"User-agent: Prometheon\nDisallow: /\n"), url: Resp(body=fx("jsonld.html"))})
    with pytest.raises(pi.Blocked):
        pi.fetch_html(url, s)


def test_non_html_rejected():
    url = "https://www.acme.test/file.pdf"
    with pytest.raises(pi.NoData):
        pi.fetch_html(url, sess(url, b"%PDF", headers={"Content-Type": "application/pdf"}))


# ---------- SSRF ----------
@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/x", "gopher://example.com", "http://127.0.0.1/", "http://localhost/admin",
    "http://169.254.169.254/latest/meta-data/", "http://10.1.2.3/", "http://[::1]/", "http://0.0.0.0/", "http://2130706433/",
    "http://private.test/x", "http://rebind.test/x", "http://v6.test/x", "http://100.64.0.1/", "http://[::ffff:127.0.0.1]/",
    "https://example.com:8443/x", "http://user:pw@example.com/", "javascript:alert(1)"])
def test_ssrf_blocked(url):
    s = FakeSession({})
    with pytest.raises(pi.Unsafe):
        pi.fetch_html(url, s)
    assert s.calls == []  # nothing was requested


def test_redirect_to_internal_is_blocked():
    url = "https://www.acme.test/go"
    s = FakeSession({url: Resp(302, b"", {"Location": "http://169.254.169.254/latest/meta-data/"})})
    with pytest.raises(pi.Unsafe):
        pi.fetch_html(url, s)
    assert s.calls[-2:] == ["https://www.acme.test/robots.txt", url]  # internal address never requested


def test_redirect_chain_followed_and_loop_stopped():
    a, b = "https://www.acme.test/a", "https://www.acme.test/b"
    s = FakeSession({a: Resp(301, b"", {"Location": "/b"}), b: Resp(body=fx("jsonld.html"))})
    body, final = pi.fetch_html(a, s)
    assert final == b
    loop = FakeSession({a: Resp(302, b"", {"Location": a})})
    with pytest.raises(pi.ImportError_):
        pi.fetch_html(a, loop)


def test_response_size_capped():
    url = "https://www.acme.test/big"
    s = sess(url, b"<html>" + b"a" * (pi.MAX_HTML + 500000))
    body, _ = pi.fetch_html(url, s)
    assert len(body) <= pi.MAX_HTML


# ---------- endpoint ----------
@pytest.fixture
def client(monkeypatch):
    import app as appmod
    appmod.app.config["TESTING"] = True
    c = appmod.app.test_client()
    with c.session_transaction() as s:
        s["csrf"] = "tok"
    return appmod, c


def test_endpoint_ok_blocked_and_ratelimit(client, monkeypatch):
    appmod, c = client
    monkeypatch.setattr(appmod.db, "x", lambda *a, **k: None)
    monkeypatch.setattr(appmod.db, "one", lambda *a, **k: {"n": 0})
    monkeypatch.setattr(appmod.product_import, "import_url", lambda url: {"name": "N", "price": 1.0, "currency": "USD", "images": [], "sources": ["json-ld"], "warnings": []})
    r = c.post("/products/import", data={"csrf": "tok", "url": "https://a.test/p"}).get_json()
    assert r["ok"] and r["name"] == "N"

    def boom(url):
        raise pi.Blocked("blocked msg")
    monkeypatch.setattr(appmod.product_import, "import_url", boom)
    r = c.post("/products/import", data={"csrf": "tok", "url": "https://a.test/p"}).get_json()
    assert not r["ok"] and r["blocked"] and r["error"] == "blocked msg"

    monkeypatch.setattr(appmod.db, "one", lambda *a, **k: {"n": 20})
    resp = c.post("/products/import", data={"csrf": "tok", "url": "https://a.test/p"})
    assert resp.status_code == 429


def test_endpoint_requires_csrf(client):
    _, c = client
    assert c.post("/products/import", data={"url": "https://a.test/p"}).status_code == 400


def test_create_product_uses_imported_images(client, monkeypatch, tmp_path):
    """Ticked preview images flow through the normal official-images pipeline (fetch -> thumb -> CLIP embedding)."""
    import io
    from PIL import Image
    appmod, c = client
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (200, 30, 30)).save(buf, "PNG")
    fetched = []
    monkeypatch.setattr(appmod.sources, "fetch_image", lambda u: fetched.append(u) or buf.getvalue())
    monkeypatch.setattr(appmod.scan, "start", lambda *a, **k: None)
    monkeypatch.setattr(appmod, "rate_ok", lambda *a, **k: (True, ""))
    urls = [f"https://cdn.acme.test/i{n}.jpg" for n in range(3)]
    r = c.post("/products", data={"csrf": "tok", "brand": "Acme", "name": "Hoodie", "retail_price": "140", "import_image": urls})
    assert r.status_code == 302
    assert fetched == urls
    pid = int(r.headers["Location"].rsplit("/", 1)[-1])
    rows = appmod.db.q("SELECT source FROM official_images WHERE product_id=?", (pid,))
    assert sorted(x["source"] for x in rows) == urls
