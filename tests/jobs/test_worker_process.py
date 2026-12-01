import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text

from evalkit.api.app import create_app
from evalkit.api.jobs import run_worker
from evalkit.config import DbConfig
from evalkit.contracts.enums import TrajectorySource
from evalkit.contracts.settings import AgentSettings
from evalkit.db.agents import AgentStore
from evalkit.db.session import make_session_factory
from evalkit.db.spans import SpanStore
from evalkit.jobs.app import EVALKIT_QUEUES
from tests.app_run_world import session_spans
from tests.fake_agents import reference_mapping
from tests.identity import seed_identity, workspace_ref
from tests.jobs.package_jobs import (
    LEDGER,
    PACKAGE_NAMESPACE,
    PACKAGE_QUEUE,
    build_package_blueprint,
    defer_package_job,
    read_package_jobs,
)
from tests.native import make_cfg

WAIT_SECONDS = 30


def write_config(tmp_path: Path, db_url: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        f"""server:
  base_url: http://evalkit.test
db:
  url: {db_url}
blob:
  url: file://{tmp_path}/blob
otel:
  settle_seconds: 0
worker:
  embedded: false
encryption_key: {Fernet.generate_key().decode()}
"""
    )
    return path


def start_worker(config: Path) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-m", "evalkit.cli.main", "worker", "--config", str(config)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PGTZ": "UTC"},
    )


def stored_app_runs(db_url: str) -> list[str]:
    engine = create_engine(db_url)
    with engine.connect() as conn:
        found = conn.execute(text("SELECT harness_run_id FROM agent_runs WHERE kind = 'app'"))
        runs = [row[0] for row in found.all()]
    engine.dispose()
    return runs


async def test_evalkit_worker_stores_app_runs_leaves_other_queues_alone_and_stops_on_sigterm(
    tmp_path, db_url
):
    factory = make_session_factory(db_url)
    await seed_identity(factory, {"admin": "password", "akshat": "password"}, shared=())
    agent = await AgentStore(factory, "default").create(
        await workspace_ref(factory, "akshat"),
        "support-bot",
        trajectory_source=TrajectorySource.OTEL,
        mapping=reference_mapping(),
        settings=AgentSettings(app_runs_cron="* * * * *"),
    )
    await SpanStore(factory, "default").upsert(agent.id, session_spans("chat-1", "a"))
    await factory.kw["bind"].dispose()
    await defer_package_job(db_url, 5)
    worker = start_worker(write_config(tmp_path, db_url))
    deadline = time.monotonic() + WAIT_SECONDS
    while not stored_app_runs(db_url) and time.monotonic() < deadline:
        assert worker.poll() is None, worker.stdout.read()
        time.sleep(0.2)
    worker.send_signal(signal.SIGTERM)
    output, _ = worker.communicate(timeout=WAIT_SECONDS)
    assert stored_app_runs(db_url) == ["chat-1"]
    assert worker.returncode == 0, output
    assert (
        "stored app runs of agent support-bot@akshat: 1 stored, 0 not finished yet, 0 failed"
        in output
    )
    assert read_package_jobs(db_url) == [(PACKAGE_QUEUE, "todo")]


async def test_run_worker_runs_a_package_task_on_the_queues_it_is_given(tmp_path, db_url):
    await defer_package_job(db_url, 5)
    cfg = make_cfg(tmp_path).model_copy(update={"db": DbConfig(url=db_url)})
    ledger: list[int] = []
    worker = asyncio.create_task(
        run_worker(
            create_app(cfg).state,
            queues=(*EVALKIT_QUEUES, PACKAGE_QUEUE),
            blueprints={PACKAGE_NAMESPACE: build_package_blueprint()},
            additional_context={LEDGER: ledger},
        )
    )
    async with asyncio.timeout(WAIT_SECONDS):
        while not ledger:
            assert not worker.done(), worker.exception()
            await asyncio.sleep(0.1)
    worker.cancel()
    await asyncio.wait([worker], timeout=WAIT_SECONDS)
    assert ledger == [5]
    assert read_package_jobs(db_url) == [(PACKAGE_QUEUE, "succeeded")]


def test_evalkit_worker_stops_when_the_schema_is_behind(tmp_path, fresh_db_url):
    worker = start_worker(write_config(tmp_path, fresh_db_url))
    output, _ = worker.communicate(timeout=WAIT_SECONDS)
    assert worker.returncode != 0
    assert "evalkit db upgrade" in output
