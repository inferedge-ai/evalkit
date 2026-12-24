import { expect, test } from "vitest";
import { conversationTurns, endedText } from "./conversation";
import type { AtifTrajectory, ConversationRecord } from "./types";

const record = (over: Partial<ConversationRecord>): ConversationRecord => ({
  turns: 2,
  max_turns: 4,
  ended_by: "user_done",
  mode: "simulated",
  user_messages: ["a", "c"],
  ...over,
});

const trajectory = (
  steps: [AtifTrajectory["steps"][number]["source"], string][],
  extra?: Record<string, unknown>,
): AtifTrajectory => ({
  schema_version: "ATIF-v1.7",
  steps: steps.map(([source, message], i) => ({
    step_id: i + 1,
    source,
    message,
  })),
  extra,
});

const replies = (doc: AtifTrajectory) =>
  conversationTurns(record({}), doc).turns.map((t) => t.replies);

const authors = (r: ConversationRecord) =>
  conversationTurns(r, null).turns.map((t) => t.byCase);

test("only the first message of a simulated conversation is from the case", () => {
  expect(authors(record({}))).toEqual([true, false]);
});

test("every message of a scripted conversation is from the case", () => {
  expect(authors(record({ mode: "scripted" }))).toEqual([true, true]);
});

test("a hybrid conversation needs its case to tell who wrote a message", () => {
  const hybrid = record({ mode: "hybrid" });
  expect(conversationTurns(hybrid, null).authorsKnown).toBe(false);
  const known = conversationTurns(hybrid, null, {
    user: { mode: "hybrid", turns: ["c"] },
  });
  expect(known.authorsKnown).toBe(true);
  expect(known.turns.map((t) => t.byCase)).toEqual([true, true]);
});

test("replies are placed by the turn boundaries the trajectory stores", () => {
  const doc = trajectory(
    [
      ["agent", "b"],
      ["agent", "late"],
      ["agent", "d1"],
      ["agent", "d2"],
    ],
    {
      conversation_turns: [{ first_step_id: 1 }, { first_step_id: 3 }],
      conversation_unassigned_step_ids: [2],
    },
  );
  expect(replies(doc)).toEqual([["b"], ["d1", "d2"]]);
});

test("a last message the agent never took has no replies", () => {
  const doc = trajectory([["agent", "b"]], {
    conversation_turns: [{ first_step_id: 1 }],
  });
  expect(replies(doc)).toEqual([["b"], []]);
});

test("without stored boundaries, the user steps split the turns", () => {
  const doc = trajectory([
    ["user", "a"],
    ["agent", "b"],
    ["user", "c"],
    ["agent", " "],
    ["agent", "d"],
  ]);
  expect(replies(doc)).toEqual([["b"], ["d"]]);
});

test("a trajectory that cannot be split places no reply", () => {
  const built = conversationTurns(record({}), trajectory([["agent", "b"]]));
  expect(built.repliesPlaced).toBe(false);
  expect(built.turns.map((t) => t.user)).toEqual(["a", "c"]);
});

test("an ending this page does not know is shown by its name", () => {
  expect(endedText("new_reason")).toBe("new reason");
});
