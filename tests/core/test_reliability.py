import pytest

from evalkit.core.reliability import CaseRuns, pass_hat_k, reliability, spread, wilson


def test_pass_hat_k_matches_tau_bench_examples():
    assert [pass_hat_k(3, 4, k) for k in (1, 2, 4)] == [0.75, 0.5, 0.0]
    assert pass_hat_k(4, 4, 4) == 1.0


def test_pass_hat_k_refuses_impossible_counts():
    for successes, runs, k in ((1, 2, 0), (1, 2, 3), (3, 2, 1), (-1, 2, 1)):
        with pytest.raises(ValueError):
            pass_hat_k(successes, runs, k)


def test_pass_hat_k_never_increases_with_k():
    for runs in range(1, 9):
        for successes in range(runs + 1):
            values = [pass_hat_k(successes, runs, k) for k in range(1, runs + 1)]
            assert all(a >= b for a, b in zip(values, values[1:], strict=False))
            assert values[0] == successes / runs


def test_wilson_bounds():
    interval = wilson(8, 10)
    assert interval.low == pytest.approx(0.4902, abs=1e-4)
    assert interval.high == pytest.approx(0.9433, abs=1e-4)
    none, every = wilson(0, 5), wilson(5, 5)
    assert none.low == 0.0 and 0 < none.high < 1
    assert every.high == 1.0 and 0 < every.low < 1
    for successes in range(11):
        bounds = wilson(successes, 10)
        assert bounds.low <= successes / 10 <= bounds.high
    for successes, total in ((0, 0), (6, 5), (-1, 5)):
        with pytest.raises(ValueError):
            wilson(successes, total)


def test_spread_needs_two_values():
    assert spread([]) is None and spread([0.5]) is None
    assert spread([0.2, 0.2]) == 0.0
    assert spread([0.0, 1.0]) == pytest.approx(0.8)
    assert spread([0.1 * i for i in range(11)]) == pytest.approx(0.8)
    assert spread([1.0, 0.0, 0.6, 0.5]) == pytest.approx(0.73)


def test_reliability_pools_cases():
    result = reliability(
        [
            CaseRuns(passed=(True, True, True, False), scores=(1.0, 0.9, 0.9, 0.4)),
            CaseRuns(passed=(True, True, True, True), scores=(1.0, 1.0, 1.0, 1.0)),
            CaseRuns(passed=(), scores=()),
        ]
    )
    assert result is not None
    assert (result.runs, result.cases, result.skipped_cases) == (8, 2, 1)
    assert (result.min_runs, result.max_runs) == (4, 4)
    assert [p.k for p in result.pass_k] == [1, 2, 3, 4]
    assert [p.value for p in result.pass_k] == [0.875, 0.75, 0.625, 0.5]
    assert (result.pass_1, result.pass_1_ci) == (0.875, wilson(7, 8))
    assert (result.pass_all, result.pass_all_ci) == (0.5, wilson(1, 2))
    assert result.mean_spread == pytest.approx(0.21)
    assert result.confidence == 0.95
    assert type(result).model_validate_json(result.model_dump_json()) == result


def test_reliability_with_unequal_runs_counts_each_k_over_cases_that_reach_it():
    result = reliability(
        [
            CaseRuns(passed=(True, False, True), scores=(1.0, 0.0, 1.0)),
            CaseRuns(passed=(True,), scores=(1.0,)),
        ]
    )
    assert result is not None
    assert [(p.k, p.cases) for p in result.pass_k] == [(1, 2), (2, 1), (3, 1)]
    assert result.pass_k[0].value == pytest.approx((2 / 3 + 1) / 2)
    assert result.pass_k[1].value == pytest.approx(1 / 3)
    assert result.pass_1 == 0.75
    assert (result.min_runs, result.max_runs) == (1, 3)
    assert result.mean_spread == pytest.approx(0.8)


def test_reliability_when_nothing_passes():
    result = reliability([CaseRuns(passed=(False, False), scores=(0.1, 0.1))] * 3)
    assert result is not None
    assert result.pass_all_ci == wilson(0, 3) and result.pass_1 == 0.0
    assert result.mean_spread == 0.0


def test_single_runs_have_no_spread():
    result = reliability([CaseRuns(passed=(True,), scores=(1.0,))])
    assert result is not None and result.mean_spread is None


def test_case_runs_refuse_non_finite_scores():
    with pytest.raises(ValueError):
        CaseRuns(passed=(True,), scores=(float("nan"),))


def test_reliability_without_runs_is_none():
    assert reliability([]) is None
    assert reliability([CaseRuns(passed=(), scores=())]) is None
