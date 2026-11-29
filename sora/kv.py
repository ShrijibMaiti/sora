"""Small state that must outlive a restart: the live-check verdict, the stations' recent errors, the push key.

On a host whose disk is wiped on every deploy (Render's free plan) these go to Postgres (Supabase) when
SORA_DATABASE_URL is set; otherwise they stay files in config.CACHE, as in development and the tests. With a
database, values are kept in memory after the first read (one server process owns them; every write goes to both),
so the planner never waits on the network. Tables live in a private `sora` schema, which Supabase's public REST API
doesn't serve.
"""
import logging
import os
import threading
import time

from . import config

log = logging.getLogger("sora.kv")
MISSING_TTL_S = 60          # a name not in the database is asked for again after this long
_mem: dict[str, tuple[str | None, float]] = {}
_lock = threading.Lock()
_ready = False


def url() -> str | None:
    return os.environ.get("SORA_DATABASE_URL") or None


def connect():
    """A Postgres connection for the transaction pooler: no prepared statements (they don't survive a pooled
    connection), short connect timeout."""
    import psycopg
    return psycopg.connect(url(), prepare_threshold=None, autocommit=True, connect_timeout=10)


def _ensure(c):
    global _ready
    if not _ready:
        c.execute("CREATE SCHEMA IF NOT EXISTS sora")
        c.execute("CREATE TABLE IF NOT EXISTS sora.kv (name text PRIMARY KEY, body text NOT NULL, "
                  "updated_at timestamptz NOT NULL DEFAULT now())")
        _ready = True


def read(name: str) -> str | None:
    if not url():
        try:
            return (config.CACHE / name).read_text(encoding="utf-8")
        except OSError:
            return None
    with _lock:
        hit = _mem.get(name)
        if hit and (hit[0] is not None or time.time() - hit[1] < MISSING_TTL_S):
            return hit[0]
    try:
        with connect() as c:
            _ensure(c)
            row = c.execute("SELECT body FROM sora.kv WHERE name = %s", (name,)).fetchone()
        val = row[0] if row else None
    except Exception:
        log.exception("state %s unreadable from the database", name)
        val = hit[0] if hit else None
    with _lock:
        _mem[name] = (val, time.time())
    return val


def write(name: str, body: str):
    if not url():
        path = config.CACHE / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
        return
    with _lock:
        _mem[name] = (body, time.time())
    try:
        with connect() as c:
            _ensure(c)
            c.execute("INSERT INTO sora.kv (name, body) VALUES (%s, %s) ON CONFLICT (name) DO UPDATE "
                      "SET body = excluded.body, updated_at = now()", (name, body))
    except Exception:  # kept in memory; the next write tries again
        log.exception("state %s not saved to the database", name)


def forget():
    """Drop the in-memory copies (tests)."""
    with _lock:
        _mem.clear()
