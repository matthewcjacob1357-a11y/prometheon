"""Free, policy-respecting ways to get Reddit rep-community leads into Prometheon — WITHOUT touching reddit.com.

  * "Reddit (Arctic Shift)": keyword search of the Arctic Shift public archive (https://arctic-shift.photon-reddit.com,
    a free, no-key research API) over the rep subreddits, then link extraction from the matching posts/comments.
  * "Reddit via search": Tavily's search API (keyless tier, or TAVILY_API_KEY free plan) restricted to reddit.com to
    *discover* thread IDs; the thread text itself is then read from Arctic Shift by ID. We only receive search snippets
    + permalinks from Tavily and never fetch a reddit.com page (reddit.com/robots.txt is Disallow: /).

Rules: no scraping of reddit.com, no proxies/captcha solving/fingerprint spoofing, no extra Reddit accounts. Requests are
serialised with a polite gap, retried with backoff on throttling, bounded by a per-scan time budget and cached 24 h.
The cache stores only extracted link windows (no usernames, no full bodies). Permalinks are linked, never fetched."""
import hashlib, os, re, time
import requests
import community, sources
from sources import Blocked, cached

ARCTIC = "https://arctic-shift.photon-reddit.com"
UA = "web:prometheon:v1.0 (brand-protection research; +https://prometheon.onrender.com/about)"
ARCTIC_SUBS = [s.strip() for s in os.environ.get(
    "ARCTIC_SUBS", "FashionReps,QualityReps,DesignerReps,Repsneakers,weidianwarriors,CloseToRetail,FashionRepsBST").split(",") if s.strip()]
BUDGET_S = float(os.environ.get("REDDIT_BUDGET_S", "110"))     # wall-clock cap per scan for the Arctic Shift source
SEARCH_BUDGET_S = float(os.environ.get("REDDIT_SEARCH_BUDGET_S", "45"))
MAX_THREADS = 4          # threads whose full comment trees are read per source
TTL = 24 * 3600
TAVILY = "https://api.tavily.com/search"


class Deadline:
    def __init__(self, seconds):
        self.end = time.time() + seconds

    def left(self):
        return self.end - time.time()


# ---------- text → link windows ----------
def link_windows(text):
    """[(platform, item_id, window)] — window is the link's line plus the two non-empty lines above it (haul/W2C lists put
    the product name on the line before the link). Only windows are kept, so unrelated items in the same comment don't match."""
    lines = (text or "").replace("\r", "").split("\n")
    out, seen = [], set()
    for i, ln in enumerate(lines):
        links = community.extract_links(ln)
        if not links:
            continue
        prev, j = [], i - 1
        while j >= 0 and len(prev) < 2:
            if lines[j].strip():
                prev.insert(0, lines[j].strip())
            j -= 1
        win = " ".join(prev + [ln.strip()])
        win = re.sub(r"\s+", " ", re.sub(r"\(?https?://\S+", " ", win))[:300].strip()
        for plat, iid in sorted(links):
            if (plat, iid) not in seen:
                seen.add((plat, iid))
                out.append([plat, iid, win])
    return out


def permalink(sub, kind, rid, link_id=None):
    rid = rid.split("_")[-1]
    if kind == "post":
        return f"https://www.reddit.com/r/{sub}/comments/{rid}/"
    return f"https://www.reddit.com/r/{sub}/comments/{(link_id or '').split('_')[-1]}/_/{rid}/"


# ---------- Arctic Shift client ----------
def arctic_get(path, params, deadline, tries=3):
    host = ARCTIC.split("//")[1]
    backoff = 6
    for attempt in range(tries):
        if deadline.left() < 5:
            raise Blocked("time budget reached")
        sources._polite_wait(host)
        r = requests.get(ARCTIC + path, params=params, headers={"User-Agent": UA}, timeout=min(60, max(10, deadline.left())))
        if r.status_code == 200:
            return r.json().get("data") or []
        if r.status_code in (422, 429, 500, 502, 503, 504):   # 422 'Timeout. Maybe slow down' is Arctic Shift's throttle
            wait = backoff
            if r.status_code == 429:
                try:
                    wait = max(wait, min(float(r.headers.get("x-ratelimit-reset", wait)), 30))
                except ValueError:
                    pass
            backoff *= 2
            if attempt < tries - 1 and deadline.left() > wait + 5:
                time.sleep(wait)
                continue
            raise Blocked(f"Arctic Shift busy (HTTP {r.status_code}) — try again later")
        raise Blocked(f"Arctic Shift HTTP {r.status_code}")
    raise Blocked("Arctic Shift busy")


def _doc_post(p):
    sub = p.get("subreddit") or ""
    return {"kind": "post", "id": p["id"], "sub": sub, "title": (p.get("title") or "")[:200], "n": p.get("num_comments") or 0,
            "w": link_windows((p.get("selftext") or "") + "\n" + (p.get("url") or ""))}


def _doc_comment(c):
    return {"kind": "comment", "id": c["id"], "link_id": c.get("link_id") or "", "sub": c.get("subreddit") or "",
            "w": link_windows(c.get("body") or "")}


def _search(kind, sub, q, deadline):
    """Cached keyword search → compact docs. kind: 'comment' (body) or 'post' (title+selftext)."""
    def load():
        if kind == "comment":
            rows = arctic_get("/api/comments/search", {"subreddit": sub, "body": q, "limit": 100, "sort": "desc",
                                                       "fields": "id,link_id,subreddit,body"}, deadline)
            return [_doc_comment(c) for c in rows]
        rows = arctic_get("/api/posts/search", {"subreddit": sub, "query": q, "limit": 100, "sort": "desc",
                                                "fields": "id,subreddit,title,selftext,url,num_comments"}, deadline)
        return [_doc_post(p) for p in rows]
    docs, _ = cached(f"arctic|{kind}|{sub.lower()}|{q.lower()}", load, TTL)
    return docs


def _thread(link_id, deadline):
    """Cached full read of one thread by ID: [post doc] + its comment docs (via Arctic Shift, never reddit.com)."""
    tid = link_id.split("_")[-1]

    def load():
        docs = [_doc_post(p) for p in arctic_get("/api/posts/ids", {"ids": tid, "fields": "id,subreddit,title,selftext,url,num_comments"}, deadline)]
        docs += [_doc_comment(c) for c in arctic_get("/api/comments/search", {"link_id": tid, "limit": 100, "sort": "asc",
                                                                             "fields": "id,link_id,subreddit,body"}, deadline)]
        return docs
    docs, _ = cached(f"arctic|thread|{tid}", load, TTL)
    return docs


def _titles(link_ids, deadline):
    ids = sorted({l.split("_")[-1] for l in link_ids})[:100]
    if not ids:
        return {}

    def load():
        return [[p["id"], (p.get("title") or "")[:200], p.get("subreddit") or ""]
                for p in arctic_get("/api/posts/ids", {"ids": ",".join(ids), "fields": "id,subreddit,title"}, deadline)]
    rows, _ = cached("arctic|titles|" + hashlib.sha1(",".join(ids).encode()).hexdigest(), load, TTL)
    return {r[0]: (r[1], r[2]) for r in rows}


# ---------- docs → leads ----------
def leads_from_docs(docs, brand, name, keywords, source, titles=None):
    titles = titles or {}
    out, seen = [], set()
    post_titles = {d["id"]: d["title"] for d in docs if d["kind"] == "post"}
    for d in docs:
        if d["kind"] == "post":
            ttl, sub, url = d["title"], d["sub"], permalink(d["sub"], "post", d["id"])
        else:
            tid = d["link_id"].split("_")[-1]
            ttl = post_titles.get(tid) or titles.get(tid, ("", ""))[0]
            sub, url = d["sub"], permalink(d["sub"], "comment", d["id"], d["link_id"])
        thread = d["id"] if d["kind"] == "post" else d["link_id"].split("_")[-1]
        title_hit = community.matches(ttl, brand, name, keywords)   # thread is about this product → its links all count
        for plat, iid, win in d["w"]:
            # relevant when the link's own window names the product, or the thread title does (W2C/QC replies);
            # a title that only names the brand (e.g. a multi-brand haul) is not enough on its own
            if not (title_hit or community.matches(win, brand, name, keywords)):
                continue
            k = (thread, plat, iid)
            if k in seen:
                continue
            seen.add(k)
            out.append(community.lead(plat, iid, ttl or win, f"{source} r/{sub}", url, context=(ttl + " — " if ttl and ttl not in win else "") + win))
    return out


def _brand_query(brand):
    t = community._terms(brand)
    return " ".join(t) if t else brand.lower()


# ---------- source 1: Arctic Shift ----------
def reddit_arctic(brand, name, keywords):
    dl = Deadline(BUDGET_S)
    q = _brand_query(brand)
    docs, errs, done = [], [], 0
    for sub in ARCTIC_SUBS:
        for kind in ("comment", "post"):
            try:
                docs += _search(kind, sub, q, dl)
                done += 1
            except Blocked as e:
                errs.append(f"r/{sub} {kind}s: {e}")
                if "budget" in str(e):
                    break
        if dl.left() < 5:
            break
    # read whole threads for the most-discussed matching posts, and titles for parent posts of matching comments
    posts = sorted((d for d in docs if d["kind"] == "post" and community.matches(d["title"], brand, name, keywords)),
                   key=lambda d: -d["n"])
    seen_threads = set()
    for d in posts[:MAX_THREADS]:
        if d["n"] and d["id"] not in seen_threads:
            seen_threads.add(d["id"])
            try:
                docs += [x for x in _thread(d["id"], dl) if x["kind"] == "comment"]
            except Blocked as e:
                errs.append(f"thread {d['id']}: {e}")
                break
    try:
        titles = _titles([d["link_id"] for d in docs if d["kind"] == "comment" and d["w"]], dl)
    except Blocked as e:
        titles = {}
        errs.append(f"titles: {e}")
    out = leads_from_docs(docs, brand, name, keywords, "Reddit (Arctic Shift)", titles)
    if errs and not out:
        raise Blocked("; ".join(errs[:3]))
    if errs:
        print("reddit_arctic partial:", "; ".join(errs[:4]), flush=True)
    return out


# ---------- source 2: Tavily (discover thread IDs) + Arctic Shift (read them) ----------
THREAD_RX = re.compile(r"reddit\.com/r/([A-Za-z0-9_]+)/comments/([a-z0-9]{5,8})", re.I)


def tavily_threads(brand, name, deadline):
    """Reddit thread IDs (restricted to rep subreddits) that Tavily's reddit.com-only search returns, plus snippet link windows."""
    hdr = {"Content-Type": "application/json", "User-Agent": UA}
    key = os.environ.get("TAVILY_API_KEY")
    hdr.update({"Authorization": f"Bearer {key}"} if key else {"X-Tavily-Access-Mode": "keyless"})
    subs = {s.lower() for s in ARCTIC_SUBS + community.REDDIT_SUBS}
    threads, snippets = {}, []
    for qq in (f"{brand} {name}", f"{brand} {name} weidian"):
        if deadline.left() < 5:
            break

        def load(qq=qq):
            r = requests.post(TAVILY, json={"query": qq, "include_domains": ["reddit.com"], "max_results": 10, "search_depth": "basic"},
                              headers=hdr, timeout=min(30, max(8, deadline.left())))
            if r.status_code in (401, 402, 429, 432, 433):
                raise Blocked(f"Tavily HTTP {r.status_code} (keyless limit reached — set a free TAVILY_API_KEY)")
            r.raise_for_status()
            return [[x.get("url", ""), (x.get("title") or "")[:200], (x.get("content") or "")[:600]] for x in r.json().get("results", [])]
        rows, _ = cached(f"tavily|{qq.lower()}", load, TTL)
        for url, title, content in rows:
            m = THREAD_RX.search(url)
            if m and m.group(1).lower() in subs:
                threads.setdefault(m.group(2).lower(), (m.group(1), title))
                snippets.append((m.group(1), m.group(2).lower(), title, content))
    return threads, snippets


def reddit_search(brand, name, keywords):
    dl = Deadline(SEARCH_BUDGET_S)
    threads, snippets = tavily_threads(brand, name, dl)
    if not threads:
        return []
    docs, errs = [], []
    # snippet text itself (only if the search engine's excerpt happens to contain an item link)
    for sub, tid, title, content in snippets:
        w = link_windows(content)
        if w:
            docs.append({"kind": "post", "id": tid, "sub": sub, "title": title, "n": 0, "w": w})
    for tid in list(threads)[:MAX_THREADS]:
        try:
            docs += _thread(tid, dl)
        except Blocked as e:
            errs.append(f"thread {tid}: {e}")
            break
    out = leads_from_docs(docs, brand, name, keywords, "Reddit via search")
    if errs and not out:
        raise Blocked("; ".join(errs[:2]))
    return out
