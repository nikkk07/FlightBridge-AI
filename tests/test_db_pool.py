"""tx() reuses one shared connection pool per database URL instead of opening a connection per call."""
from flightbridge import db


def test_consecutive_transactions_reuse_one_pool(clean_db):
    with db.tx(clean_db) as conn:
        conn.execute("SELECT 1")
    pool = db._pools[clean_db]
    pool.wait(timeout=10)
    before = pool.get_stats().get("connections_num", 0)
    with db.tx(clean_db) as conn:
        assert conn.execute("SELECT 1").fetchone()[0] == 1
    with db.tx(clean_db) as conn:
        conn.execute("SELECT 1")
    assert db._pools[clean_db] is pool
    assert pool.get_stats().get("connections_num", 0) - before <= 1


def test_contract_commit_and_rollback(clean_db):
    with db.tx(clean_db) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS public._pool_probe (x int)")
        conn.execute("DELETE FROM public._pool_probe")
    try:
        with db.tx(clean_db) as conn:
            conn.execute("INSERT INTO public._pool_probe VALUES (1)")
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    with db.tx(clean_db) as conn:
        assert conn.execute("SELECT count(*) FROM public._pool_probe").fetchone()[0] == 0
        conn.execute("INSERT INTO public._pool_probe VALUES (2)")
    with db.tx(clean_db) as conn:
        assert conn.execute("SELECT count(*) FROM public._pool_probe").fetchone()[0] == 1
        conn.execute("DROP TABLE public._pool_probe")
