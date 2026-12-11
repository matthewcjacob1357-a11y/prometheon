"""Background scan job: discover listings, capture evidence, score, store."""
import hashlib, io, json, re, threading, traceback
from concurrent.futures import ThreadPoolExecutor
import numpy as np
from PIL import Image
import db, clip, scoring, sources, community

MAX_IMAGES = 60          # CLIP passes per scan (free tier has ~0.1 CPU)
PER_SOURCE = 30
MAX_LEADS = 40          # community leads per scan
MAX_RESOLVE = 20        # marketplace item pages fetched per scan to resolve leads
_scan_gate = threading.Semaphore(1)  # one scan at a time on the free instance


def norm_seller(name):
    s = (name or "").lower()
    s = re.sub(r"\b(co|ltd|limited|inc|llc|company|corp|corporation|trading|trade|store|shop|official|factory|firm|technology|tech)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def dhash(img, size=8):
    g = img.convert("L").resize((size + 1, size), Image.BILINEAR)
    a = np.asarray(g, dtype=np.int16)
    bits = (a[:, 1:] > a[:, :-1]).flatten()
    return "%016x" % int("".join("1" if b else "0" for b in bits), 2)


def make_thumb(raw, px=320):
    im = Image.open(io.BytesIO(raw))
    im.draft("RGB", (px * 2, px * 2))
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (255, 255, 255))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    im = im.convert("RGB")
    im.thumbnail((px, px))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=82)
    return im, buf.getvalue()


def queries_for(product):
    brand, name = product["brand"].strip(), product["name"].strip()
    model = name if brand.lower() in name.lower() else f"{brand} {name}"
    short_brand = brand.split()[-1] if len(brand.split()) > 1 else brand
    model_only = re.sub(re.escape(brand), "", name, flags=re.I).strip() or name
    model_words = [w for w in re.split(r"\s+", model_only) if len(w) > 2]
    kws = [k.strip() for k in (product.get("keywords") or "").split(",") if k.strip()]
    qs = [model, f"{short_brand} {model_only}"]
    if model_words:
        qs.append(f"{short_brand} {model_words[0]}")
    qs += [f"{short_brand} {k}" for k in kws[:2]] + [brand]
    seen, out = set(), []
    for qy in qs:
        k = qy.lower()
        if k not in seen:
            seen.add(k)
            out.append(qy)
    return out


def _set(scan_id, **kw):
    cols = ", ".join(f"{k}=?" for k in kw)
    db.x(f"UPDATE scans SET {cols} WHERE id=?", (*kw.values(), scan_id))


def start(product_id, user_id, ip_hash):
    row = db.x("INSERT INTO scans(product_id, user_id, ip_hash, status, progress, message, started_at) "
               "VALUES(?,?,?,?,?,?,?) RETURNING id", (product_id, user_id, ip_hash, "queued", 0, "Queued", db.now_iso()))
    t = threading.Thread(target=_run, args=(row["id"], product_id), daemon=True)
    t.start()
    return row["id"]


def _run(scan_id, product_id):
    with _scan_gate:
        try:
            _scan(scan_id, product_id)
        except Exception as e:
            traceback.print_exc()
            _set(scan_id, status="error", message=f"Scan failed: {e.__class__.__name__}", finished_at=db.now_iso())


def _scan(scan_id, product_id):
    p = db.one("SELECT * FROM products WHERE id=?", (product_id,))
    offs = db.q("SELECT id, emb FROM official_images WHERE product_id=?", (product_id,))
    off_ids = [o["id"] for o in offs]
    off_mat = np.stack([clip.from_bytes(o["emb"]) for o in offs]) if offs else None
    _set(scan_id, status="running", progress=0.02, message="Searching marketplaces")
    status, found = {}, {}
    srcs = sources.active_sources()
    for si, (sname, fn) in enumerate(srcs):
        got, notes = 0, []
        for qy in queries_for(p):
            if got >= PER_SOURCE:
                break
            try:
                items, hit = sources.cached(f"{sname}|{qy.lower()}", lambda: fn(qy, PER_SOURCE))
                notes.append(f"'{qy}': {len(items)}{' (cached)' if hit else ''}")
                for it in items:
                    k = (it["platform"], str(it["item_id"]))
                    if k not in found and got < PER_SOURCE:
                        found[k] = it
                        got += 1
            except sources.Blocked as e:
                notes.append(f"'{qy}': {e}")
                break
            except Exception as e:
                notes.append(f"'{qy}': error {e.__class__.__name__}")
        status[sname] = {"ok": got > 0, "results": got, "notes": notes}
        _set(scan_id, progress=0.05 + 0.15 * (si + 1) / len(srcs), sources=json.dumps(status),
             message=f"Searched {sname}: {got} candidates")
    for name, why in sources.SKIPPED:
        status.setdefault(name, {"ok": False, "results": 0, "notes": [f"skipped: {why}"], "skipped": True})
    if not sources.ebay_enabled():
        status["eBay (Browse API)"] = {"ok": False, "results": 0, "skipped": True,
                                       "notes": ["not configured: needs free eBay developer keys (EBAY_CLIENT_ID/SECRET)"]}

    for name, why in community.COMMUNITY_SKIPPED:
        status.setdefault(name, {"ok": False, "results": 0, "notes": [f"skipped: {why}"], "skipped": True, "community": True})
    if not community.reddit_enabled():
        status["Reddit (official Data API)"] = {"ok": False, "results": 0, "skipped": True, "community": True,
                                                "notes": ["not configured: Reddit has closed new API access (see Arctic Shift / search sources above)"]}

    # ---- community leads: rep finds catalogs, Telegram channels, sheets, Reddit API ----
    _set(scan_id, message="Searching rep community sources")
    leads = {}
    for cname, fn in community.community_sources():
        try:
            got = fn(p["brand"], p["name"], p["keywords"] or "")
            for ld in got:
                leads.setdefault((ld["platform"], ld["item_id"]), []).append(ld)
            status[cname] = {"ok": bool(got), "results": len(got), "community": True,
                             "notes": [f"{len(got)} matching mentions" if got else "no matching mentions"]}
        except sources.Blocked as e:
            status[cname] = {"ok": False, "results": 0, "community": True, "notes": [str(e)]}
        except Exception as e:
            status[cname] = {"ok": False, "results": 0, "community": True, "notes": [f"error {e.__class__.__name__}"]}
        _set(scan_id, sources=json.dumps(status), message=f"Searched {cname}")
    ranked = sorted(leads.items(), key=lambda kv: -len(kv[1]))[:MAX_LEADS]
    resolved_n = 0
    for (plat, iid), lds in ranked:
        k = (plat, iid)
        if k in found:
            found[k]["mentions"] = lds
            continue
        base = next((l for l in lds if l.get("image_url")), lds[0])
        it = {"platform": plat, "item_id": iid, "url": community.item_url(plat, iid), "title": base["title"],
              "price": next((l["price"] for l in lds if l.get("price")), None), "price_max": None, "currency": "USD",
              "image_url": base.get("image_url"), "seller_key": next((l["shop_key"] for l in lds if l.get("shop_key")), None),
              "seller_name": next((l["shop_name"] for l in lds if l.get("shop_name")), None), "seller_url": None, "mentions": lds}
        if plat in community.RESOLVERS and resolved_n < MAX_RESOLVE:
            resolved_n += 1
            r = community.resolve(plat, iid)
            if r:
                if r.get("title"):
                    it["title"] = f"{r['title']} — listed in community as “{base['title'][:120]}”"
                if r.get("price_cny"):
                    it["price"] = round(r["price_cny"] * community.CNY_USD, 2)
                it["image_url"] = r.get("image_url") or it["image_url"]
                if r.get("shop_key"):
                    it["seller_key"], it["seller_name"], it["seller_url"] = r["shop_key"], r.get("shop_name"), r.get("shop_url")
                it["resolved"] = True
        if it["seller_key"] and plat == "Weidian" and not it["seller_url"]:
            it["seller_url"] = f"https://weidian.com/?userid={it['seller_key']}"
        found[k] = it
    status["Item-page resolver (Weidian / 1688)"] = {"ok": resolved_n > 0, "results": sum(1 for v in found.values() if v.get("resolved")),
                                                     "community": True, "notes": [f"{resolved_n} item pages fetched; Taobao item pages are robots-disallowed"]}
    _set(scan_id, sources=json.dumps(status))

    items = list(found.values())
    # Text-only pre-score to decide which images get a (slow) CLIP pass.
    for it in items:
        it["_pre"], _, _ = scoring.risk(None, it.get("price"), p["retail_price"], it["title"], p["brand"], p["name"], p["keywords"],
                                        mentions=len(it.get("mentions") or []))
    items.sort(key=lambda it: -it["_pre"])
    now = db.now_iso()

    def download(it):
        try:
            return sources.fetch_image(it["image_url"]) if it.get("image_url") else None
        except Exception:
            return None

    n, done = len(items), 0
    with ThreadPoolExecutor(4) as ex:
        raws = list(ex.map(download, items))
    for idx, (it, raw) in enumerate(zip(items, raws)):
        seller_id = None
        if it.get("seller_key"):
            s = db.x("INSERT INTO sellers(platform, seller_key, seller_name, seller_url, norm_name, first_seen, last_seen) "
                     "VALUES(?,?,?,?,?,?,?) ON CONFLICT(platform, seller_key) DO UPDATE SET last_seen=EXCLUDED.last_seen, "
                     "seller_name=EXCLUDED.seller_name RETURNING id",
                     (it["platform"], it["seller_key"], it.get("seller_name"), it.get("seller_url"),
                      norm_seller(it.get("seller_name") or it["seller_key"]), now, now))
            seller_id = s["id"]
        prev = db.one("SELECT id, emb, image_url FROM listings WHERE platform=? AND item_id=?", (it["platform"], str(it["item_id"])))
        thumb = sha = dh = None
        emb = prev["emb"] if prev and prev["image_url"] == it.get("image_url") else None
        if raw:
            try:
                im, thumb = make_thumb(raw)
                sha = hashlib.sha256(raw).hexdigest()
                dh = dhash(im)
                if emb is None and done < MAX_IMAGES and off_mat is not None and clip.available():
                    emb = clip.to_bytes(clip.embed(im))
                    done += 1
            except Exception:
                pass
        lst = db.x("INSERT INTO listings(platform, item_id, url, title, seller_id, image_url, thumb, img_sha256, dhash, emb, first_seen, last_seen) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(platform, item_id) DO UPDATE SET url=EXCLUDED.url, title=EXCLUDED.title, "
                   "seller_id=COALESCE(EXCLUDED.seller_id, listings.seller_id), image_url=EXCLUDED.image_url, "
                   "thumb=COALESCE(EXCLUDED.thumb, listings.thumb), img_sha256=COALESCE(EXCLUDED.img_sha256, listings.img_sha256), "
                   "dhash=COALESCE(EXCLUDED.dhash, listings.dhash), emb=COALESCE(EXCLUDED.emb, listings.emb), last_seen=EXCLUDED.last_seen RETURNING id, emb",
                   (it["platform"], str(it["item_id"]), it["url"], it["title"][:500], seller_id, it.get("image_url"),
                    thumb, sha, dh, emb, now, now))
        cos, matched = None, None
        if lst["emb"] is not None and off_mat is not None:
            sims = off_mat @ clip.from_bytes(lst["emb"])
            j = int(np.argmax(sims))
            cos, matched = float(sims[j]), off_ids[j]
        price = it.get("price") if (it.get("currency") or "USD") == "USD" else None
        mlist = it.get("mentions") or []
        score, parts, flags = scoring.risk(cos, price, p["retail_price"], it["title"], p["brand"], p["name"], p["keywords"],
                                           mentions=len(mlist))
        if mlist:
            flags["mentions"] = len(mlist)
            flags["mention_sources"] = sorted({m["source"] for m in mlist})
            flags["mention_urls"] = sorted({m["source_url"] for m in mlist})[:10]
            for m in mlist:
                db.x("INSERT INTO mentions(product_id, scan_id, platform, item_id, source, source_url, context, seen_at) VALUES(?,?,?,?,?,?,?,?)",
                     (product_id, scan_id, it["platform"], str(it["item_id"]), m["source"], m["source_url"], m.get("context") or m["title"], now))
        db.x("INSERT INTO sightings(scan_id, product_id, listing_id, price, price_max, currency, captured_at, similarity, "
             "matched_image_id, risk, parts, flags) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
             (scan_id, product_id, lst["id"], it.get("price"), it.get("price_max"), it.get("currency"), now,
              cos, matched, score, json.dumps(parts), json.dumps(flags)))
        if idx % 4 == 0:
            _set(scan_id, progress=0.2 + 0.8 * (idx + 1) / max(n, 1), message=f"Captured & scored {idx + 1}/{n} listings")
    _set(scan_id, status="done", progress=1.0, n_results=n, finished_at=db.now_iso(),
         message=f"Done: {n} candidate listings, {done} new image matches", sources=json.dumps(status))
