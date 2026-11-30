from sqlalchemy import create_engine, inspect

from evalkit.db.session import downgrade_migrations, run_migrations
from tests.db.test_migration_0016 import _exec, _rows

SEED = [
    "SET session_replication_role = replica",
    "INSERT INTO agent_runs (id, agent_id, harness_run_id, status, started_at, metrics) "
    "VALUES (10, 1, 'first-attempt', 'failed', now(), '{}'), "
    "(11, 1, 'second-attempt', 'completed', now(), '{}')",
    "INSERT INTO experiment_runs (id, experiment_id, case_ref, repetition, agent_run_id) "
    "VALUES (5, 1, 1, 1, 11)",
    "INSERT INTO evaluations (id, experiment_run_id, producer, name, kind, source, scored_on, "
    "value) VALUES (1, 5, 'answer_rubrics', 'answer_rubrics', 'score', 'builtin', 'server', "
    "0.5), (2, 5, 'gauge_turns', 'gauge_turns', 'gauge', 'builtin', 'server', 3)",
]


def test_0024_moves_evaluations_to_the_agent_run_of_their_experiment_run(fresh_db_url):
    run_migrations(fresh_db_url, "0023")
    _exec(fresh_db_url, SEED)
    run_migrations(fresh_db_url, "0024")
    assert _rows(fresh_db_url, "SELECT id, agent_run_id FROM evaluations ORDER BY id") == [
        (1, 11),
        (2, 11),
    ]
    assert _rows(fresh_db_url, "SELECT DISTINCT kind FROM agent_runs") == [("eval",)]


def test_0024_downgrade_restores_the_experiment_run_and_drops_app_run_evaluations(fresh_db_url):
    run_migrations(fresh_db_url, "0023")
    _exec(fresh_db_url, SEED)
    run_migrations(fresh_db_url, "0024")
    _exec(
        fresh_db_url,
        [
            "SET session_replication_role = replica",
            "INSERT INTO evaluations (id, agent_run_id, producer, name, kind, source, scored_on) "
            "VALUES (3, 10, 'gauge_turns', 'gauge_turns', 'gauge', 'builtin', 'server')",
        ],
    )
    downgrade_migrations(fresh_db_url, "0023")
    assert _rows(fresh_db_url, "SELECT id, experiment_run_id FROM evaluations ORDER BY id") == [
        (1, 5),
        (2, 5),
    ]


def test_upgrade_creates_the_job_queue_tables(fresh_db_url):
    run_migrations(fresh_db_url)
    engine = create_engine(fresh_db_url)
    tables = set(inspect(engine).get_table_names())
    engine.dispose()
    assert "procrastinate_jobs" in tables


INDEX = (
    "SELECT d.indexdef, i.indisvalid FROM pg_indexes d "
    "JOIN pg_class c ON c.relname = d.indexname JOIN pg_index i ON i.indexrelid = c.oid "
    "WHERE d.indexname = 'ix_spans_agent_received'"
)


def test_0024_runs_again_after_its_index_build_was_interrupted(fresh_db_url):
    run_migrations(fresh_db_url, "0023")
    _exec(
        fresh_db_url,
        [
            "CREATE INDEX ix_spans_agent_received ON spans (agent_id)",
            "UPDATE pg_index SET indisvalid = false "
            "WHERE indexrelid = 'ix_spans_agent_received'::regclass",
        ],
    )
    assert _rows(fresh_db_url, "SELECT version_num FROM alembic_version") == [("0023",)]
    assert [valid for _, valid in _rows(fresh_db_url, INDEX)] == [False]
    run_migrations(fresh_db_url, "0024")
    [(definition, valid)] = _rows(fresh_db_url, INDEX)
    assert valid and "(agent_id, received_at)" in definition
    downgrade_migrations(fresh_db_url, "0023")
    assert _rows(fresh_db_url, INDEX) == []
    _exec(fresh_db_url, ["CREATE INDEX ix_spans_agent_received ON spans (agent_id, received_at)"])
    run_migrations(fresh_db_url, "0024")
    assert [valid for _, valid in _rows(fresh_db_url, INDEX)] == [True]
    assert _rows(
        fresh_db_url,
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_name = 'agents' AND column_name = 'app_runs_stored_until'",
    ) == [(1,)]
