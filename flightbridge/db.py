"""Thin psycopg helpers. Every unit of work is one transaction (commit on success, rollback on error)."""
from __future__ import annotations

import atexit
import json
import threading
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg_pool import ConnectionPool

MIGRATIONS = Path(__file__).resolve().parent / "migrations"   # shipped inside the package


# One small shared pool per database URL instead of a new connection per transaction (each new connection
# through the Supabase pooler costs a TLS handshake, an auth and a log line).
_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()


def _pool(database_url: str) -> ConnectionPool:
    pool = _pools.get(database_url)
    if pool is not None:
        return pool
    with _pools_lock:
        pool = _pools.get(database_url)
        if pool is None:
            pool = ConnectionPool(
                database_url, min_size=1, max_size=3, max_idle=300, max_lifetime=1800, timeout=10,
                check=ConnectionPool.check_connection, open=False,
                kwargs={"prepare_threshold": None,          # mandatory for the Supabase transaction pooler (6543)
                        "keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10,
                        "keepalives_count": 3, "connect_timeout": 10})
            pool.open(wait=False)
            _pools[database_url] = pool
        return pool


def _close_pools() -> None:
    with _pools_lock:
        for pool in _pools.values():
            try:
                pool.close()
            except Exception:
                pass
        _pools.clear()


atexit.register(_close_pools)


@contextmanager
def tx(database_url: str):
    with _pool(database_url).connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def audit(conn, action: str, entity: str, entity_id, payload: dict | None = None,
          actor_type: str = "system", actor_id=None) -> None:
    conn.execute(
        "INSERT INTO flightbridge.audit_log (actor_type, actor_id, action, entity, entity_id, payload) "
        "VALUES (%s, %s, %s, %s, %s, %s)",
        (actor_type, actor_id, action, entity, str(entity_id) if entity_id is not None else None,
         json.dumps(payload or {}, default=str)),
    )


def migrations_digest() -> str:
    import hashlib
    h = hashlib.sha256()
    for f in sorted(MIGRATIONS.glob("*.sql")):
        h.update(f.name.encode() + b"\0" + f.read_bytes())
    return h.hexdigest()


MIGRATE_RETRY_SECONDS = 600
_last_failure = {"at": 0.0}


def migrate(database_url: str) -> list[str]:
    """Apply every migration in one transaction. All files are idempotent and schema-qualified; a transaction-level
    advisory lock (safe through pgbouncer) stops two servers starting at once from racing. lock_timeout makes it give
    up quickly when the CRM or another runner is using a table, instead of queueing behind them and deadlocking with
    the people using the CRM (seen 2026-11-06); the caller tries again later."""
    applied = []
    with tx(database_url) as conn:
        conn.execute("SET LOCAL lock_timeout = '4s'")
        conn.execute("SET LOCAL statement_timeout = '120s'")
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('flightbridge_migrate'))")
        for f in sorted(MIGRATIONS.glob("*.sql")):
            conn.execute(f.read_text(encoding="utf-8"))
            applied.append(f.name)
        conn.execute("""INSERT INTO flightbridge.system_setting (key, value, updated_at) VALUES ('schema_files', %s, now())
                        ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()""",
                     (json.dumps({"digest": migrations_digest(), "files": applied}),))
    return applied


def ensure_schema(database_url: str) -> str:
    """Bring the FlightBridge schema up to date if this package version's migrations aren't installed yet.
    Cheap when up to date (one SELECT). Returns 'current', 'newer' (a newer engine already installed a superset of
    these migrations: never step back), 'migrated' or 'later' (a recent attempt failed; try again in 10 minutes)."""
    import time
    want = migrations_digest()
    mine = {f.name for f in MIGRATIONS.glob("*.sql")}
    try:
        with tx(database_url) as conn:
            row = conn.execute("SELECT value FROM flightbridge.system_setting WHERE key='schema_files'").fetchone()
        if row and isinstance(row[0], dict):
            if row[0].get("digest") == want:
                return "current"
            stored = set(row[0].get("files") or [])
            if mine < stored:
                return "newer"
    except psycopg.errors.UndefinedTable:
        pass
    except psycopg.errors.InvalidSchemaName:
        pass
    if time.time() - _last_failure["at"] < MIGRATE_RETRY_SECONDS:
        return "later"
    try:
        migrate(database_url)
    except (psycopg.errors.LockNotAvailable, psycopg.errors.DeadlockDetected, psycopg.errors.QueryCanceled):
        _last_failure["at"] = time.time()          # tables busy: leave them alone for a while
        return "later"
    return "migrated"
