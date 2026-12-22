from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, Field

PASS_THRESHOLD = 0.8

WILSON_Z = 1.959963984540054
CONFIDENCE = 0.95


class Interval(BaseModel):
    low: float
    high: float


class PassK(BaseModel):
    k: int
    value: float
    cases: int


class Reliability(BaseModel):
    runs: int
    cases: int
    skipped_cases: int
    min_runs: int
    max_runs: int
    pass_k: list[PassK]
    pass_1: float
    pass_1_ci: Interval = Field(
        description="Wilson interval over every run pooled. Approximate: runs of one case are "
        "not independent."
    )
    pass_all: float
    pass_all_ci: Interval
    confidence: float = CONFIDENCE
    mean_spread: float | None


@dataclass(frozen=True)
class CaseRuns:
    passed: tuple[bool, ...]
    scores: tuple[float, ...]

    def __post_init__(self) -> None:
        if not all(math.isfinite(score) for score in self.scores):
            raise ValueError("scores must be finite numbers")


def pass_hat_k(successes: int, runs: int, k: int) -> float:
    if not 1 <= k <= runs:
        raise ValueError(f"k must be between 1 and {runs}, got {k}")
    if not 0 <= successes <= runs:
        raise ValueError(f"successes must be between 0 and {runs}, got {successes}")
    return math.comb(successes, k) / math.comb(runs, k)


def wilson(successes: int, total: int, z: float = WILSON_Z) -> Interval:
    if total < 1:
        raise ValueError("wilson needs at least one trial")
    if not 0 <= successes <= total:
        raise ValueError(f"successes must be between 0 and {total}, got {successes}")
    p = successes / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    low = 0.0 if successes == 0 else max(0.0, centre - half)
    high = 1.0 if successes == total else min(1.0, centre + half)
    return Interval(low=low, high=high)


def _percentile(ordered: Sequence[float], fraction: float) -> float:
    position = fraction * (len(ordered) - 1)
    below = math.floor(position)
    above = math.ceil(position)
    return ordered[below] + (ordered[above] - ordered[below]) * (position - below)


def spread(values: Sequence[float]) -> float | None:
    if len(values) < 2:
        return None
    ordered = sorted(values)
    return _percentile(ordered, 0.9) - _percentile(ordered, 0.1)


def _pass_k(judged: list[CaseRuns], k: int) -> PassK:
    eligible = [case for case in judged if len(case.passed) >= k]
    value = sum(pass_hat_k(sum(c.passed), len(c.passed), k) for c in eligible) / len(eligible)
    return PassK(k=k, value=value, cases=len(eligible))


def reliability(cases: Sequence[CaseRuns]) -> Reliability | None:
    judged = [case for case in cases if case.passed]
    if not judged:
        return None
    counts = [len(case.passed) for case in judged]
    runs = sum(counts)
    passes = sum(sum(case.passed) for case in judged)
    all_passed = sum(1 for case in judged if all(case.passed))
    spreads = [s for s in (spread(case.scores) for case in judged) if s is not None]
    return Reliability(
        runs=runs,
        cases=len(judged),
        skipped_cases=len(cases) - len(judged),
        min_runs=min(counts),
        max_runs=max(counts),
        pass_k=[_pass_k(judged, k) for k in range(1, max(counts) + 1)],
        pass_1=passes / runs,
        pass_1_ci=wilson(passes, runs),
        pass_all=all_passed / len(judged),
        pass_all_ci=wilson(all_passed, len(judged)),
        mean_spread=sum(spreads) / len(spreads) if spreads else None,
    )
