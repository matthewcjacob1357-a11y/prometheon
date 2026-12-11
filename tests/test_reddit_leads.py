import os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("SQLITE_PATH", "/tmp/prometheon-test.db")
import pytest
import community, reddit_leads as R
from sources import Blocked

WD = "https://weidian.com/item.html?itemID=7777777777"
TB = "https://item.taobao.com/item.htm?id=888888888888"
AGENT = "https://www.kakobuy.com/item/details?url=" + __import__("urllib.parse").parse.quote(WD, safe="") + "&affcode=x"


def test_link_windows_use_neighbouring_lines_only():
    text = f"Stussy 8 Ball Hoodie\n[link]({WD})\n\nSupreme box logo\n{TB}"
    w = {(p, i): win for p, i, win in R.link_windows(text)}
    assert "Stussy 8 Ball Hoodie" in w[("Weidian", "7777777777")]
    assert "http" not in w[("Weidian", "7777777777")]
    assert "Supreme" in w[("Taobao", "888888888888")]


def test_link_windows_decode_agent_links():
    assert [(p, i) for p, i, _ in R.link_windows(AGENT)] == [("Weidian", "7777777777")]


def test_permalinks():
    assert R.permalink("FashionReps", "post", "abc123") == "https://www.reddit.com/r/FashionReps/comments/abc123/"
    assert R.permalink("FashionReps", "comment", "t1_zzz", "t3_abc123") == "https://www.reddit.com/r/FashionReps/comments/abc123/_/zzz/"


def _docs():
    return [
        {"kind": "post", "id": "p1", "sub": "FashionReps", "title": "W2C Stussy 8 Ball Hoodie", "n": 5, "w": []},
        {"kind": "comment", "id": "c1", "link_id": "t3_p1", "sub": "FashionReps", "w": [["Weidian", "7777777777", "here"]]},
        {"kind": "comment", "id": "c2", "link_id": "t3_p1", "sub": "FashionReps", "w": [["Weidian", "7777777777", "same again"]]},
        # multi-brand haul: title names only the brand; window is about another item -> rejected
        {"kind": "post", "id": "p2", "sub": "FashionReps", "title": "Haul: stussy, supreme", "n": 0, "w": [["Taobao", "888888888888", "supreme tee"]]},
        {"kind": "post", "id": "p3", "sub": "FashionReps", "title": "Haul", "n": 0, "w": [["Taobao", "999999999999", "Stussy 8 ball hoodie 90 CNY"]]},
    ]


def test_leads_relevance_dedupe_and_source_label():
    out = R.leads_from_docs(_docs(), "Stussy", "8 Ball Hoodie", "8 ball, hoodie", "Reddit (Arctic Shift)")
    ids = sorted((l["platform"], l["item_id"]) for l in out)
    assert ids == [("Taobao", "999999999999"), ("Weidian", "7777777777")]      # deduped per thread, haul filtered
    assert all(l["source"].startswith("Reddit (Arctic Shift) r/FashionReps") for l in out)
    wd = [l for l in out if l["platform"] == "Weidian"][0]
    assert wd["source_url"] == "https://www.reddit.com/r/FashionReps/comments/p1/_/c1/"


def test_leads_use_parent_titles_for_comments_without_post_doc():
    docs = [{"kind": "comment", "id": "c9", "link_id": "t3_q9", "sub": "QualityReps", "w": [["Weidian", "123456789", "link"]]}]
    out = R.leads_from_docs(docs, "Stussy", "8 Ball Hoodie", "", "Reddit (Arctic Shift)", {"q9": ("QC Stussy hoodie", "QualityReps")})
    assert len(out) == 1 and out[0]["item_id"] == "123456789"


class Resp:
    def __init__(self, code, data=None, headers=None):
        self.status_code, self._d, self.headers = code, data, headers or {}

    def json(self):
        return {"data": self._d}


def test_arctic_retries_on_throttle_then_succeeds(monkeypatch):
    seq = [Resp(422), Resp(200, [{"id": "x"}])]
    monkeypatch.setattr(R.requests, "get", lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(R.sources, "_polite_wait", lambda h: None)
    slept = []
    monkeypatch.setattr(R.time, "sleep", lambda s: slept.append(s))
    assert R.arctic_get("/api/x", {}, R.Deadline(100)) == [{"id": "x"}]
    assert slept == [6]


def test_arctic_gives_up_with_blocked(monkeypatch):
    monkeypatch.setattr(R.requests, "get", lambda *a, **k: Resp(422))
    monkeypatch.setattr(R.sources, "_polite_wait", lambda h: None)
    monkeypatch.setattr(R.time, "sleep", lambda s: None)
    with pytest.raises(Blocked):
        R.arctic_get("/api/x", {}, R.Deadline(100))


def test_arctic_respects_deadline(monkeypatch):
    monkeypatch.setattr(R.requests, "get", lambda *a, **k: pytest.fail("must not call after the budget is spent"))
    with pytest.raises(Blocked):
        R.arctic_get("/api/x", {}, R.Deadline(1))


def test_reddit_arctic_end_to_end_with_mocked_http(monkeypatch):
    monkeypatch.setattr(R, "ARCTIC_SUBS", ["FashionReps"])
    calls = []

    def fake(path, params, dl, tries=3):
        calls.append(path)
        if path == "/api/comments/search" and "body" in params:
            return [{"id": "c1", "link_id": "t3_p1", "subreddit": "FashionReps", "body": f"Stussy 8 ball hoodie\n{WD}"}]
        if path == "/api/posts/search":
            return [{"id": "p1", "subreddit": "FashionReps", "title": "W2C Stussy 8 Ball Hoodie", "selftext": "", "url": "", "num_comments": 0}]
        if path == "/api/posts/ids":
            return [{"id": "p1", "title": "W2C Stussy 8 Ball Hoodie", "subreddit": "FashionReps"}]
        return []
    monkeypatch.setattr(R, "arctic_get", fake)
    monkeypatch.setattr(R, "cached", lambda key, fn, ttl=0: (fn(), False))
    out = R.reddit_arctic("Stussy", "8 Ball Hoodie", "8 ball, hoodie")
    assert [(l["platform"], l["item_id"], l["source"]) for l in out] == [("Weidian", "7777777777", "Reddit (Arctic Shift) r/FashionReps")]


def test_reddit_search_discovers_threads_then_reads_them(monkeypatch):
    class TR:
        status_code = 200

        def raise_for_status(self): pass

        def json(self):
            return {"results": [{"url": "https://www.reddit.com/r/FashionReps/comments/abc123/qc_stussy_hoodie/", "title": "QC Stussy 8 Ball Hoodie", "content": "x"},
                                {"url": "https://www.reddit.com/r/AskReddit/comments/zzz999/x/", "title": "Stussy", "content": "y"}]}
    monkeypatch.setattr(R.requests, "post", lambda *a, **k: TR())
    monkeypatch.setattr(R, "cached", lambda key, fn, ttl=0: (fn(), False))
    seen = []

    def fake(path, params, dl, tries=3):
        seen.append((path, params.get("ids") or params.get("link_id")))
        if path == "/api/posts/ids":
            return [{"id": "abc123", "subreddit": "FashionReps", "title": "QC Stussy 8 Ball Hoodie", "selftext": f"links {TB}", "url": "", "num_comments": 1}]
        return [{"id": "c1", "link_id": "t3_abc123", "subreddit": "FashionReps", "body": WD}]
    monkeypatch.setattr(R, "arctic_get", fake)
    out = R.reddit_search("Stussy", "8 Ball Hoodie", "")
    assert {l["item_id"] for l in out} == {"888888888888", "7777777777"}
    assert all(l["source"].startswith("Reddit via search") for l in out)
    assert all(a == "abc123" for _, a in seen)          # the off-topic subreddit thread is never read


def test_sources_registered():
    names = [n for n, _ in community.community_sources()]
    assert "Reddit (Arctic Shift)" in names and "Reddit via search" in names
