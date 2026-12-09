// @vitest-environment jsdom
import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Route } from "react-router-dom";
import { afterEach, expect, test, vi } from "vitest";
import { queryClient } from "../lib/query";
import type { Me } from "../lib/types";
import { MeContext } from "../shell/capabilities";
import { closePage, renderPage, stubServer } from "../testFixtures";
import { LlmProvidersPage } from "./LlmProvidersPage";

// The provider form imports a file outside ui/ that jsdom runs can't load.
vi.mock("./LlmProviderForm", () => ({ LlmProviderForm: () => null }));

const admin: Me = {
  username: "root",
  is_admin: true,
  email: null,
  kind: "human",
  personal_workspace: "root",
  roles: {},
};

const judge = (model: string) => ({
  provider: "openai",
  model,
  reasoning_effort: "high",
});

afterEach(closePage);

test("reopening the page shows the server's current default judge", async () => {
  queryClient.setQueryData(["/judge-default"], judge("old-model"));
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url.endsWith("/api/auth/providers"))
        return Response.json({ password: "all", oidc: null });
      if (url.endsWith("/api/judge-default"))
        return Response.json(judge("new-model"));
      return Response.json([]);
    }),
  );

  render(
    <QueryClientProvider client={queryClient}>
      <MeContext.Provider value={admin}>
        <LlmProvidersPage />
      </MeContext.Provider>
    </QueryClientProvider>,
  );

  await waitFor(() =>
    expect(
      (screen.getByLabelText("judge model") as HTMLInputElement).value,
    ).toBe("new-model"),
  );
});

test("without providers, an admin is told how to add one", async () => {
  stubServer((url) =>
    url.endsWith("/api/judge-default")
      ? Response.json({ detail: "no default judge" }, { status: 404 })
      : undefined,
  );
  renderPage(
    admin,
    "/settings/llm-providers",
    <Route path="/settings/llm-providers" element={<LlmProvidersPage />} />,
  );
  expect(await screen.findByText("No LLM providers")).toBeInTheDocument();
  expect(screen.getByText(/Add one with New provider/)).toBeInTheDocument();
  expect(screen.getByText("evalkit llm-providers create")).toBeInTheDocument();
});

test("saving replaces the default judge, leaving unset fields out of the model call", async () => {
  queryClient.clear();
  const sent: unknown[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/api/auth/providers"))
        return Response.json({ password: "all", oidc: null });
      if (url.endsWith("/api/judge-default") && init?.method === "PUT") {
        sent.push(JSON.parse(String(init.body)));
        return Response.json(JSON.parse(String(init.body)));
      }
      if (url.endsWith("/api/judge-default"))
        return Response.json({ ...judge("gpt-5"), params: {} });
      if (url.includes("/api/llm-providers"))
        return Response.json([
          {
            name: "openai",
            base_url: "https://api.openai.com/v1",
            api_type: "openai",
            has_api_key: true,
            archived: false,
            managed: false,
          },
        ]);
      return Response.json([]);
    }),
  );

  render(
    <QueryClientProvider client={queryClient}>
      <MeContext.Provider value={admin}>
        <LlmProvidersPage />
      </MeContext.Provider>
    </QueryClientProvider>,
  );

  const effort = (await screen.findByLabelText(
    "judge reasoning effort",
  )) as HTMLInputElement;
  await waitFor(() => expect(effort.value).toBe("high"));
  expect(screen.getByText(/Called as openai./)).toBeInTheDocument();
  fireEvent.change(effort, { target: { value: "" } });
  fireEvent.click(screen.getByText("Add parameter"));
  fireEvent.change(screen.getByLabelText("parameter 1 name"), {
    target: { value: "temperature" },
  });
  fireEvent.change(screen.getByLabelText("parameter 1 value"), {
    target: { value: "0" },
  });
  fireEvent.click(screen.getByText("Save"));

  await waitFor(() =>
    expect(sent).toEqual([
      {
        provider: "openai",
        model: "gpt-5",
        reasoning_effort: null,
        max_tokens: null,
        params: { temperature: 0 },
      },
    ]),
  );
});

test("a managed provider shows no address and can be archived but not edited", async () => {
  stubServer((url) => {
    if (url.endsWith("/api/judge-default"))
      return Response.json({ detail: "no default judge" }, { status: 404 });
    if (url.includes("/api/llm-providers"))
      return Response.json([
        {
          name: "gateway",
          base_url: null,
          api_type: "litellm_proxy",
          has_api_key: true,
          archived: false,
          managed: true,
        },
      ]);
    return undefined;
  });
  renderPage(
    admin,
    "/settings/llm-providers",
    <Route path="/settings/llm-providers" element={<LlmProvidersPage />} />,
  );
  expect(await screen.findByText(/Managed by the server/)).toBeInTheDocument();
  expect(screen.queryByText(/null/)).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: "edit" })).toBeDisabled();
  expect(screen.getByRole("button", { name: "archive" })).toBeEnabled();
});
