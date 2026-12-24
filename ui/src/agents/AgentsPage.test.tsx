// @vitest-environment jsdom
import { screen, within } from "@testing-library/react";
import { Route } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import type { AgentInfo, WorkspaceRole } from "../lib/types";
import {
  closePage,
  devWorkspace,
  member,
  renderPage,
  stubServer,
} from "../testFixtures";
import { AgentsPage } from "./AgentsPage";

// The agent form imports a file outside ui/ that jsdom runs can't load.
vi.mock("./AgentForm", () => ({ AgentForm: () => null }));

function agent(name: string): AgentInfo {
  return {
    id: 7,
    name,
    workspace: "dev",
    ref: `${name}@dev`,
    slug: `${name}@dev`,
    workspace_type: "shared",
    harness_url: null,
    trajectory_source: "atif",
    repo_url: null,
    settings: {
      max_concurrent_runs: 4,
      trajectory_wait_seconds: 30,
      run_timeout_seconds: 600,
      conversation_timeout_seconds: 3600,
      poll_interval_seconds: 2,
      stop_grace_seconds: 10,
      provides: null,
      trace_source: null,
      project: null,
      trace_filter: null,
      import_settle_seconds: 15,
      import_wait_seconds: 120,
      app_runs_cron: "*/5 * * * *",
      app_runs_per_pass: 100,
    },
    driver: "sdk",
    archived: false,
    has_api_key: false,
    app_runs_stored_until: null,
  };
}

afterEach(closePage);

function openAgents(agents: AgentInfo[], roles: WorkspaceRole[] = ["writer"]) {
  stubServer((url) => {
    if (url.includes("/api/agents?")) return Response.json(agents);
  });
  renderPage(
    member({ dev: roles }),
    "/agents",
    <Route path="/agents" element={<AgentsPage />} />,
  );
}

test("a workspace without agents says so and how to add one", async () => {
  openAgents([]);
  expect(await screen.findByText("No agents in @dev")).toBeInTheDocument();
  expect(screen.getByText(/evalkit agents create/)).toBeInTheDocument();
});

test("a reader of a workspace without agents is told it is read-only for them", async () => {
  openAgents([], ["reviewer"]);
  expect(await screen.findByText("No agents in @dev")).toBeInTheDocument();
  expect(
    screen.getByText("This workspace is read-only for you."),
  ).toBeInTheDocument();
  expect(screen.queryByText(/evalkit agents create/)).toBeNull();
});

test("an admin viewing an archived workspace without agents is told it is archived", async () => {
  stubServer((url) => {
    if (url.endsWith("/api/workspaces?include_archived=true"))
      return Response.json([{ ...devWorkspace, archived: true }]);
    if (url.includes("/api/agents?")) return Response.json([]);
  });
  renderPage(
    { ...member({}), is_admin: true },
    "/agents",
    <Route path="/agents" element={<AgentsPage />} />,
  );
  expect(
    await screen.findByText("This workspace is archived."),
  ).toBeInTheDocument();
});

test("in an archived workspace with agents, the list says why there is no New agent button", async () => {
  stubServer((url) => {
    if (url.endsWith("/api/workspaces?include_archived=true"))
      return Response.json([{ ...devWorkspace, archived: true }]);
    if (url.includes("/api/agents?")) return Response.json([agent("billing")]);
  });
  renderPage(
    { ...member({}), is_admin: true },
    "/agents",
    <Route path="/agents" element={<AgentsPage />} />,
  );
  expect(
    await screen.findByText("This workspace is archived."),
  ).toBeInTheDocument();
  expect(screen.getByText("billing")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "New agent" })).toBeNull();
});

test("the page header counts the workspace's agents", async () => {
  openAgents([agent("billing"), agent("support")]);
  const header = await screen.findByRole("banner");
  expect(await within(header).findByText("2 agents")).toBeInTheDocument();
});
