"""Tiny DB layer: Postgres when DATABASE_URL is set (Render free Postgres), else local SQLite."""
import os, sqlite3, threading, time

URL = os.environ.get("DATABASE_URL", "").strip()  # tolerate a trailing newline in the env var
IS_PG = URL.startswith("postgres")
_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id {PK}, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL, purpose TEXT,
  terms_accepted_at TEXT, created_at TEXT, api_token TEXT UNIQUE, is_admin INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS products(id {PK}, owner_id INTEGER, name TEXT NOT NULL, brand TEXT NOT NULL,
  keywords TEXT, retail_price {FLOAT}, currency TEXT DEFAULT 'USD', created_at TEXT, created_by TEXT);
CREATE TABLE IF NOT EXISTS official_images(id {PK}, product_id INTEGER NOT NULL, source TEXT, thumb {BLOB},
  emb {BLOB}, sha256 TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS scans(id {PK}, product_id INTEGER NOT NULL, user_id INTEGER, ip_hash TEXT, status TEXT,
  progress {FLOAT} DEFAULT 0, message TEXT, sources TEXT, started_at TEXT, finished_at TEXT, n_results INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS sellers(id {PK}, platform TEXT NOT NULL, seller_key TEXT NOT NULL, seller_name TEXT,
  seller_url TEXT, norm_name TEXT, first_seen TEXT, last_seen TEXT, UNIQUE(platform, seller_key));
CREATE TABLE IF NOT EXISTS listings(id {PK}, platform TEXT NOT NULL, item_id TEXT NOT NULL, url TEXT, title TEXT,
  seller_id INTEGER, image_url TEXT, thumb {BLOB}, img_sha256 TEXT, dhash TEXT, emb {BLOB},
  first_seen TEXT, last_seen TEXT, UNIQUE(platform, item_id));
CREATE TABLE IF NOT EXISTS sightings(id {PK}, scan_id INTEGER, product_id INTEGER NOT NULL, listing_id INTEGER NOT NULL,
  price {FLOAT}, price_max {FLOAT}, currency TEXT, captured_at TEXT, similarity {FLOAT}, matched_image_id INTEGER,
  risk {FLOAT}, parts TEXT, flags TEXT);
CREATE INDEX IF NOT EXISTS ix_sight_prod ON sightings(product_id, listing_id);
CREATE INDEX IF NOT EXISTS ix_sight_list ON sightings(listing_id);
CREATE INDEX IF NOT EXISTS ix_list_seller ON listings(seller_id);
CREATE TABLE IF NOT EXISTS search_log(id {PK}, user_id INTEGER, ip_hash TEXT, kind TEXT, detail TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS rate_events(id {PK}, rkey TEXT NOT NULL, kind TEXT NOT NULL, at {FLOAT} NOT NULL);
CREATE INDEX IF NOT EXISTS ix_rate ON rate_events(rkey, kind, at);
CREATE TABLE IF NOT EXISTS mentions(id {PK}, product_id INTEGER, scan_id INTEGER, platform TEXT, item_id TEXT, source TEXT,
  source_url TEXT, context TEXT, seen_at TEXT);
CREATE INDEX IF NOT EXISTS ix_mentions ON mentions(product_id, platform, item_id);
CREATE TABLE IF NOT EXISTS http_cache(ckey TEXT PRIMARY KEY, body TEXT, at {FLOAT});
"""


def _conn():
    c = getattr(_local, "c", None)
    if c is not None:
        return c
    if IS_PG:
        import psycopg
        from psycopg.rows import dict_row
        c = psycopg.connect(URL, autocommit=True, row_factory=dict_row, connect_timeout=15)
    else:
        path = os.environ.get("SQLITE_PATH", os.path.join(os.path.dirname(__file__), "prometheon.db"))
        c = sqlite3.connect(path, check_same_thread=False, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
    _local.c = c
    return c


def _fix(row):
    d = dict(row)
    for k, v in d.items():
        if isinstance(v, memoryview):
            d[k] = v.tobytes()
    return d


def _run(sql, params, fetch):
    if IS_PG:
        sql = sql.replace("?", "%s")
    for attempt in range(2):
        try:
            c = _conn()
            cur = c.execute(sql, params)
            if fetch:
                return [_fix(r) for r in cur.fetchall()]
            return None
        except Exception as e:  # reconnect once on a dropped Postgres connection
            if IS_PG and attempt == 0 and e.__class__.__name__ in ("OperationalError", "InterfaceError"):
                _local.c = None
                continue
            raise


def q(sql, params=()):
    return _run(sql, params, True)


def one(sql, params=()):
    r = q(sql, params)
    return r[0] if r else None


def x(sql, params=()):
    if "RETURNING" in sql.upper():
        r = _run(sql, params, True)
        return r[0] if r else None
    return _run(sql, params, False)


def blob(b):
    return b


def init():
    s = SCHEMA.replace("{PK}", "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT")
    s = s.replace("{BLOB}", "BYTEA" if IS_PG else "BLOB").replace("{FLOAT}", "DOUBLE PRECISION" if IS_PG else "REAL")
    for stmt in [p.strip() for p in s.split(";") if p.strip()]:
        _run(stmt, (), False)


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
