from procrastinate import App, Blueprint, JobContext, PsycopgConnector
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from evalkit.jobs.app import job_conninfo

PACKAGE_NAMESPACE = "billing"
PACKAGE_QUEUE = "billing"
PACKAGE_TASK = "billing:charge"
LEDGER = "ledger"


def build_package_blueprint() -> Blueprint:
    blueprint = Blueprint()

    @blueprint.task(name="charge", queue=PACKAGE_QUEUE, pass_context=True)
    async def charge(context: JobContext, amount: int) -> None:
        context.additional_context[LEDGER].append(amount)

    return blueprint


async def defer_package_job(db_url: str, amount: int) -> None:
    app = App(connector=PsycopgConnector(conninfo=job_conninfo(make_url(db_url))))
    app.add_tasks_from(build_package_blueprint(), namespace=PACKAGE_NAMESPACE)
    async with app.open_async():
        await app.configure_task(PACKAGE_TASK).defer_async(amount=amount)


def read_package_jobs(db_url: str) -> list[tuple[str, str]]:
    engine = create_engine(db_url)
    with engine.connect() as conn:
        found = conn.execute(
            text("SELECT queue_name, status::text FROM procrastinate_jobs WHERE task_name = :name"),
            {"name": PACKAGE_TASK},
        )
        jobs = [(row[0], row[1]) for row in found.all()]
    engine.dispose()
    return jobs
