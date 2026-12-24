// @vitest-environment jsdom
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import type { CaseView } from "../lib/types";
import {
  closePage,
  failure,
  member,
  renderPage,
  stubServer,
} from "../testFixtures";
import { CasePage } from "./CasePage";

const revenue: CaseView = {
  case_ref: 1,
  case_id: "acme-revenue",
  content_hash: "abc",
  input: { question: "What was Acme's revenue in FY2025?" },
  expected: null,
  evaluators: { output: { answer_rubrics: { rubrics: [] } } },
  effective_evaluators: {},
  tags: ["income"],
  split_tags: ["income"],
  source: null,
  files: [],
  review_state: "review_requested",
  review: {
    state: "review_requested",
    requested_to: "akshat",
    updated_at: "2026-11-09T10:00:00Z",
  },
};

afterEach(closePage);

const CASE_URL = "/api/datasets/acme%40dev/cases/acme-revenue";

function serveCase(
  route: (url: string) => Promise<Response> | Response | undefined = () =>
    undefined,
) {
  const reviews: unknown[] = [];
  stubServer(async (url, init) => {
    const answer = await route(url);
    if (answer) return answer;
    if (url.endsWith("/cases/acme-revenue/review")) {
      reviews.push(JSON.parse(String(init?.body)));
      return Response.json({});
    }
    if (url.endsWith(CASE_URL)) return Response.json(revenue);
    if (url.endsWith("/events")) return Response.json({ events: [] });
    if (url.endsWith("/comments")) return Response.json({ threads: [] });
    if (url.includes("/scores")) return Response.json({ points: [] });
  });
  return reviews;
}

function openCase(caseId = "acme-revenue") {
  renderPage(
    member({ dev: ["reviewer"] }),
    `/datasets/acme@dev/cases/${encodeURIComponent(caseId)}`,
    <Route path="/datasets/:ref/cases/:caseId" element={<CasePage />} />,
  );
}

test("while the case loads, its page already shows where it is", async () => {
  serveCase((url) =>
    url.endsWith(CASE_URL) ? new Promise(() => {}) : undefined,
  );
  openCase();
  expect(
    await screen.findByRole("heading", { name: "acme-revenue" }),
  ).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "acme@dev" })).toHaveAttribute(
    "href",
    "/datasets/acme%40dev/cases",
  );
});

test("a reviewer approves a case with a note", async () => {
  const reviews = serveCase();
  openCase();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Approve" }));
  await user.type(
    screen.getByPlaceholderText("Comment (optional)"),
    "Matches the 10-K.",
  );
  await user.click(screen.getByRole("button", { name: "Approve" }));
  await vi.waitFor(() =>
    expect(reviews).toEqual([
      { action: "approve", comment: "Matches the 10-K." },
    ]),
  );
});

test("a reviewer can only request changes with a comment", async () => {
  const reviews = serveCase();
  openCase();
  const user = userEvent.setup();
  await user.click(
    await screen.findByRole("button", { name: "Request changes" }),
  );
  const send = screen.getByRole("button", { name: "Request changes" });
  expect(send).toBeDisabled();
  await user.type(
    screen.getByPlaceholderText("What needs to change?"),
    "Name the fiscal year.",
  );
  await user.click(send);
  await vi.waitFor(() =>
    expect(reviews).toEqual([
      { action: "request_changes", comment: "Name the fiscal year." },
    ]),
  );
});

test("the case's full evaluator config is offered once", async () => {
  serveCase();
  openCase();
  await screen.findByRole("button", { name: "Approve" });
  expect(screen.getAllByText("Full evaluator config")).toHaveLength(1);
});

test("a case whose YAML sets no evaluators says so, and that overlays can add some", async () => {
  serveCase((url) =>
    url.endsWith(CASE_URL)
      ? Response.json({ ...revenue, evaluators: {} })
      : undefined,
  );
  openCase();
  expect(
    await screen.findByText("No evaluators in this case's YAML"),
  ).toBeInTheDocument();
  expect(
    screen.getByText("Overlays can add evaluators for the agents they name."),
  ).toBeInTheDocument();
});

test("a case that fails to load shows the error under its header", async () => {
  serveCase((url) =>
    url.endsWith(CASE_URL) ? failure("store unavailable") : undefined,
  );
  openCase();
  expect(await screen.findByText(/store unavailable/)).toBeInTheDocument();
  expect(
    screen.getByRole("heading", { name: "acme-revenue" }),
  ).toBeInTheDocument();
});

test("a refresh that fails keeps the case on screen and says why", async () => {
  let loads = 0;
  serveCase((url) =>
    url.endsWith(CASE_URL) && ++loads > 1
      ? failure("store unavailable")
      : undefined,
  );
  openCase();
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "Approve" }));
  await user.click(screen.getByRole("button", { name: "Approve" }));
  expect(await screen.findByText(/store unavailable/)).toBeInTheDocument();
  expect(
    screen.getByText("What was Acme's revenue in FY2025?"),
  ).toBeInTheDocument();
});

test("when its changelog and comments cannot load, the case page says so", async () => {
  serveCase((url) =>
    url.endsWith("/events")
      ? failure("events unavailable")
      : url.endsWith("/comments")
        ? failure("comments unavailable")
        : undefined,
  );
  openCase();
  expect(await screen.findByText(/events unavailable/)).toBeInTheDocument();
  expect(await screen.findByText(/comments unavailable/)).toBeInTheDocument();
});

const refundChat: CaseView = {
  ...revenue,
  input: { question: "How long do refunds take?" },
  conversation: {
    user: { mode: "hybrid", turns: ["In days?"], goal: "Learn the delay." },
    max_turns: 5,
  },
};

const point = { experiment_id: 12, number: 3, repetitions: 1, scores: {} };

function serveChat({
  points = [point],
  runs = () => Response.json([]),
  pinned = refundChat,
  current = refundChat,
}: {
  points?: object[];
  runs?: () => Response;
  pinned?: CaseView;
  current?: CaseView;
}) {
  const caseId = encodeURIComponent(current.case_id);
  serveCase((url) => {
    if (url.endsWith(`/api/datasets/acme%40dev/cases/${caseId}`))
      return Response.json(current);
    if (url.includes("/scores")) return Response.json({ points });
    if (url.endsWith(`/api/experiments/12/runs?case_id=${caseId}`))
      return runs();
    if (url.endsWith(`/api/experiments/12/cases?case_id=${caseId}`))
      return Response.json([pinned]);
  });
}

const chatRun = (caseId = "acme-revenue") =>
  Response.json([
    {
      experiment_run_id: 40,
      case_id: caseId,
      repetition: 1,
      agent_run: {
        metrics: {
          conversation: {
            turns: 2,
            max_turns: 5,
            ended_by: "user_done",
            mode: "hybrid",
            messages: [
              { role: "user", content: "How long do refunds take?" },
              { role: "assistant", content: "About a week." },
              { role: "user", content: "In days?" },
              { role: "assistant", content: "Five working days." },
            ],
          },
        },
      },
    },
  ]);

test("a conversation case shows every turn of its latest run", async () => {
  serveChat({ runs: chatRun });
  openCase();
  const second = await screen.findByRole("listitem", { name: "Turn 2" });
  expect(within(second).getByText("Five working days.")).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "experiment #3" })).toHaveAttribute(
    "href",
    "/experiments/12/acme-revenue",
  );
  expect(screen.queryByText("Question")).toBeNull();
  expect(screen.queryByText(/has changed since/)).toBeNull();
});

test("the latest run is asked for by case id, whatever characters it has", async () => {
  const oddChat = { ...refundChat, case_id: "refunds & returns+eu" };
  serveChat({
    runs: () => chatRun(oddChat.case_id),
    pinned: oddChat,
    current: oddChat,
  });
  openCase(oddChat.case_id);
  expect(await screen.findByText("Five working days.")).toBeInTheDocument();
  expect(screen.queryByText(/has changed since/)).toBeNull();
});

test("a conversation case that never ran shows the messages it sends", async () => {
  serveChat({ points: [] });
  openCase();
  expect(await screen.findByText(/has not run yet/)).toBeInTheDocument();
  expect(screen.getByText("How long do refunds take?")).toBeInTheDocument();
  expect(screen.getByText("In days?")).toBeInTheDocument();
  expect(screen.getByText(/up to 5 turns in all/)).toBeInTheDocument();
});

test("a conversation from an earlier version of the case says so", async () => {
  serveChat({ runs: chatRun, pinned: { ...refundChat, content_hash: "old" } });
  openCase();
  expect(await screen.findByText(/has changed since that run/)).toBeVisible();
  expect(screen.getByText(/messages written in the case/)).toBeVisible();
  expect(screen.getByText("Five working days.")).toBeVisible();
});

const strictChat: CaseView = {
  ...refundChat,
  conversation: {
    user: { mode: "scripted", turns: ["In days?", "Thanks!"] },
    stop_on_stuck: true,
    expect: { "2": "Gives a number of days.", "3": "Closes politely." },
  },
};

test("a case that never ran shows what each reply must do", async () => {
  serveChat({ points: [], current: strictChat });
  openCase();
  expect(await screen.findByText(/Gives a number of days/)).toBeVisible();
  expect(screen.getByText(/Closes politely/)).toBeVisible();
  expect(screen.getByText(/ends early when the agent is stuck/)).toBeVisible();
});

test("the latest run shows each expectation at its turn, and those not reached", async () => {
  serveChat({ runs: chatRun, pinned: strictChat, current: strictChat });
  openCase();
  const second = await screen.findByRole("listitem", { name: "Turn 2" });
  expect(within(second).getByText(/Gives a number of days/)).toBeVisible();
  expect(
    screen.getByText(/Turn 3 was not reached.*Closes politely/),
  ).toBeVisible();
  expect(screen.getByText(/ends early when the agent is stuck/)).toBeVisible();
});

test("a latest run without a conversation says so", async () => {
  serveChat({});
  openCase();
  expect(await screen.findByText(/saved no conversation/)).toBeInTheDocument();
  expect(screen.getByText("In days?")).toBeInTheDocument();
});

test("when the latest run cannot load, the case's own messages still show", async () => {
  serveChat({ runs: () => failure("store unavailable") });
  openCase();
  expect(
    await screen.findByText(/latest run could not be loaded/),
  ).toBeInTheDocument();
  expect(screen.getByText("In days?")).toBeInTheDocument();
});
