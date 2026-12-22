from evalkit.db.session import downgrade_migrations, run_migrations
from tests.db.test_migration_0016 import _exec, _rows

CHECK = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_agent_runs_status'"


def test_0032_allows_invalid_runs_and_downgrades_them_to_failed(fresh_db_url):
    run_migrations(fresh_db_url, "0032")
    [(definition,)] = _rows(fresh_db_url, CHECK)
    assert "'invalid'" in definition
    _exec(
        fresh_db_url,
        [
            "SET session_replication_role = replica",
            "INSERT INTO agent_runs (id, agent_id, kind, harness_run_id, status, started_at, "
            "metrics) VALUES (1, 1, 'eval', 'h1', 'invalid', now(), '{}'), "
            "(2, 1, 'eval', 'h2', 'completed', now(), '{}')",
        ],
    )
    downgrade_migrations(fresh_db_url, "0031")
    [(definition,)] = _rows(fresh_db_url, CHECK)
    assert "'invalid'" not in definition
    assert _rows(fresh_db_url, "SELECT id, status FROM agent_runs ORDER BY id") == [
        (1, "failed"),
        (2, "completed"),
    ]
