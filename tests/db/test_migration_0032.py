from evalkit.db.session import downgrade_migrations, run_migrations
from tests.db.test_migration_0016 import _rows

COLUMNS = (
    "SELECT column_name, data_type, is_nullable FROM information_schema.columns "
    "WHERE table_name = 'experiment_runs' AND column_name IN ('invalid_reason', 'conversation') "
    "ORDER BY column_name"
)


def test_0032_adds_the_nullable_conversation_columns(fresh_db_url):
    run_migrations(fresh_db_url, "0032")
    assert _rows(fresh_db_url, COLUMNS) == [
        ("conversation", "jsonb", "YES"),
        ("invalid_reason", "text", "YES"),
    ]
    downgrade_migrations(fresh_db_url, "0031")
    assert _rows(fresh_db_url, COLUMNS) == []
