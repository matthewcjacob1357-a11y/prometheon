"""Prometheon — open-source anti-counterfeiting research tool (portfolio project)."""
import csv, functools, hashlib, io, json, os, re, secrets, time, urllib.parse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import (Flask, Response, abort, g, jsonify, redirect, render_template, request, session, url_for)
import db, clip, community, product_import, scan, scoring, sources

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(MAX_CONTENT_LENGTH=16 * 1024 * 1024, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")), SESSION_COOKIE_HTTPONLY=True,
                  PERMANENT_SESSION_LIFETIME=30 * 86400)
NY = ZoneInfo("America/New_York")
SALT = hashlib.sha256((app.secret_key + "ip").encode()).hexdigest()[:16]

# Rate limits: (count, window seconds)
LIMITS = {
    "anon": {"scan": [(4, 3600), (12, 86400)], "product": [(3, 86400)], "export": [(30, 3600)], "import": [(20, 3600)]},
    "user": {"scan": [(20, 3600), (100, 86400)], "product": [(20, 86400)], "api": [(300, 3600)], "export": [(60, 3600)], "import": [(60, 3600)]},
}
SORTS = {"risk": "risk DESC", "similarity": "similarity DESC", "price": "price ASC", "platform": "platform ASC, risk DESC"}

db.init()

# One-off data copy to a new database, only when NEON_MIGRATE_URL is set (see migrate_db.py).
if os.environ.get("NEON_MIGRATE_URL"):
    import migrate_db
    migrate_db.maybe_run()


# ---------------- helpers ----------------
def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0] or "?").strip()


def ip_hash():
    return hashlib.sha256((SALT + client_ip()).encode()).hexdigest()[:16]


# Accounts are not enabled yet. Everything is public: on-page views are masked, evidence exports are full.
# Hook for later: return the signed-in user here (session-based) and the rest of the app (rate tiers,
# per-user logging, owner_id on products, users table in db.py) already accepts it.
ACCOUNTS_ENABLED = False


def current_user():
    return None


def rate_ok(kind, user=None):
    who = f"u{user['id']}" if user else f"ip{ip_hash()}"
    tier = LIMITS["user" if user else "anon"].get(kind, [])
    now = time.time()
    for limit, window in tier:
        n = db.one("SELECT COUNT(*) AS n FROM rate_events WHERE rkey=? AND kind=? AND at>?", (who, kind, now - window))["n"]
        if n >= limit:
            return False, f"Rate limit reached ({limit} per {'hour' if window == 3600 else 'day'}). Please try again later."
    db.x("INSERT INTO rate_events(rkey, kind, at) VALUES(?,?,?)", (who, kind, now))
    if secrets.randbelow(50) == 0:
        db.x("DELETE FROM rate_events WHERE at<?", (now - 2 * 86400,))
    return True, ""


def log(kind, detail, user=None):
    db.x("INSERT INTO search_log(user_id, ip_hash, kind, detail, at) VALUES(?,?,?,?,?)",
         (user["id"] if user else None, ip_hash(), kind, (detail or "")[:500], db.now_iso()))


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


@app.before_request
def _csrf():
    if request.method == "POST":
        if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "-")):
            abort(400, "Form expired — reload the page and try again.")


def mask_text(s, keep=2):
    if not s:
        return "—"
    out = []
    for w in str(s).split():
        out.append(w if len(w) <= keep else w[:keep] + "•" * min(5, len(w) - keep))
    return " ".join(out)


def mask_id(s):
    s = str(s or "")
    if not s:
        return "—"
    if len(s) <= 4:
        return s[0] + "•••"
    return s[:2] + "•" * min(6, len(s) - 4) + s[-2:]


def mask_url(u):
    if not u:
        return "—"
    p = urllib.parse.urlsplit(u)
    host = p.netloc
    parts = host.split(".")
    if len(parts) > 3:  # seller subdomains (e.g. shopname.en.made-in-china.com) identify the seller
        host = mask_id(parts[0]) + "." + ".".join(parts[1:])
    seg = [s for s in p.path.split("/") if s]
    return host + ("/" + seg[0][:3] + "•••••/…" if seg else "/")


def fmt_time(iso):
    if not iso:
        return "—"
    dt = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    ny = dt.astimezone(NY)
    return f"{dt:%Y-%m-%d %H:%M} UTC · {ny:%b %-d, %Y %-I:%M %p} {ny.tzname()}"


app.jinja_env.globals.update(csrf_token=csrf_token, current_user=current_user, fmt_time=fmt_time,
                             mask_text=mask_text, mask_id=mask_id, mask_url=mask_url, weights=scoring.WEIGHTS)


# Listing links and seller IDs shown on the product page (owner request, 2026-12-10), plus seller-ID fallbacks.
def safe_http(u):
    """Return u if it is an http(s) URL (protocol-relative //... becomes https:), else None."""
    u = (u or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    try:
        p = urllib.parse.urlsplit(u)
    except ValueError:
        return None
    return u if p.scheme in ("http", "https") and p.netloc else None


def short_url(u, keep=34):
    """Domain plus a shortened path, e.g. 'weidian.com/item.html?itemID=77…'."""
    if not u:
        return "—"
    p = urllib.parse.urlsplit(u)
    host = p.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    rest = p.path + (("?" + p.query) if p.query else "")
    if rest in ("", "/"):
        return host
    return host + (rest if len(rest) <= keep else rest[:keep - 1] + "…")


def seller_profile_url(platform, key, seller_url=None):
    """Stored seller/store URL if usable, else a profile URL built from the seller ID where the marketplace allows."""
    u = safe_http(seller_url)
    if u:
        return u
    if not key:
        return None
    k = urllib.parse.quote(str(key), safe="")
    if platform == "Weidian" and str(key).isdigit():
        return f"https://weidian.com/?userid={k}"
    if platform == "eBay":
        return f"https://www.ebay.com/usr/{k}"
    if platform == "Made-in-China" and re.fullmatch(r"[a-z0-9-]+", str(key), re.I):
        return f"https://{k}.en.made-in-china.com/"
    return None


def fill_seller(r):
    """Fill a missing seller ID from other stored data. Made-in-China listing URLs sit on the supplier's own
    showroom subdomain (<seller>.en.made-in-china.com), which is the same ID the search parser stores."""
    r["seller_derived"] = False
    if not r.get("seller_key") and r.get("platform") == "Made-in-China":
        host = urllib.parse.urlsplit(r.get("url") or "").netloc.lower()
        parts = host.split(".")
        if len(parts) == 4 and parts[1:] == ["en", "made-in-china", "com"] and parts[0] not in ("www", "en"):
            r["seller_key"] = parts[0]
            r["seller_url"] = r.get("seller_url") or f"https://{host}/"
            r["seller_derived"] = True
    r["seller_link"] = seller_profile_url(r.get("platform"), r.get("seller_key"), r.get("seller_url"))
    r["seller_url"] = r["seller_link"] or r.get("seller_url")
    r["listing_link"] = safe_http(r.get("url"))
    r["short_url"] = short_url(r.get("url"))
    return r


def product_or_404(pid):
    p = db.one("SELECT * FROM products WHERE id=?", (pid,))
    if not p:
        abort(404)
    return p


def latest_rows(pid, sort="risk", platform=None):
    """Latest sighting per listing for a product, joined with listing + seller."""
    sql = ("SELECT s.id AS sid, s.price, s.price_max, s.currency, s.captured_at, s.similarity, s.matched_image_id, s.risk, "
           "s.parts, s.flags, l.id AS lid, l.platform, l.item_id, l.url, l.title, l.img_sha256, l.first_seen, l.last_seen, "
           "se.id AS seller_id, se.seller_key, se.seller_name, se.seller_url "
           "FROM sightings s JOIN listings l ON l.id=s.listing_id LEFT JOIN sellers se ON se.id=l.seller_id "
           "WHERE s.id IN (SELECT MAX(id) FROM sightings WHERE product_id=? GROUP BY listing_id)")
    args = [pid]
    if platform:
        sql += " AND l.platform=?"
        args.append(platform)
    order = SORTS.get(sort, SORTS["risk"])
    order = order.replace("similarity DESC", "COALESCE(s.similarity, -1) DESC").replace("price ASC", "COALESCE(s.price, 1e12) ASC")
    order = order.replace("platform ASC", "l.platform ASC").replace("risk DESC", "s.risk DESC")
    rows = db.q(sql + " ORDER BY " + order, tuple(args))
    for r in rows:
        r["parts"] = json.loads(r["parts"] or "{}")
        r["flags"] = json.loads(r["flags"] or "{}")
        fill_seller(r)
    return rows


def store_mentions(rows):
    """Aggregate community mentions by marketplace store (seller/store mentions evidence)."""
    agg = {}
    for r in rows:
        n = r["flags"].get("mentions")
        if not n:
            continue
        key = (r["platform"], r["seller_key"] or f"item {r['item_id']}")
        a = agg.setdefault(key, {"platform": r["platform"], "seller_key": r["seller_key"], "seller_name": r["seller_name"],
                                 "seller_url": r["seller_url"], "items": 0, "mentions": 0, "sources": set(), "max_risk": 0,
                                 "item_ids": []})
        a["items"] += 1
        a["mentions"] += n
        a["sources"].update(r["flags"].get("mention_sources", []))
        a["max_risk"] = max(a["max_risk"], r["risk"] or 0)
        a["item_ids"].append(r["item_id"])
    out = sorted(agg.values(), key=lambda x: (-x["mentions"], -x["max_risk"]))
    for x in out:
        x["sources"] = sorted(x["sources"])
    return out


def public_row(r, full):
    d = {
        "listing_id": r["lid"], "platform": r["platform"], "title": r["title"], "price": r["price"],
        "price_max": r["price_max"], "currency": r["currency"], "risk_score": r["risk"],
        "visual_similarity": None if r["similarity"] is None else round(r["similarity"], 4),
        "score_components": r["parts"], "indicators": r["flags"], "matched_official_image_id": r["matched_image_id"],
        "captured_at_utc": r["captured_at"], "captured_at_new_york": fmt_time(r["captured_at"]).split(" · ")[1] if r["captured_at"] else None,
        "first_seen_utc": r["first_seen"], "image_sha256": r["img_sha256"],
        "community_mentions": r["flags"].get("mentions", 0),
        "mention_sources": "; ".join(r["flags"].get("mention_sources", [])),
    }
    if full:
        d["mention_urls"] = " ".join(r["flags"].get("mention_urls", []))
        d.update(listing_url=r["url"], item_id=r["item_id"], seller_id=r["seller_key"], seller_name=r["seller_name"],
                 seller_url=r["seller_url"], seller_record=r["seller_id"])
    else:
        d.update(listing_url=mask_url(r["url"]), item_id=mask_id(r["item_id"]), seller_id=mask_id(r["seller_key"]),
                 seller_name=mask_text(r["seller_name"]))
    return d


# ---------------- pages ----------------
@app.get("/healthz")
def healthz():
    return {"ok": True, "clip": clip.available()}


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nAllow: /\nDisallow: /img/\nDisallow: /scan/\nDisallow: /product/*/export.csv\nDisallow: /product/*/export.json\nDisallow: /product/*/report\n", mimetype="text/plain")


def index_page(error=None, code=200):
    return render_template("index.html", products=list_products(), active=[s for s, _ in sources.active_sources()], error=error), code


def list_products():
    return db.q("SELECT p.*, (SELECT COUNT(DISTINCT listing_id) FROM sightings s WHERE s.product_id=p.id) AS n, "
                 "(SELECT COUNT(DISTINCT listing_id) FROM sightings s WHERE s.product_id=p.id AND s.risk>=60) AS high, "
                 "(SELECT MIN(id) FROM official_images o WHERE o.product_id=p.id) AS img "
                 "FROM products p ORDER BY p.id DESC LIMIT 60")


@app.get("/")
def index():
    return index_page()


@app.get("/about")
def about():
    return render_template("about.html", phrases=[p for p, _ in scoring.PHRASES], skipped=sources.SKIPPED,
                           community_active=[n for n, _ in community.community_sources()], community_skipped=community.COMMUNITY_SKIPPED,
                           channels=community.TELEGRAM_CHANNELS,
                           active=[s for s, _ in sources.active_sources()])


@app.get("/terms")
def terms():
    return render_template("terms.html")


@app.post("/products/import")
def import_product():
    """Fill in name / brand / price / images from an official product page URL (JSON for the add-product form)."""
    u = current_user()
    url = request.form.get("url", "")
    ok, msg = rate_ok("import", u)
    if not ok:
        return jsonify(ok=False, error=msg), 429
    try:
        data = product_import.import_url(url)
    except product_import.Blocked as e:
        log("import_blocked", url, u)
        return jsonify(ok=False, blocked=True, error=str(e)), 200
    except product_import.ImportError_ as e:
        log("import_failed", url, u)
        return jsonify(ok=False, error=str(e)), 200
    except Exception:
        app.logger.exception("product import failed")
        return jsonify(ok=False, error="Something went wrong reading that page. Please enter the details manually."), 200
    log("import", url, u)
    return jsonify(ok=True, **data)


@app.post("/products")
def create_product():
    u = current_user()
    f = request.form
    name, brand = f.get("name", "").strip()[:120], f.get("brand", "").strip()[:80]
    try:
        retail = float(f.get("retail_price", "0").replace(",", "").replace("$", ""))
    except ValueError:
        retail = 0
    if not name or not brand or retail <= 0:
        return index_page("Brand, product name and a retail price (USD) are required.", 400)
    raw_imgs, errs = [], []
    for fs in request.files.getlist("images")[:4]:
        if fs and fs.filename:
            b = fs.read(8_000_001)
            if len(b) <= 8_000_000:
                raw_imgs.append(("upload:" + fs.filename[:80], b))
    # Direct URLs: typed by the user plus any images ticked in the "fetch from product link" preview.
    for line in (f.get("image_urls", "").split()[:4] + f.getlist("import_image"))[:product_import.MAX_IMAGES]:
        if len(raw_imgs) >= product_import.MAX_IMAGES:
            break
        try:
            raw_imgs.append((line[:500], sources.fetch_image(line)))
        except Exception as e:
            errs.append(f"{line[:60]}: {e}")
    imgs = []
    for src, b in raw_imgs:
        try:
            im, th = scan.make_thumb(b, 400)
            imgs.append((src, th, clip.to_bytes(clip.embed(im)) if clip.available() else None, hashlib.sha256(b).hexdigest()))
        except Exception:
            errs.append(f"{src[:60]}: not a readable image")
    if not imgs:
        return index_page("Add at least one official product image (upload or direct image URL). " + "; ".join(errs), 400)
    ok, msg = rate_ok("product", u)
    if not ok:
        return index_page(msg, 429)
    p = db.x("INSERT INTO products(owner_id, name, brand, keywords, retail_price, currency, created_at, created_by) "
             "VALUES(?,?,?,?,?,?,?,?) RETURNING id",
             (u["id"] if u else None, name, brand, f.get("keywords", "").strip()[:300], retail, "USD", db.now_iso(),
              f"u{u['id']}" if u else f"ip{ip_hash()}"))
    for src, th, emb, sha in imgs:
        db.x("INSERT INTO official_images(product_id, source, thumb, emb, sha256, created_at) VALUES(?,?,?,?,?,?)",
             (p["id"], src, th, emb, sha, db.now_iso()))
    log("product", f"{brand} | {name}", u)
    ok, _ = rate_ok("scan", u)
    if ok:
        scan.start(p["id"], u["id"] if u else None, ip_hash())
        log("scan", f"product {p['id']}", u)
    return redirect(url_for("product", pid=p["id"]))


@app.post("/product/<int:pid>/scan")
def rescan(pid):
    product_or_404(pid)
    u = current_user()
    running = db.one("SELECT id FROM scans WHERE product_id=? AND status IN ('queued','running')", (pid,))
    if running:
        return redirect(url_for("product", pid=pid))
    ok, msg = rate_ok("scan", u)
    if not ok:
        return redirect(url_for("product", pid=pid, msg=msg))
    scan.start(pid, u["id"] if u else None, ip_hash())
    log("scan", f"product {pid}", u)
    return redirect(url_for("product", pid=pid))


@app.get("/scan/<int:sid>/status")
def scan_status(sid):
    s = db.one("SELECT id, status, progress, message, n_results FROM scans WHERE id=?", (sid,))
    return jsonify(s or {})


@app.get("/product/<int:pid>")
def product(pid):
    p = product_or_404(pid)
    u = current_user()
    sort = request.args.get("sort", "risk")
    platform = request.args.get("platform") or None
    rows = latest_rows(pid, sort, platform)
    offs = db.q("SELECT id, source, created_at FROM official_images WHERE product_id=?", (pid,))
    last = db.one("SELECT * FROM scans WHERE product_id=? ORDER BY id DESC LIMIT 1", (pid,))
    src_status = json.loads(last["sources"]) if last and last.get("sources") else {}
    platforms = sorted({r["platform"] for r in latest_rows(pid)})
    return render_template("product.html", p=p, rows=rows, offs=offs, last=last, src_status=src_status, sort=sort,
                           stores=store_mentions(latest_rows(pid)),
                           platform=platform, platforms=platforms, full=True,  # product page shows full links + seller IDs (owner request)
                           msg=request.args.get("msg"))


@app.get("/listing/<int:lid>")
def listing(lid):
    u = current_user()
    l = db.one("SELECT l.id, l.platform, l.item_id, l.url, l.title, l.img_sha256, l.dhash, l.first_seen, l.last_seen, "
               "se.id AS seller_id, se.seller_key, se.seller_name, se.seller_url FROM listings l "
               "LEFT JOIN sellers se ON se.id=l.seller_id WHERE l.id=?", (lid,))
    if not l:
        abort(404)
    hist = db.q("SELECT s.*, p.name AS pname, p.brand FROM sightings s JOIN products p ON p.id=s.product_id "
                "WHERE s.listing_id=? ORDER BY s.id DESC LIMIT 100", (lid,))
    for h in hist:
        h["parts"] = json.loads(h["parts"] or "{}")
        h["flags"] = json.loads(h["flags"] or "{}")
    return render_template("listing.html", l=l, hist=hist, full=bool(u))


@app.get("/img/official/<int:iid>")
def img_official(iid):
    r = db.one("SELECT thumb FROM official_images WHERE id=?", (iid,))
    if not r or not r["thumb"]:
        abort(404)
    return Response(r["thumb"], mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/img/listing/<int:lid>")
def img_listing(lid):
    r = db.one("SELECT thumb FROM listings WHERE id=?", (lid,))
    if not r or not r["thumb"]:
        abort(404)
    return Response(r["thumb"], mimetype="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})


# ---------------- exports ----------------
CSV_COLS = ["listing_id", "platform", "seller_id", "seller_name", "seller_url", "listing_url", "item_id", "title", "price", "price_max",
            "currency", "risk_score", "visual_similarity", "matched_official_image_id", "captured_at_utc",
            "captured_at_new_york", "first_seen_utc", "image_sha256", "community_mentions", "mention_sources",
            "mention_urls", "indicators"]


@app.get("/product/<int:pid>/export.csv")
def export_csv(pid):
    p = product_or_404(pid)
    u = current_user()
    ok, msg = rate_ok("export", u)
    if not ok:
        abort(429, msg)
    log("export_csv", f"product {pid}", u)
    buf = io.StringIO()
    buf.write("# Prometheon evidence export. Scores are indicators, not legal determinations. Only the rights holder or "
              "their authorized agent may file takedown notices.\n")
    buf.write("# For research and rights-holder enforcement only. Not a purchasing guide.\n")
    w = csv.DictWriter(buf, fieldnames=CSV_COLS, extrasaction="ignore")
    w.writeheader()
    for r in latest_rows(pid):
        d = public_row(r, True)  # evidence export: full URLs and seller IDs
        d["indicators"] = "; ".join(d["indicators"].get("trademark_terms", []) + d["indicators"].get("seller_phrasing", []))
        w.writerow(d)
    fn = f"prometheon_{p['brand']}_{p['name']}".replace(" ", "_")[:80] + ".csv"
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fn}"})


@app.get("/product/<int:pid>/export.json")
def export_json(pid):
    p = product_or_404(pid)
    u = current_user()
    ok, msg = rate_ok("export", u)
    if not ok:
        abort(429, msg)
    log("export_json", f"product {pid}", u)
    resp = jsonify({**product_json(p), "listings": [public_row(r, True) for r in latest_rows(pid)]})
    resp.headers["Content-Disposition"] = f"attachment; filename=prometheon_product_{pid}.json"
    return resp


def product_json(p):
    return {"product": {k: p[k] for k in ("id", "name", "brand", "keywords", "retail_price", "currency", "created_at")},
            "official_images": [{"id": o["id"], "source": o["source"], "sha256": o["sha256"]}
                                for o in db.q("SELECT id, source, sha256 FROM official_images WHERE product_id=?", (p["id"],))],
            "disclaimer": "Scores are indicators, not legal determinations. Only the rights holder or their agent may file takedowns."}


@app.get("/product/<int:pid>/report")
def report(pid):
    p = product_or_404(pid)
    u = current_user()
    try:
        minrisk = float(request.args.get("min", "50"))
    except ValueError:
        minrisk = 50
    rows = [r for r in latest_rows(pid) if (r["risk"] or 0) >= minrisk]
    offs = db.q("SELECT id, source FROM official_images WHERE product_id=?", (pid,))
    log("report", f"product {pid}", u)
    return render_template("report.html", p=p, rows=rows, offs=offs, full=True, minrisk=minrisk,
                           stores=store_mentions(latest_rows(pid)),
                           generated=db.now_iso())


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(429)
def err(e):
    return render_template("error.html", e=e), e.code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=False, threaded=True)
