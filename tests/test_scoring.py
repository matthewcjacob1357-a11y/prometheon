import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SQLITE_PATH", "/tmp/prometheon-test.db")
import scoring


def test_replica_listing_scores_high():
    s, parts, flags = scoring.risk(0.93, 9, 45, "Stanley Quencher 40oz Tumbler 1:1 mirror quality", "Stanley", "Quencher Tumbler 40 oz")
    assert s > 85 and "1:1" in flags["seller_phrasing"]


def test_accessory_is_damped():
    s, parts, flags = scoring.risk(0.85, 1, 45, "Replacement straws for Stanley 40oz tumbler", "Stanley", "Quencher Tumbler 40 oz")
    assert flags.get("accessory_wording") and s < 50


def test_missing_components_renormalize():
    s, parts, _ = scoring.risk(None, None, 45, "Stanley Quencher replica", "Stanley", "Quencher")
    assert parts["visual"] is None and parts["price"] is None and s > 50


def test_masking():
    import app
    assert app.mask_url("https://shop1.en.made-in-china.com/product/AbC123/x.html").startswith("sh")
    assert "AbC123" not in app.mask_url("https://shop1.en.made-in-china.com/product/AbC123/x.html")
    assert app.mask_id("abcdefgh") == "ab••••gh"
