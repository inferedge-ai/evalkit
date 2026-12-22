// @vitest-environment jsdom
import { cleanup, render } from "@testing-library/react";
import { afterEach, expect, test } from "vitest";
import type { Reliability, Report } from "../lib/types";
import { ReliabilityLine } from "./ScoreSummary";

afterEach(cleanup);

function reliability(overrides: Partial<Reliability> = {}): Reliability {
  return {
    runs: 18,
    cases: 5,
    skipped_cases: 0,
    min_runs: 3,
    max_runs: 4,
    pass_k: [
      { k: 1, value: 0.72, cases: 5 },
      { k: 4, value: 0.4, cases: 5 },
    ],
    pass_1: 0.72,
    pass_1_ci: { low: 0.61, high: 0.81 },
    pass_all: 0.4,
    pass_all_ci: { low: 0.12, high: 0.77 },
    confidence: 0.95,
    mean_spread: 0.35,
    ...overrides,
  };
}

function report(rel: Reliability | null | undefined): Report {
  return {
    experiment_id: "1",
    name: "#1",
    dataset: "acme@dev",
    metadata: {},
    cases: [],
    evaluators: [],
    buckets: {},
    bucket_cases: {},
    selected_cases: 5,
    errored_cases: 0,
    partly_errored_cases: 0,
    invalid_runs: 0,
    flagged_runs: 0,
    total_runs: 20,
    gauges: [],
    evaluator_columns: [],
    baseline_id: null,
    reliability: rel,
  };
}

test("shows pass^1 with its interval, the top pass^k and the spread", () => {
  const { container } = render(
    <ReliabilityLine report={report(reliability())} />,
  );
  const text = container.textContent ?? "";
  for (const part of [
    "pass^1",
    "0.72",
    "0.61–0.81",
    "pass^4",
    "0.40",
    "P90–P10",
    "0.35",
  ])
    expect(text, part).toContain(part);
  expect(text).toContain("18 runs over 5 cases");
  expect(text).not.toContain("without a counted run");
});

test("names partial pass^k coverage and skipped cases, hides a missing spread", () => {
  const rel = reliability({
    skipped_cases: 1,
    pass_k: [
      { k: 1, value: 0.72, cases: 5 },
      { k: 3, value: 0.5, cases: 2 },
    ],
    mean_spread: null,
  });
  const { container } = render(<ReliabilityLine report={report(rel)} />);
  const text = container.textContent ?? "";
  expect(text).toContain("2 of 5 cases");
  expect(text).toContain("1 without a counted run");
  expect(text).not.toContain("P90");
});

test("renders nothing without reliability", () => {
  expect(
    render(<ReliabilityLine report={report(null)} />).container.innerHTML,
  ).toBe("");
  expect(
    render(<ReliabilityLine report={report(undefined)} />).container.innerHTML,
  ).toBe("");
});
