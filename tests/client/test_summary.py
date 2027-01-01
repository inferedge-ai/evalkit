from evalkit.client.summary import summary_lines

REPORT = {
    "name": "#1",
    "experiment_id": 1,
    "dataset": "acme@admin",
    "buckets": {"content": 1.0, "trajectory": 0.5, "custom": None},
    "evaluators": [{"name": "answer_rubric_score", "score": 1.0, "cases": 5, "errors": 0}],
    "cases": [],
    "gauges": [
        {"name": "wall_time_s", "mean": 8.440000000000001, "median": 7.0},
        {"name": "gauge_agent_cost_usd", "mean": 0.00175425, "median": 0.0},
    ],
}


def test_summary_hides_buckets_without_scores_and_rounds_gauges():
    lines = summary_lines(REPORT)
    assert "  content        1.00" in lines and "  trajectory     0.50" in lines
    assert not any("custom" in line for line in lines)
    assert any(line.endswith("mean=8.44 median=7") for line in lines)
    assert any(line.endswith("mean=0.00175 median=0") for line in lines)


def test_summary_counts_one_case_in_the_singular():
    stats = [
        {"name": "one", "score": 1.0, "cases": 1, "errors": 0},
        {"name": "two", "score": 1.0, "cases": 2, "errors": 0},
    ]
    lines = summary_lines({**REPORT, "evaluators": stats})
    assert any(line.endswith("(1 case)") for line in lines)
    assert any(line.endswith("(2 cases)") for line in lines)


def test_summary_without_any_scored_bucket_has_no_buckets_heading():
    lines = summary_lines({**REPORT, "buckets": {"presentation": None}})
    assert "buckets:" not in lines


def _reliability(**kw):
    return {
        "runs": 18,
        "cases": 5,
        "skipped_cases": 0,
        "pass_1": 0.72,
        "pass_1_ci": {"low": 0.61, "high": 0.81},
        "pass_k": [
            {"k": 1, "value": 0.72, "cases": 5},
            {"k": 4, "value": 0.4, "cases": 5},
        ],
        "mean_spread": 0.35,
        **kw,
    }


def test_summary_shows_reliability_line_after_buckets():
    lines = summary_lines({**REPORT, "reliability": _reliability()})
    at = lines.index("reliability: pass^1 0.72 (0.61–0.81) · pass^4 0.40 · P90–P10 0.35")
    assert lines[at + 1] == "  (18 runs over 5 cases)"
    assert lines[at - 1].startswith("  trajectory")


def test_summary_reliability_names_partial_coverage_and_skipped_cases():
    rel = _reliability(
        skipped_cases=1,
        pass_k=[{"k": 1, "value": 0.72, "cases": 5}, {"k": 3, "value": 0.5, "cases": 2}],
        mean_spread=None,
    )
    lines = summary_lines({**REPORT, "reliability": rel})
    assert "reliability: pass^1 0.72 (0.61–0.81) · pass^3 0.50 (2 of 5 cases)" in lines
    assert "  (18 runs over 5 cases, 1 without a counted run)" in lines


def test_summary_without_reliability_has_no_line():
    assert not any(line.startswith("reliability") for line in summary_lines(REPORT))
    lines = summary_lines({**REPORT, "reliability": None})
    assert not any(line.startswith("reliability") for line in lines)


def _case(case_id, overall, **scores):
    return {
        "case_id": case_id,
        "overall": overall,
        "scores": scores,
        "errors": {},
        "run_errors": [],
    }


def test_summary_with_baseline_shows_fixed_new_and_not_run_cases_and_deltas():
    base = {
        **REPORT,
        "experiment_id": "1",
        "name": "#1",
        "buckets": {"content": 0.5},
        "evaluators": [{"name": "answer_rubric_score", "score": 0.5, "cases": 2, "errors": 0}],
        "cases": [_case("fixed", 0.0), _case("same", 1.0), _case("gone", 1.0)],
    }
    compare = {
        **REPORT,
        "experiment_id": "2",
        "name": "#2",
        "buckets": {"content": 1.0},
        "evaluators": [{"name": "answer_rubric_score", "score": 1.0, "cases": 2, "errors": 0}],
        "cases": [_case("fixed", 1.0), _case("same", 1.0), _case("added", 1.0)],
    }
    lines = summary_lines(compare, base)
    text = "\n".join(lines)
    assert "vs experiment 1  #1 of acme@admin" in lines
    assert "  content        1.00  Δ+0.50" in lines
    assert "(2 cases)  Δ+0.50" in text
    assert "  improved (1):" in lines
    assert any("fixed" in line and "0.00 → 1.00  Δ+1.00" in line for line in lines)
    assert any("added" in line and "  -  → 1.00" in line for line in lines)
    assert not any("gone" in line for line in lines)
    assert "  unchanged: 1" in lines
    assert "  not run here (in the baseline only): 1" in lines
    assert "failing cases" not in text


def test_summary_lists_a_case_with_one_failing_evaluator_above_the_overall_bar():
    report = {**REPORT, "cases": [_case("c1", 0.9, answer_rubric_score=0.67, other=1.0)]}
    lines = summary_lines(report)
    assert any(line.endswith("0.90  (answer_rubric_score 0.67)") for line in lines)


def test_summary_with_baseline_lists_unscored_cases_and_hides_tiny_deltas():
    base = {
        **REPORT,
        "buckets": {"content": 0.8333},
        "cases": [_case("fixed", None), _case("broken", None)],
    }
    compare = {
        **REPORT,
        "buckets": {"content": 0.8341},
        "cases": [_case("fixed", 1.0), _case("broken", None)],
    }
    lines = summary_lines(compare, base)
    assert "  content        0.83" in lines
    assert "  unscored (2):" in lines
    assert any("fixed" in line and "  -  → 1.00" in line for line in lines)
    assert any("broken" in line for line in lines)
    assert "  unchanged: 0" in lines


def test_summary_with_baseline_shows_the_base_case_count_when_it_differs():
    stat = {"name": "answer_rubric_score", "score": 1.0, "errors": 0}
    base = {**REPORT, "evaluators": [{**stat, "cases": 2}]}
    compare = {**REPORT, "evaluators": [{**stat, "cases": 3}]}
    lines = summary_lines(compare, base)
    assert any(line.endswith("(3 cases, base 2)") for line in lines)


def test_summary_failing_list_ignores_rubric_diagnostics():
    report = {**REPORT, "cases": [_case("c1", 0.9, answer_rubric_citation=0.0)]}
    assert not any(line.startswith("failing cases") for line in summary_lines(report))


def test_summary_with_baseline_shows_gauge_deltas():
    base = {
        **REPORT,
        "gauges": [
            {"name": "tool_calls", "mean": 10.0, "median": 10.0},
            {"name": "wall_time_s", "mean": 8.44, "median": 7.0},
            {"name": "gauge_agent_cost_usd", "mean": 0.003, "median": 0.003},
        ],
    }
    compare = {
        **REPORT,
        "gauges": [
            {"name": "tool_calls", "mean": 1.4, "median": 1.0},
            {"name": "wall_time_s", "mean": 8.44, "median": 7.0},
            {"name": "gauge_agent_cost_usd", "mean": 0.001, "median": 0.001},
            {"name": "tokens", "mean": 500.0, "median": 500.0},
            {"name": "input_tokens", "mean": 1000.004, "median": 1000.0},
        ],
    }
    base["gauges"].append({"name": "input_tokens", "mean": 1000.0, "median": 1000.0})
    base["gauges"].append({"name": "free_cost_usd", "mean": 0.0, "median": 0.0})
    compare["gauges"].append({"name": "free_cost_usd", "mean": 0.0, "median": 0.0})
    lines = summary_lines(compare, base)
    assert any(line.endswith("mean=1000 median=1000") for line in lines)
    assert any(line.endswith("mean=0 median=0") for line in lines)
    assert any(line.endswith("mean=1.4 median=1  Δmean -8.6") for line in lines)
    assert any(line.endswith("mean=8.44 median=7") for line in lines)
    assert any(line.endswith("mean=0.001 median=0.001  Δmean -0.002") for line in lines)
    assert any(line.endswith("mean=500 median=500") for line in lines)


ERRORED = "errored (no run completed with an answer; left out of every score)"


def test_summary_counts_errored_cases_and_bucket_coverage():
    errored = {**_case("broke", None), "run_errors": ["harness crashed"]}
    report = {
        **REPORT,
        "buckets": {"content": 1.0},
        "bucket_cases": {"content": 1},
        "selected_cases": 2,
        "errored_cases": 1,
        "cases": [_case("ok", 1.0, answer_rubric_score=1.0), errored],
    }
    lines = summary_lines(report)
    assert f"cases: 2, 1 {ERRORED}" in lines
    assert "  content        1.00  (1 of 2 cases)" in lines
    assert any(line.startswith("  broke") and "run: harness crashed" in line for line in lines)


def test_summary_reports_a_case_with_one_errored_repetition_as_partly_errored():
    flaky = {**_case("flaky", 1.0, answer_rubric_score=1.0), "run_errors": ["harness crashed"]}
    report = {
        **REPORT,
        "buckets": {"content": 1.0},
        "bucket_cases": {"content": 2},
        "selected_cases": 2,
        "errored_cases": 0,
        "partly_errored_cases": 1,
        "cases": [_case("ok", 1.0, answer_rubric_score=1.0), flaky],
    }
    lines = summary_lines(report)
    assert "cases: 2, 1 partly errored (scored only on the runs that completed)" in lines
    assert "  content        1.00" in lines


def test_summary_counts_invalid_runs():
    report = {
        **REPORT,
        "buckets": {"content": 1.0},
        "selected_cases": 2,
        "invalid_runs": 1,
        "total_runs": 4,
        "cases": [_case("a", 1.0), _case("b", 1.0)],
    }
    lines = summary_lines(report)
    assert (
        "cases: 2, 1 of 4 runs invalid (evalkit's judge failed playing the user or checking"
        " a turn; not scored, resume the experiment to run them again)"
    ) in lines


def test_summary_counts_invalid_runs_without_a_total():
    report = {**REPORT, "invalid_runs": 1, "cases": [_case("a", 1.0)]}
    assert any(line.startswith("cases: 1, 1 run invalid (") for line in summary_lines(report))


def test_summary_counts_flagged_conversations():
    report = {**REPORT, "flagged_runs": 2, "cases": [_case("a", 1.0)]}
    assert (
        "cases: 1, 2 conversations flagged (the simulated user broke its scenario; scores kept,"
        " left out of pass^k, read them before trusting them)"
    ) in summary_lines(report)


def test_summary_counts_conversations_with_an_ungrounded_claim():
    report = {**REPORT, "ungrounded_runs": 1, "cases": [_case("a", 1.0)]}
    assert (
        "cases: 1, 1 conversation gave a figure or link that what the agent was given contradicts"
        " or never mentions (scores kept; see claim_grounding)"
    ) in summary_lines(report)


def test_summary_counts_conversations_whose_claims_were_not_all_checked():
    report = {**REPORT, "partly_checked_runs": 2, "cases": [_case("a", 1.0)]}
    assert (
        "cases: 1, 2 conversations had figures or links that were not all checked"
        " (claim_grounding covers the checked part only; its explanation lists the rest)"
    ) in summary_lines(report)


def test_a_low_claim_grounding_does_not_make_a_case_failing():
    report = {**REPORT, "cases": [_case("a", 1.0, claim_grounding=0.0)]}
    assert not any(line.startswith("failing cases") for line in summary_lines(report))


def test_summary_counts_conversations_that_were_not_tested():
    report = {**REPORT, "not_tested_runs": 1, "cases": [_case("a", 1.0)]}
    assert (
        "cases: 1, 1 conversation not tested (what the case tests never came up; neither"
        " passed nor failed)"
    ) in summary_lines(report)


def test_a_low_simulator_fidelity_does_not_make_a_case_failing():
    report = {**REPORT, "cases": [_case("a", 1.0, simulator_fidelity=0.2)]}
    assert not any(line.startswith("failing cases") for line in summary_lines(report))


def test_summary_counts_coverage_against_the_selected_cases():
    report = {
        **REPORT,
        "buckets": {"content": 1.0},
        "bucket_cases": {"content": 2},
        "selected_cases": 3,
        "cases": [_case("a", 1.0), _case("b", 1.0)],
    }
    lines = summary_lines(report)
    assert "cases: 2 of 3 ran" in lines
    assert "  content        1.00  (2 of 3 cases)" in lines


def test_summary_with_baseline_shows_both_sides_errored_counts():
    base = {**REPORT, "cases": [_case("a", 1.0)], "errored_cases": 0}
    compare = {**REPORT, "cases": [_case("a", None)], "errored_cases": 1}
    lines = summary_lines(compare, base)
    assert f"cases: 1, 1 {ERRORED}" in lines
    assert "baseline cases: 1" in lines
