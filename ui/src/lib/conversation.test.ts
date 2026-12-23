import { expect, test } from "vitest";
import { conversationTurns, endedText } from "./conversation";
import type { ConversationRecord } from "./types";

const record = (over: Partial<ConversationRecord>): ConversationRecord => ({
  turns: 2,
  max_turns: 4,
  ended_by: "user_done",
  mode: "simulated",
  messages: [
    { role: "user", content: "a" },
    { role: "assistant", content: "b" },
    { role: "user", content: "c" },
    { role: "assistant", content: "d" },
  ],
  ...over,
});

const authors = (r: ConversationRecord) =>
  conversationTurns(r).turns.map((t) => t.byCase);

test("only the first message of a simulated conversation is from the case", () => {
  expect(authors(record({}))).toEqual([true, false]);
});

test("every message of a scripted conversation is from the case", () => {
  expect(authors(record({ mode: "scripted" }))).toEqual([true, true]);
});

test("a hybrid conversation needs its case to tell who wrote a message", () => {
  const hybrid = record({ mode: "hybrid" });
  expect(conversationTurns(hybrid).authorsKnown).toBe(false);
  const known = conversationTurns(hybrid, {
    user: { mode: "hybrid", turns: ["c"] },
  });
  expect(known.authorsKnown).toBe(true);
  expect(known.turns.map((t) => t.byCase)).toEqual([true, true]);
});

test("the fixed history of a golden case is kept apart from its turns", () => {
  const { history, turns } = conversationTurns(
    record({ mode: "golden", history_len: 2 }),
  );
  expect(history.map((m) => m.content)).toEqual(["a", "b"]);
  expect(turns).toEqual([
    { number: 1, user: "c", replies: ["d"], byCase: true },
  ]);
});

test("an ending this page does not know is shown by its name", () => {
  expect(endedText("new_reason")).toBe("new reason");
});
