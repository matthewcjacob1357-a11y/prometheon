import csv, io, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["SQLITE_PATH"] = "/tmp/prometheon-links-test.db"
os.environ.pop("DATABASE_URL", None)
if os.path.exists(os.environ["SQLITE_PATH"]):
    os.remove(os.environ["SQLITE_PATH"])
import db
import app as A

c = A.app.test_client()


def seed():
    db.init()
    now = db.now_iso()
    pid = db.x("INSERT INTO products(name, brand, retail_price, created_at) VALUES('8 Ball Hoodie','Stussy',130,?) RETURNING id", (now,))["id"]
    rows = [
        ("Weidian", "7778331426", "https://weidian.com/item.html?itemID=7778331426", "1673758503", "Luxury_buy01", "https://weidian.com/?userid=1673758503"),
        ("Weidian", "1", "https://weidian.com/item.html?itemID=1", "209267366", None, None),
        ("Weidian", "7717248995", "https://weidian.com/item.html?itemID=7717248995", None, None, None),
        ("Made-in-China", "XEZpafrKOPUc", "https://26a0f8bfabf2a378.en.made-in-china.com/product/XEZpafrKOPUc/China-Hoodie.html", None, None, None),
        ("Made-in-China", "zz", "https://www.made-in-china.com/product/PVC-Machine_zz.html", None, None, None),
        ("eBay", "123", "https://www.ebay.com/itm/123", "some seller", "some seller", None),
        ("1688", "7794755979", "https://detail.1688.com/offer/7794755979.html", None, None, None),
        ("Taobao", "5", "javascript:alert(1)", None, None, None),
    ]
    for plat, iid, url, key, name, surl in rows:
        sid = None
        if key:
            sid = db.x("INSERT INTO sellers(platform, seller_key, seller_name, seller_url, first_seen, last_seen) VALUES(?,?,?,?,?,?) "
                       "ON CONFLICT(platform, seller_key) DO UPDATE SET last_seen=EXCLUDED.last_seen RETURNING id",
                       (plat, key, name, surl, now, now))["id"]
        lid = db.x("INSERT INTO listings(platform, item_id, url, title, seller_id, first_seen, last_seen) VALUES(?,?,?,?,?,?,?) RETURNING id",
                   (plat, iid, url, f"{plat} hoodie", sid, now, now))["id"]
        db.x("INSERT INTO sightings(product_id, listing_id, price, captured_at, similarity, risk, parts, flags) VALUES(?,?,?,?,?,?,?,?)",
             (pid, lid, 20.0, now, 0.9, 70.0, "{}", "{}"))
    return pid


PID = seed()


def test_helpers():
    assert A.short_url("https://www.weidian.com/item.html?itemID=7778331426") == "weidian.com/item.html?itemID=7778331426"
    assert A.short_url("https://x.en.made-in-china.com/product/A/" + "b" * 80).endswith("…")
    assert A.seller_profile_url("eBay", "some seller") == "https://www.ebay.com/usr/some%20seller"
    assert A.seller_profile_url("Weidian", "209267366") == "https://weidian.com/?userid=209267366"
    assert A.seller_profile_url("Taobao", "abc") is None
    assert A.safe_http("javascript:alert(1)") is None
    assert A.safe_http("//weidian.com/?userid=1") == "https://weidian.com/?userid=1"


def test_product_page_shows_links_and_seller_ids():
    html = c.get(f"/product/{PID}").get_data(as_text=True)
    assert 'href="https://weidian.com/item.html?itemID=7778331426" target="_blank" rel="noopener noreferrer nofollow"' in html
    assert "1673758503" in html and 'href="https://weidian.com/?userid=1673758503"' in html
    assert 'href="https://weidian.com/?userid=209267366"' in html  # built from stored seller ID
    assert "26a0f8bfabf2a378" in html and "from listing URL" in html  # MIC fallback
    assert 'href="https://www.ebay.com/usr/some%20seller"' in html
    assert 'href="javascript:' not in html
    assert "•" not in html.split("<table class=\"list\">")[1]
    assert 'data-copy="https://detail.1688.com/offer/7794755979.html"' in html


def test_exports_include_url_and_seller_fields():
    txt = c.get(f"/product/{PID}/export.csv").get_data(as_text=True)
    rows = list(csv.DictReader(io.StringIO("\n".join(l for l in txt.splitlines() if not l.startswith("#")))))
    assert {"listing_url", "seller_id", "seller_url"} <= set(rows[0].keys())
    by = {(r["platform"], r["item_id"]): r for r in rows}
    assert by[("Made-in-China", "XEZpafrKOPUc")]["seller_id"] == "26a0f8bfabf2a378"
    assert by[("Made-in-China", "XEZpafrKOPUc")]["seller_url"] == "https://26a0f8bfabf2a378.en.made-in-china.com/"
    assert by[("Made-in-China", "zz")]["seller_id"] == ""
    assert by[("Weidian", "1")]["seller_url"] == "https://weidian.com/?userid=209267366"
    j = json.loads(c.get(f"/product/{PID}/export.json").get_data(as_text=True))
    assert len(j["listings"]) == len(rows)
    assert all({"listing_url", "seller_id", "seller_url"} <= set(x) for x in j["listings"])
