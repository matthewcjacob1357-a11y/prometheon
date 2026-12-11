"""One-off Postgres -> Postgres copy, run inside the Render service at startup.

The Render free Postgres only accepts connections from inside Render (its IP allowlist is empty), so the
copy runs from the web service, which can reach it over the internal network.

Enabled by setting NEON_MIGRATE_URL (target database). Reads the source from DATABASE_URL.
Copies schema (tables, defaults, constraints, indexes, sequences) and all rows inside one transaction on the
target, then prints per-table row counts for source and target. Never prints connection strings.
Remove NEON_MIGRATE_URL after the migration.
"""
import os, sys, threading


def _log(msg):
    print("[migrate_db] " + msg, file=sys.stderr, flush=True)


def _q(name):
    return '"' + name.replace('"', '""') + '"'


def migrate(src_url, dst_url):
    import psycopg
    src = psycopg.connect(src_url, autocommit=False, connect_timeout=20)
    dst = psycopg.connect(dst_url, autocommit=False, connect_timeout=20)
    try:
        s = src.cursor()
        # Freeze writes on the source for the duration of the copy so the snapshot is consistent.
        s.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        tables = [r[0] for r in s.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind='r' ORDER BY c.relname").fetchall()]
        if tables:
            s.execute("LOCK TABLE " + ", ".join("public." + _q(t) for t in tables) + " IN SHARE MODE")
        d = dst.cursor()
        existing = [r[0] for r in d.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind='r'").fetchall()]
        if existing:
            n_exist = sum(d.execute(f"SELECT COUNT(*) FROM public.{_q(t)}").fetchone()[0] for t in existing)
            if n_exist and os.environ.get("NEON_MIGRATE_OVERWRITE") != "1":
                _log(f"target already has {len(existing)} tables with {n_exist} rows; refusing to overwrite")
                dst.rollback(); src.rollback()
                return False
            for t in existing:
                d.execute(f"DROP TABLE IF EXISTS public.{_q(t)} CASCADE")
        seqs = s.execute(
            "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname='public' AND c.relkind='S' ORDER BY c.relname").fetchall()
        for (sq,) in seqs:
            d.execute(f"DROP SEQUENCE IF EXISTS public.{_q(sq)} CASCADE")
            d.execute(f"CREATE SEQUENCE public.{_q(sq)}")

        deferred_idx = []
        for t in tables:
            cols = s.execute(
                "SELECT a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull, "
                "pg_get_expr(ad.adbin, ad.adrelid) "
                "FROM pg_attribute a LEFT JOIN pg_attrdef ad ON ad.adrelid=a.attrelid AND ad.adnum=a.attnum "
                "WHERE a.attrelid=%s::regclass AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attnum",
                ("public." + _q(t),)).fetchall()
            defs = []
            for name, typ, notnull, default in cols:
                col = f"{_q(name)} {typ}"
                if default is not None:
                    col += f" DEFAULT {default}"
                if notnull:
                    col += " NOT NULL"
                defs.append(col)
            d.execute(f"CREATE TABLE public.{_q(t)} (" + ", ".join(defs) + ")")
            cons = s.execute(
                "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid=%s::regclass AND contype IN ('p','u','c','f') ORDER BY contype DESC, conname",
                ("public." + _q(t),)).fetchall()
            for cname, cdef in cons:
                d.execute(f"ALTER TABLE public.{_q(t)} ADD CONSTRAINT {_q(cname)} {cdef}")
            idx = s.execute(
                "SELECT i.indexname, i.indexdef FROM pg_indexes i WHERE i.schemaname='public' AND i.tablename=%s "
                "AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conname=i.indexname "
                "AND c.conrelid=%s::regclass)", (t, "public." + _q(t))).fetchall()
            deferred_idx += [idef for _, idef in idx]

        # sequence ownership
        owned = s.execute(
            "SELECT sq.relname, tb.relname, a.attname FROM pg_class sq "
            "JOIN pg_namespace n ON n.oid=sq.relnamespace "
            "JOIN pg_depend dep ON dep.objid=sq.oid AND dep.deptype IN ('a','i') "
            "JOIN pg_class tb ON tb.oid=dep.refobjid "
            "JOIN pg_attribute a ON a.attrelid=tb.oid AND a.attnum=dep.refobjsubid "
            "WHERE n.nspname='public' AND sq.relkind='S'").fetchall()
        for sq, tb, col in owned:
            d.execute(f"ALTER SEQUENCE public.{_q(sq)} OWNED BY public.{_q(tb)}.{_q(col)}")

        counts = {}
        for t in tables:
            n = 0
            with s.copy(f"COPY public.{_q(t)} TO STDOUT (FORMAT BINARY)") as out, \
                 d.copy(f"COPY public.{_q(t)} FROM STDIN (FORMAT BINARY)") as inp:
                for chunk in out:
                    inp.write(chunk)
            n = s.execute(f"SELECT COUNT(*) FROM public.{_q(t)}").fetchone()[0]
            counts[t] = n
        for idef in deferred_idx:
            d.execute(idef)
        for (sq,) in seqs:
            last, called = s.execute(f"SELECT last_value, is_called FROM public.{_q(sq)}").fetchone()
            d.execute("SELECT setval(%s::regclass, %s, %s)", ("public." + _q(sq), last, called))
        dst.commit()
        src.rollback()

        ok = True
        with psycopg.connect(dst_url, connect_timeout=20) as chk, psycopg.connect(src_url, connect_timeout=20) as s2:
            for t in tables:
                a = s2.execute(f"SELECT COUNT(*) FROM public.{_q(t)}").fetchone()[0]
                b = chk.execute(f"SELECT COUNT(*) FROM public.{_q(t)}").fetchone()[0]
                ok &= a == b
                _log(f"table {t}: source={a} target={b} {'OK' if a == b else 'MISMATCH'}")
            for (sq,) in seqs:
                a = s2.execute(f"SELECT last_value, is_called FROM public.{_q(sq)}").fetchone()
                b = chk.execute(f"SELECT last_value, is_called FROM public.{_q(sq)}").fetchone()
                _log(f"sequence {sq}: source={tuple(a)} target={tuple(b)}")
        _log("RESULT " + ("ALL COUNTS MATCH" if ok else "COUNT MISMATCH"))
        return ok
    except Exception:
        dst.rollback(); src.rollback()
        raise
    finally:
        src.close(); dst.close()


def maybe_run():
    dst = (os.environ.get("NEON_MIGRATE_URL") or "").strip()
    src = os.environ.get("DATABASE_URL", "").strip()
    if not dst or not src.startswith("postgres"):
        return
    def run():
        try:
            migrate(src, dst)
        except Exception as e:
            msg = str(e)
            for u in (src, dst):
                try:
                    from urllib.parse import urlparse
                    pw = urlparse(u).password
                    if pw:
                        msg = msg.replace(pw, "***")
                except Exception:
                    pass
            _log(f"FAILED {e.__class__.__name__}: {msg[:400]}")
    threading.Thread(target=run, daemon=True).start()
