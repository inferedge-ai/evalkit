// @vitest-environment jsdom
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import type { Me, TracingTokenInfo, WorkspaceRole } from "../lib/types";
import { closePage, renderPage, stubServer } from "../testFixtures";
import { WorkspacePage } from "./WorkspacePage";

vi.mock("../lib/endpoint", () => ({
  ENDPOINT_NOTE: "Reachable from the server.",
  PERSONAL_KEY_NOTE: "Keys live in evalkit.yaml.",
}));

const me: Me = {
  username: "akshat",
  is_admin: false,
  email: null,
  kind: "human",
  personal_workspace: "akshat",
  roles: {},
};

const prod: TracingTokenInfo = {
  id: 4,
  workspace: "dev",
  name: "finagent prod",
  description: "eu cluster",
  prefix: "ekt_default_dev_a1B2c3d4",
  created_by: "akshat",
  created_at: "2026-12-17T10:00:00Z",
  last_used_at: null,
};

afterEach(closePage);

function open(roles: WorkspaceRole[], tokens: TracingTokenInfo[]) {
  const writes: { url: string; method: string; body: unknown }[] = [];
  stubServer((url, init) => {
    const method = init?.method ?? "GET";
    if (!url.includes("/tracing-tokens")) return undefined;
    if (method !== "GET") {
      writes.push({
        url,
        method,
        body: init?.body ? JSON.parse(String(init.body)) : null,
      });
    }
    if (method === "POST")
      return Response.json({
        ...prod,
        id: 5,
        name: "staging",
        description: null,
        token: "ekt_secretsecret",
      });
    if (method === "DELETE") return Response.json({ ok: true });
    return Response.json(tokens);
  });
  renderPage(
    { ...me, roles: { dev: roles } },
    "/settings/workspace/tracing-tokens",
    <Route path="/settings/workspace/:tab" element={<WorkspacePage />} />,
  );
  return writes;
}

test("the list shows each token's name, description and prefix, never the token", async () => {
  open(["writer"], [prod]);
  expect(await screen.findByText("finagent prod")).toBeInTheDocument();
  expect(screen.getByText("eu cluster")).toBeInTheDocument();
  expect(screen.getByText("ekt_default_dev_a1B2c3d4…")).toBeInTheDocument();
  expect(screen.getByText(/last used never/)).toBeInTheDocument();
});

test("a writer creates a token and sees it once with the OTel variables", async () => {
  const writes = open(["writer"], []);
  const user = userEvent.setup();
  expect(
    await screen.findByText("No tracing tokens in @dev"),
  ).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "New token" }));
  const dialog = await screen.findByRole("dialog", {
    name: "New tracing token",
  });
  const create = within(dialog).getByRole("button", { name: "Create token" });
  expect(create).toBeDisabled();
  await user.type(within(dialog).getByLabelText("name"), " staging ");
  await user.click(create);
  await screen.findByRole("dialog", { name: "Tracing token created" });
  expect(writes).toEqual([
    {
      url: "/api/workspaces/dev/tracing-tokens",
      method: "POST",
      body: { name: "staging", description: null },
    },
  ]);
  expect(screen.getByLabelText("token")).toHaveTextContent("ekt_secretsecret");
  const env = screen.getByLabelText("environment").textContent ?? "";
  expect(env).toContain(
    "OTEL_EXPORTER_OTLP_TRACES_HEADERS='Authorization=Bearer%20ekt_secretsecret'",
  );
  expect(env).toContain("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=");
  expect(env).toContain("/api/otel/v1/traces");
  expect(env).not.toContain("EVALKIT_OTEL_TOKEN");
  expect(screen.getByLabelText("evalkit SDK")).toHaveTextContent(
    'with tracing.agent("<agent>"):',
  );
});

test("revoking asks in a dialog first, and cancel sends nothing", async () => {
  const writes = open(["writer"], [prod]);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: "revoke" }));
  const dialog = await screen.findByRole("alertdialog", {
    name: "Revoke finagent prod?",
  });
  expect(
    within(dialog).getByText("ekt_default_dev_a1B2c3d4…"),
  ).toBeInTheDocument();
  await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
  expect(writes).toEqual([]);
  await user.click(screen.getByRole("button", { name: "revoke" }));
  const again = await screen.findByRole("alertdialog");
  await user.click(within(again).getByRole("button", { name: "Revoke" }));
  await waitFor(() =>
    expect(writes).toEqual([
      {
        url: "/api/workspaces/dev/tracing-tokens/4",
        method: "DELETE",
        body: null,
      },
    ]),
  );
  await waitFor(() =>
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument(),
  );
});

test("a reviewer sees the tokens but cannot create or revoke", async () => {
  open(["reviewer"], [prod]);
  expect(await screen.findByText("finagent prod")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "New token" })).toBeNull();
  expect(screen.queryByRole("button", { name: "revoke" })).toBeNull();
});
