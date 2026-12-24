import json
from datetime import UTC, datetime, timedelta

from evalkit.contracts.enums import EvaluationSource, EvaluatorKind, RunStatus
from evalkit.contracts.harness import RunList, RunListItem, RunListParams
from evalkit.core.pull import (
    RunBundle,
    bundle_files,
    index_row,
    list_harness_runs,
    merge_index,
    run_body,
    safe_dir,
)
from evalkit.store.base import AgentRunRecord, CaseView, EvaluationRow, RunEvalContext

STARTED = datetime(2026, 10, 5, tzinfo=UTC)


def evaluation(name: str, value: float | None, **extra) -> EvaluationRow:
    return EvaluationRow(
        producer=name,
        name=name,
        kind=extra.pop("kind", EvaluatorKind.SCORE),
        source=EvaluationSource.BUILTIN,
        value=value,
        **extra,
    )


def eval_bundle() -> RunBundle:
    context = RunEvalContext(
        experiment_id=7,
        repetition=1,
        case=CaseView(case_ref=1, case_id="case-1", content_hash="abc", input={"question": "q"}),
        evaluations=[
            evaluation("answer_rubrics", 0.5),
            evaluation("tokens", 120.0, kind=EvaluatorKind.GAUGE),
            evaluation("presentation_judge", None, error="judge down"),
        ],
    )
    record = AgentRunRecord(harness_run_id="r/1", status=RunStatus.COMPLETED, started_at=STARTED)
    return RunBundle(
        run_id="r/1",
        source="eval",
        status="completed",
        created_at=STARTED,
        run=run_body("r/1", "eval", record, context, created_at=STARTED - timedelta(minutes=1)),
        trajectory={"steps": []},
        eval=context,
    )


def test_safe_dir_replaces_unsafe_characters():
    assert safe_dir("a/b:c d") == "a_b_c_d"
    assert safe_dir("sess-1.2_x") == "sess-1.2_x"


def test_eval_bundle_files_and_index_row():
    bundle = eval_bundle()
    files = bundle_files(bundle)
    assert sorted(files) == [
        "runs/r_1/case.json",
        "runs/r_1/evaluations.json",
        "runs/r_1/run.json",
        "runs/r_1/trajectory.json",
    ]
    assert json.loads(files["runs/r_1/case.json"])["content_hash"] == "abc"
    assert len(json.loads(files["runs/r_1/evaluations.json"])) == 3
    run = json.loads(files["runs/r_1/run.json"])
    assert run["input"] == {"question": "q"} and run["status"] == "completed"
    row = index_row(bundle)
    assert row["run_id"] == "r/1" and row["dir"] == "runs/r_1"
    assert row["scores"] == {"answer_rubrics": 0.5}
    assert row["case_id"] == "case-1" and row["experiment_id"] == 7


def test_app_bundle_with_error_has_no_trajectory_or_case():
    bundle = RunBundle(
        run_id="s-1",
        source="app",
        run={"run_id": "s-1", "source": "app"},
        pull_error="harness unreachable",
    )
    files = bundle_files(bundle)
    assert sorted(files) == ["runs/s-1/run.json"]
    assert json.loads(files["runs/s-1/run.json"])["pull_error"] == "harness unreachable"
    row = index_row(bundle)
    assert row["scores"] is None and row["error"] is None
    assert row["pull_error"] == "harness unreachable"


def test_merge_index_keeps_old_runs_and_takes_new_filters():
    old = {
        "filters": {"offset": 0},
        "total_matching": 3,
        "runs": [{"run_id": "a"}, {"run_id": "b"}],
    }
    new = {
        "filters": {"offset": 2},
        "total_matching": 4,
        "runs": [{"run_id": "b", "status": "x"}, {"run_id": "c"}],
    }
    merged = merge_index(old, new)
    assert merged["filters"] == {"offset": 2} and merged["total_matching"] == 4
    assert merged["runs"] == [{"run_id": "a"}, {"run_id": "b", "status": "x"}, {"run_id": "c"}]
    assert merge_index(None, new) == new


def test_run_body_without_record_takes_started_at_from_listing():
    body = run_body("app-1", "app", None, None, created_at=STARTED)
    assert body["started_at"] == STARTED.isoformat()


def test_run_body_prefers_the_record_start_time():
    run = json.loads(bundle_files(eval_bundle())["runs/r_1/run.json"])
    assert run["started_at"] == STARTED.isoformat()


def test_run_body_without_record_or_listing_time_has_null_started_at():
    assert run_body("app-1", "app", None, None, created_at=None)["started_at"] is None


class ListingHarness:
    def __init__(self, runs: list[RunListItem]) -> None:
        self.runs = runs

    async def list_runs(self, params: RunListParams) -> RunList:
        return RunList(runs=self.runs, total=len(self.runs))


async def test_an_excluded_run_hides_the_older_runs_of_its_session():
    harness = ListingHarness(
        [
            RunListItem(run_id="t2", session_id="conv-1"),
            RunListItem(run_id="a1", session_id="chat-2"),
            RunListItem(run_id="t1", session_id="conv-1"),
        ]
    )

    async def exclude(items: list[RunListItem]) -> set[str]:
        return {"t2"}

    listed = await list_harness_runs(harness, wanted=10, exclude=exclude)
    assert [run.run_id for run in listed.runs] == ["a1"]


async def test_exclude_is_given_the_listed_runs():
    harness = ListingHarness(
        [RunListItem(run_id="t1", session_id="conv-1"), RunListItem(run_id="b1")]
    )
    seen: list[RunListItem] = []

    async def exclude(items: list[RunListItem]) -> set[str]:
        seen.extend(items)
        return set()

    listed = await list_harness_runs(harness, wanted=10, exclude=exclude)
    assert [(item.run_id, item.session_id) for item in seen] == [("t1", "conv-1"), ("b1", None)]
    assert [run.run_id for run in listed.runs] == ["t1", "b1"]


def test_a_conversation_run_pulls_its_record_and_invalid_reason():
    bundle = eval_bundle()
    assert "runs/r_1/conversation.json" not in bundle_files(bundle)
    assert index_row(bundle)["invalid_reason"] is None
    assert bundle.eval is not None
    context = bundle.eval.model_copy(
        update={"conversation": {"turns": 2}, "invalid_reason": "simulated user failed: down"}
    )
    chat = bundle.model_copy(update={"eval": context})
    assert json.loads(bundle_files(chat)["runs/r_1/conversation.json"]) == {"turns": 2}
    assert index_row(chat)["invalid_reason"] == "simulated user failed: down"


def test_case_json_carries_the_conversation():
    bundle = eval_bundle()
    assert json.loads(bundle_files(bundle)["runs/r_1/case.json"])["conversation"] is None
    assert bundle.eval is not None
    spec = {"user": {"mode": "scripted", "turns": ["x"]}}
    case = bundle.eval.case.model_copy(update={"conversation": spec})
    chat = bundle.model_copy(update={"eval": bundle.eval.model_copy(update={"case": case})})
    assert json.loads(bundle_files(chat)["runs/r_1/case.json"])["conversation"] == spec
