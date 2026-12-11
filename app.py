"""BrandGuard — open-source anti-counterfeiting research tool (portfolio project)."""
import csv, functools, hashlib, io, json, os, secrets, time, urllib.parse
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from flask import (Flask, Response, abort, g, jsonify, redirect, render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
import db, clip, scan, scoring, sources

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config.update(MAX_CONTENT_LENGTH=16 * 1024 * 1024, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=bool(os.environ.get("RENDER")), SESSION_COOKIE_HTTPONLY=True,
                  PERMANENT_SESSION_LIFETIME=30 * 86400)
NY = ZoneInfo("America/New_York")
SALT = hashlib.sha256((app.secret_key + "ip").encode()).hexdigest()[:16]

# Rate limits: (count, window seconds)
LIMITS = {
    "anon": {"scan": [(4, 3600), (12, 86400)], "product": [(3, 86400)]},
    "user": {"scan": [(20, 3600), (100, 86400)], "product": [(20, 86400)], "api": [(300, 3600)], "export": [(60, 3600)]},
}
SORTS = {"risk": "risk DESC", "similarity": "similarity DESC", "price": "price ASC", "platform": "platform ASC, risk DESC"}

db.init()


# ---------------- helpers ----------------
def client_ip():
    return (request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0] or "?").strip()


def ip_hash():
    return hashlib.sha256((SALT + client_ip()).encode()).hexdigest()[:16]


def current_user():
    if "u" not in g:
        uid = session.get("uid")
        g.u = db.one("SELECT id, email, purpose, created_at, api_token FROM users WHERE id=?", (uid,)) if uid else None
    return g.u


def rate_ok(kind, user=None):
    who = f"u{user['id']}" if user else f"ip{ip_hash()}"
    tier = LIMITS["user" if user else "anon"].get(kind, [])
    now = time.time()
    for limit, window in tier:
        n = db.one("SELECT COUNT(*) AS n FROM rate_events WHERE rkey=? AND kind=? AND at>?", (who, kind, now - window))["n"]
        if n >= limit:
            return False, f"Rate limit reached ({limit} per {'hour' if window == 3600 else 'day'}). " + \
                ("" if user else "Free researcher accounts get higher limits.")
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
    if request.method == "POST" and not request.path.startswith("/api/"):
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


def require_user(fn):
    @functools.wraps(fn)
    def w(*a, **k):
        if not current_user():
            return redirect(url_for("login", next=request.path))
        return fn(*a, **k)
    return w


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
    return rows


def public_row(r, full):
    d = {
        "listing_id": r["lid"], "platform": r["platform"], "title": r["title"], "price": r["price"],
        "price_max": r["price_max"], "currency": r["currency"], "risk_score": r["risk"],
        "visual_similarity": None if r["similarity"] is None else round(r["similarity"], 4),
        "score_components": r["parts"], "indicators": r["flags"], "matched_official_image_id": r["matched_image_id"],
        "captured_at_utc": r["captured_at"], "captured_at_new_york": fmt_time(r["captured_at"]).split(" · ")[1] if r["captured_at"] else None,
        "first_seen_utc": r["first_seen"], "image_sha256": r["img_sha256"],
    }
    if full:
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
    return Response("User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /img/\n", mimetype="text/plain")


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
                           active=[s for s, _ in sources.active_sources()])


@app.get("/terms")
def terms():
    return render_template("terms.html")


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
    for line in f.get("image_urls", "").split()[:4]:
        if len(raw_imgs) >= 4:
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
                           platform=platform, platforms=platforms, full=bool(u), msg=request.args.get("msg"))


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
CSV_COLS = ["listing_id", "platform", "seller_id", "seller_name", "listing_url", "item_id", "title", "price", "price_max",
            "currency", "risk_score", "visual_similarity", "matched_official_image_id", "captured_at_utc",
            "captured_at_new_york", "first_seen_utc", "image_sha256", "indicators"]


@app.get("/product/<int:pid>/export.csv")
def export_csv(pid):
    p = product_or_404(pid)
    u = current_user()
    if u:
        ok, msg = rate_ok("export", u)
        if not ok:
            abort(429, msg)
        log("export_csv", f"product {pid}", u)
    buf = io.StringIO()
    buf.write("# BrandGuard evidence export. Scores are indicators, not legal determinations. Only the rights holder or "
              "their authorized agent may file takedown notices.\n")
    if not u:
        buf.write("# Public export: seller IDs and URLs are masked. Sign in with a free researcher account for full evidence.\n")
    w = csv.DictWriter(buf, fieldnames=CSV_COLS, extrasaction="ignore")
    w.writeheader()
    for r in latest_rows(pid):
        d = public_row(r, bool(u))
        d["indicators"] = "; ".join(d["indicators"].get("trademark_terms", []) + d["indicators"].get("seller_phrasing", []))
        w.writerow(d)
    fn = f"brandguard_{p['brand']}_{p['name']}".replace(" ", "_")[:80] + ".csv"
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fn}"})


@app.get("/product/<int:pid>/export.json")
@require_user
def export_json(pid):
    p = product_or_404(pid)
    u = current_user()
    ok, msg = rate_ok("export", u)
    if not ok:
        abort(429, msg)
    log("export_json", f"product {pid}", u)
    return jsonify({**product_json(p), "listings": [public_row(r, True) for r in latest_rows(pid)]})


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
    if u:
        log("report", f"product {pid}", u)
    return render_template("report.html", p=p, rows=rows, offs=offs, full=bool(u), minrisk=minrisk,
                           generated=db.now_iso())


# ---------------- researcher views ----------------
def linked_sellers(seller):
    """Cross-platform links: same normalized business name, or shared listing photos (dHash distance <= 6)."""
    links = {}
    if seller.get("norm_name") and len(seller["norm_name"]) >= 5:
        for s in db.q("SELECT id, platform, seller_key, seller_name FROM sellers WHERE norm_name=? AND id<>?",
                      (seller["norm_name"], seller["id"])):
            links.setdefault(s["id"], {**s, "reasons": set()})["reasons"].add("same normalized business name")
    mine = db.q("SELECT id, dhash FROM listings WHERE seller_id=? AND dhash IS NOT NULL", (seller["id"],))
    if mine:
        others = db.q("SELECT l.id, l.dhash, l.platform, l.seller_id, se.seller_key, se.seller_name FROM listings l "
                      "LEFT JOIN sellers se ON se.id=l.seller_id WHERE l.dhash IS NOT NULL AND "
                      "(l.seller_id IS NULL OR l.seller_id<>?) LIMIT 20000", (seller["id"],))
        for m in mine:
            a = int(m["dhash"], 16)
            for o in others:
                if bin(a ^ int(o["dhash"], 16)).count("1") <= 6:
                    key = o["seller_id"] or f"listing-{o['id']}"
                    e = links.setdefault(key, {"id": o["seller_id"], "platform": o["platform"], "seller_key": o["seller_key"],
                                               "seller_name": o["seller_name"] or f"(seller not exposed) listing #{o['id']}",
                                               "listing_id": o["id"], "reasons": set()})
                    e["reasons"].add("shares a near-identical listing photo")
    for e in links.values():
        e["reasons"] = sorted(e["reasons"])
    return list(links.values())


def seller_data(sid):
    s = db.one("SELECT * FROM sellers WHERE id=?", (sid,))
    if not s:
        return None
    ls = db.q("SELECT l.id, l.platform, l.item_id, l.url, l.title, l.first_seen, l.last_seen, "
              "(SELECT MAX(risk) FROM sightings x WHERE x.listing_id=l.id) AS max_risk, "
              "(SELECT price FROM sightings x WHERE x.listing_id=l.id ORDER BY x.id DESC LIMIT 1) AS price "
              "FROM listings l WHERE l.seller_id=? ORDER BY max_risk DESC", (sid,))
    hist = db.q("SELECT SUBSTR(s.captured_at,1,10) AS day, COUNT(DISTINCT s.listing_id) AS listings, AVG(s.risk) AS avg_risk, "
                "MIN(s.price) AS min_price FROM sightings s JOIN listings l ON l.id=s.listing_id WHERE l.seller_id=? "
                "GROUP BY SUBSTR(s.captured_at,1,10) ORDER BY day", (sid,))
    return s, ls, hist


@app.get("/sellers")
@require_user
def sellers():
    rows = db.q("SELECT se.id, se.platform, se.seller_key, se.seller_name, se.first_seen, se.last_seen, "
                "COUNT(DISTINCT l.id) AS n, MAX(s.risk) AS max_risk, AVG(s.risk) AS avg_risk FROM sellers se "
                "JOIN listings l ON l.seller_id=se.id JOIN sightings s ON s.listing_id=l.id "
                "GROUP BY se.id, se.platform, se.seller_key, se.seller_name, se.first_seen, se.last_seen "
                "ORDER BY max_risk DESC LIMIT 300")
    return render_template("sellers.html", rows=rows)


@app.get("/seller/<int:sid>")
@require_user
def seller(sid):
    d = seller_data(sid)
    if not d:
        abort(404)
    s, ls, hist = d
    log("seller_view", f"seller {sid}", current_user())
    return render_template("seller.html", s=s, ls=ls, hist=hist, links=linked_sellers(s))


# ---------------- accounts ----------------
@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        return render_template("signup.html")
    f = request.form
    email, pw, purpose = f.get("email", "").strip().lower()[:200], f.get("password", ""), f.get("purpose", "").strip()[:300]
    err = None
    if "@" not in email or "." not in email.split("@")[-1]:
        err = "Enter a valid email address."
    elif len(pw) < 10:
        err = "Password must be at least 10 characters."
    elif len(purpose) < 10:
        err = "Describe your research purpose in one line (10+ characters)."
    elif f.get("terms") != "yes":
        err = "You must accept the terms of use."
    elif db.one("SELECT id FROM users WHERE email=?", (email,)):
        err = "An account with that email already exists."
    if not err:
        ok, msg = rate_ok("signup")
        if not ok:
            err = "Too many sign-ups from this network today."
    if err:
        return render_template("signup.html", error=err, form=f), 400
    u = db.x("INSERT INTO users(email, pw_hash, purpose, terms_accepted_at, created_at, api_token) VALUES(?,?,?,?,?,?) RETURNING id",
             (email, generate_password_hash(pw), purpose, db.now_iso(), db.now_iso(), "bg_" + secrets.token_urlsafe(32)))
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    return redirect(url_for("account"))


LIMITS["anon"]["signup"] = [(5, 86400)]
LIMITS["anon"]["login"] = [(20, 3600)]


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("login.html", nxt=request.args.get("next", "/"))
    ok, msg = rate_ok("login")
    if not ok:
        return render_template("login.html", error="Too many attempts; try again later.", nxt="/"), 429
    u = db.one("SELECT id, pw_hash FROM users WHERE email=?", (request.form.get("email", "").strip().lower(),))
    if not u or not check_password_hash(u["pw_hash"], request.form.get("password", "")):
        return render_template("login.html", error="Wrong email or password.", nxt=request.form.get("next", "/")), 401
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    nxt = request.form.get("next", "/")
    return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else "/")


@app.post("/logout")
def logout():
    session.clear()
    return redirect("/")


@app.route("/account", methods=["GET", "POST"])
@require_user
def account():
    u = current_user()
    if request.method == "POST" and request.form.get("action") == "rotate":
        db.x("UPDATE users SET api_token=? WHERE id=?", ("bg_" + secrets.token_urlsafe(32), u["id"]))
        return redirect(url_for("account"))
    logs = db.q("SELECT kind, detail, at FROM search_log WHERE user_id=? ORDER BY id DESC LIMIT 50", (u["id"],))
    return render_template("account.html", u=u, logs=logs)


# ---------------- read-only JSON API (researchers) ----------------
def api_user():
    tok = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    u = db.one("SELECT id, email FROM users WHERE api_token=?", (tok,)) if tok.startswith("bg_") else None
    if not u:
        abort(Response(json.dumps({"error": "missing or invalid API token (Authorization: Bearer bg_...)"}), 401,
                       mimetype="application/json"))
    ok, msg = rate_ok("api", u)
    if not ok:
        abort(Response(json.dumps({"error": msg}), 429, mimetype="application/json"))
    log("api", request.full_path, u)
    return u


@app.get("/api/v1/products")
def api_products():
    api_user()
    return jsonify([{k: p[k] for k in ("id", "name", "brand", "retail_price", "currency", "created_at")}
                    for p in db.q("SELECT * FROM products ORDER BY id DESC LIMIT 500")])


@app.get("/api/v1/products/<int:pid>/listings")
def api_listings(pid):
    api_user()
    p = product_or_404(pid)
    rows = latest_rows(pid, request.args.get("sort", "risk"), request.args.get("platform"))
    return jsonify({**product_json(p), "listings": [public_row(r, True) for r in rows]})


@app.get("/api/v1/listings/<int:lid>")
def api_listing(lid):
    api_user()
    l = db.one("SELECT l.id, l.platform, l.item_id, l.url, l.title, l.img_sha256, l.first_seen, l.last_seen, l.seller_id, "
               "se.seller_key, se.seller_name FROM listings l LEFT JOIN sellers se ON se.id=l.seller_id WHERE l.id=?", (lid,))
    if not l:
        abort(404)
    hist = db.q("SELECT product_id, price, currency, captured_at, similarity, risk, parts, flags FROM sightings WHERE listing_id=? ORDER BY id", (lid,))
    for h in hist:
        h["parts"], h["flags"] = json.loads(h["parts"] or "{}"), json.loads(h["flags"] or "{}")
    return jsonify(listing=l, sightings=hist)


@app.get("/api/v1/sellers/<int:sid>")
def api_seller(sid):
    api_user()
    d = seller_data(sid)
    if not d:
        abort(404)
    s, ls, hist = d
    return jsonify(seller={k: s[k] for k in ("id", "platform", "seller_key", "seller_name", "seller_url", "first_seen", "last_seen")},
                   listings=ls, history=hist, linked=linked_sellers(s))


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(429)
def err(e):
    return render_template("error.html", e=e), e.code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), debug=False, threaded=True)
