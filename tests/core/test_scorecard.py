from datetime import UTC, datetime

import pytest

from evalkit.contracts.enums import ExperimentStatus, TrajectorySource
from evalkit.contracts.settings import JudgeSettings
from evalkit.core.scorecard import (
    EXCLUDED_FROM_BUCKETS,
    assemble_report,
    bucket_for,
    gauge_places,
    run_reliability,
)
from evalkit.store.base import (
    AggregateRows,
    Experiment,
    ExperimentConfig,
    ExperimentSnapshot,
    RunOutcome,
    ScoreRow,
    Selection,
)

Run = tuple[str, int, list[ScoreRow], str | None]


def experiment(exp_id: int) -> Experiment:
    return Experiment(
        id=exp_id,
        number=exp_id,
        workspace="canonical",
        dataset="finance@canonical",
        agent="fake@canonical",
        agent_id=1,
        created_by="admin",
        status=ExperimentStatus.COMPLETED,
        status_error=None,
        lease_holder=None,
        lease_expires_at=None,
        repetitions=1,
        config=ExperimentConfig(
            judge=JudgeSettings(base_url="http://j", model="m"),
            selection=Selection(all=True),
            snapshot=ExperimentSnapshot(
                capabilities={}, trajectory_source=TrajectorySource.ATIF, trajectory_wait_seconds=0
            ),
        ),
        started_at=datetime(2026, 10, 13, tzinfo=UTC),
        ended_at=None,
    )


def _bucket(row: ScoreRow) -> str | None:
    if row.error is not None or row.kind == "gauge" or row.name in EXCLUDED_FROM_BUCKETS:
        return None
    return bucket_for(row.name, row.source)


def detail(runs: list[Run], exp_id: int = 1) -> AggregateRows:
    scores: dict[tuple[str, str], list[float]] = {}
    buckets: dict[tuple[str, str], str | None] = {}
    gauges: dict[tuple[str, str], list[float]] = {}
    errors: dict[tuple[str, str], str] = {}
    reps: dict[str, int] = {}
    sources: dict[str, str] = {}
    run_errors: list[tuple[str, str]] = []
    for case_id, _, rows, error in runs:
        reps[case_id] = reps.get(case_id, 0) + 1
        if error:
            run_errors.append((case_id, error))
        for row in rows:
            sources[row.name] = row.source
            if row.error is not None:
                errors[(case_id, row.name)] = row.error
            elif row.score is not None and row.kind == "gauge":
                gauges.setdefault((case_id, row.name), []).append(row.score)
            elif row.score is not None:
                scores.setdefault((case_id, row.name), []).append(row.score)
                buckets[(case_id, row.name)] = _bucket(row)
    return AggregateRows(
        experiment=experiment(exp_id),
        case_scores=[
            (c, n, sum(v) / len(v), None, buckets[(c, n)]) for (c, n), v in scores.items()
        ],
        case_gauges=[(c, n, sum(v) / len(v)) for (c, n), v in gauges.items()],
        case_errors=[(c, n, e) for (c, n), e in errors.items()],
        run_errors=run_errors,
        repetitions_seen=reps,
        sources=sources,
    )


def run(case: str, rep: int, scores: list[ScoreRow], error: str | None = None) -> Run:
    return (case, rep, scores, error)


def s(name: str, score: float | None, **kw) -> ScoreRow:
    return ScoreRow(name=name, score=score, **kw)


def test_repetition_mean_and_none_exclusion():
    report = assemble_report(
        detail(
            [
                run("case-1", 1, [s("answer_rubric_score", 0.8)]),
                run("case-1", 2, [s("answer_rubric_score", 0.4)]),
                run("case-1", 3, [s("answer_rubric_score", None, label="skip")]),
            ]
        )
    )
    row = report.cases[0]
    assert abs(row.scores["answer_rubric_score"] - 0.6) < 1e-9
    assert row.repetitions == 3


def test_bucket_math_and_diagnostics_excluded():
    report = assemble_report(
        detail(
            [
                run(
                    "case-1",
                    1,
                    [
                        s("answer_rubric_score", 0.5),
                        s("answer_rubric_coverage", 1.0),
                        s("trajectory_rubric_score", 1.0),
                        s("presentation_judge", 0.75),
                        s("max_response_time", 1.0),
                        s("required_tool_calls", 0.0, source="custom:required_tool_calls"),
                        s("gauge_duration_seconds", 12.0, kind="gauge", label="info"),
                    ],
                )
            ]
        )
    )
    assert report.buckets["content"] == 0.5
    assert report.buckets["trajectory"] == 1.0
    assert report.buckets["presentation"] == 0.75
    assert report.buckets["efficiency"] == 1.0
    assert report.buckets["custom"] == 0.0
    stats = {e.name: e for e in report.evaluators}
    assert stats["answer_rubric_coverage"].bucket is None
    assert stats["required_tool_calls"].bucket == "custom"
    gauges = {g.name: g for g in report.gauges}
    assert gauges["gauge_duration_seconds"].mean == 12.0
    assert report.evaluator_columns[0] == "answer_rubric_score"


def test_baseline_delta_by_case():
    current = detail(
        [
            run("case-1", 1, [s("answer_rubric_score", 0.9)]),
            run("case-2", 1, [s("answer_rubric_score", 0.4)]),
        ]
    )
    baseline = detail(
        [
            run("case-1", 1, [s("answer_rubric_score", 0.5)]),
            run("case-2", 1, [s("answer_rubric_score", 0.8)]),
        ],
        exp_id=7,
    )
    report = assemble_report(current, baseline)
    by_case = {row.case_id: row for row in report.cases}
    assert by_case["case-1"].delta == 0.4
    assert by_case["case-2"].delta == -0.4
    assert report.baseline_id == "7"


def test_errored_scores_surface():
    report = assemble_report(
        detail([run("case-1", 1, [s("broken_eval", None, label="error", error="timeout")])])
    )
    assert report.cases[0].errors == {"broken_eval": "timeout"}
    stat = next(stat for stat in report.evaluators if stat.name == "broken_eval")
    assert (stat.cases, stat.errors) == (0, 1)


def test_gauge_places():
    assert gauge_places("gauge_agent_cost_usd") == 4
    assert gauge_places("gauge_input_tokens") == 0


def test_tool_trajectory_evaluators_join_trajectory_bucket():
    report = assemble_report(
        detail(
            [
                run(
                    "case-1",
                    1,
                    [
                        s("trajectory_rubric_score", 1.0),
                        s("tool_trajectory_match", 0.5),
                        s("required_tools_called", 0.0),
                    ],
                )
            ]
        )
    )
    assert report.buckets["trajectory"] == 0.5
    stats = {e.name: e for e in report.evaluators}
    assert stats["tool_trajectory_match"].bucket == "trajectory"
    assert stats["required_tools_called"].bucket == "trajectory"


def outcome(
    case_id: str,
    rep: int,
    scores: list[float],
    *,
    finished: bool = True,
    errored: bool = False,
    invalid: bool = False,
    flagged: bool = False,
    not_tested: bool = False,
    evaluator_errors: int = 0,
) -> RunOutcome:
    return RunOutcome(
        case_id=case_id,
        repetition=rep,
        finished=finished,
        errored=errored,
        invalid=invalid,
        flagged=flagged,
        not_tested=not_tested,
        evaluator_errors=evaluator_errors,
        bucketed_scores=scores,
    )


def repeated(outcomes: list[RunOutcome], repetitions: int = 2) -> AggregateRows:
    agg = detail([])
    exp = agg.experiment.model_copy(update={"repetitions": repetitions})
    return agg.model_copy(update={"experiment": exp, "run_outcomes": outcomes})


def test_reliability_excludes_invalid_counts_errored():
    rel = run_reliability(
        repeated(
            [
                outcome("q-1", 1, [0.9]),
                outcome("q-1", 2, [], invalid=True),
                outcome("q-2", 1, [1.0]),
                outcome("q-2", 2, [], errored=True),
                outcome("q-3", 1, [], invalid=True),
                outcome("q-3", 2, [], invalid=True),
            ]
        )
    )
    assert rel is not None
    assert (rel.runs, rel.cases, rel.skipped_cases) == (3, 2, 1)
    assert rel.pass_1 == 2 / 3
    assert rel.pass_all == 0.5
    assert [(p.k, p.value, p.cases) for p in rel.pass_k] == [(1, 0.75, 2), (2, 0.0, 1)]
    assert rel.mean_spread is None


def test_reliability_drops_unfinished_unscored_and_judge_failures():
    rel = run_reliability(
        repeated(
            [
                outcome("q-1", 1, [1.0]),
                outcome("q-1", 2, [0.2]),
                outcome("q-1", 3, [], finished=False),
                outcome("q-1", 4, []),
                outcome("q-1", 5, [0.1], evaluator_errors=1),
            ],
            repetitions=5,
        )
    )
    assert rel is not None
    assert (rel.runs, rel.cases, rel.pass_1) == (2, 1, 0.5)
    assert rel.mean_spread == pytest.approx(0.64)


def test_errored_run_counts_as_failure_even_with_evaluator_errors():
    rel = run_reliability(
        repeated(
            [
                outcome("q-1", 1, [1.0]),
                outcome("q-1", 2, [0.9], errored=True, evaluator_errors=2),
            ]
        )
    )
    assert rel is not None
    assert (rel.runs, rel.pass_1, rel.mean_spread) == (2, 0.5, None)


def test_flagged_and_untested_runs_are_left_out_of_reliability():
    outcomes = repeated(
        [
            outcome("q-1", 1, [1.0]),
            outcome("q-1", 2, [0.2]),
            outcome("q-1", 3, [1.0], not_tested=True),
            outcome("q-1", 4, [0.0], flagged=True),
            outcome("q-1", 5, [0.1], not_tested=True),
        ],
        repetitions=5,
    )
    agg = outcomes.model_copy(update={"repetitions_seen": {"q-1": 5}})
    rel = run_reliability(agg)
    assert rel is not None
    assert (rel.runs, rel.pass_1) == (3, pytest.approx(1 / 3))
    assert assemble_report(agg).not_tested_runs == 1


def test_no_reliability_when_every_run_drops_out():
    outcomes = [outcome("q-1", 1, [], invalid=True), outcome("q-1", 2, [], finished=False)]
    assert run_reliability(repeated(outcomes)) is None


def test_no_reliability_for_one_repetition():
    assert run_reliability(repeated([outcome("q-1", 1, [1.0])], repetitions=1)) is None
    assert assemble_report(repeated([outcome("q-1", 1, [1.0])], repetitions=1)).reliability is None


def test_success_needs_every_bucketed_score_to_pass():
    report = assemble_report(
        repeated(
            [
                outcome("q-1", 1, [1.0, 0.8]),
                outcome("q-1", 2, [1.0, 0.79]),
                outcome("q-2", 1, [0.9]),
                outcome("q-2", 2, [0.8, 0.8, 0.8]),
            ]
        )
    )
    assert report.reliability is not None
    assert report.reliability.pass_1 == 0.75
    assert report.reliability.pass_all == 0.5
    assert report.model_dump(mode="json")["reliability"]["pass_k"][1] == {
        "k": 2,
        "value": 0.5,
        "cases": 2,
    }
