// @vitest-environment jsdom
import { render, screen, within } from "@testing-library/react";
import { expect, test } from "vitest";
import { ScoreDetail } from "./bits";

test("a rubric table names each item's verdict for a screen reader", () => {
  render(
    <ScoreDetail
      score={{
        score: 0.5,
        label: null,
        explanation: null,
        items: [
          { rubric: "states the late fee", verdict: "satisfied" },
          { rubric: "cites the policy", verdict: "missing" },
        ],
      }}
    />,
  );

  const verdictOf = (rubric: RegExp) =>
    within(screen.getByRole("row", { name: rubric })).getByRole("img");
  expect(verdictOf(/late fee/)).toHaveAccessibleName("satisfied");
  expect(verdictOf(/policy/)).toHaveAccessibleName("absent");
});

test("a field only some items have leaves the other cells empty", () => {
  render(
    <ScoreDetail
      score={{
        score: 0.5,
        label: "flag",
        explanation: null,
        items: [
          { value: "30 days", verdict: "grounded" },
          { value: "12 months", verdict: "unsupported", flagged: true },
        ],
      }}
    />,
  );
  const [, first, second] = screen.getAllByRole("row");
  expect(within(first).getAllByRole("cell").at(-1)).toBeEmptyDOMElement();
  expect(within(second).getAllByRole("cell").at(-1)).toHaveTextContent("true");
});
