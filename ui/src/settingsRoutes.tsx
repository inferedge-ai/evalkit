import { Fragment } from "react";
import type { ReactNode } from "react";
import { Navigate, Route, useParams } from "react-router-dom";
import { usePasswordLogin } from "./auth/oidc";
import { LlmProvidersPage } from "./pages/LlmProvidersPage";
import { TraceSourcesPage } from "./pages/TraceSourcesPage";
import { UsersAdminPage } from "./pages/UsersAdmin";
import { WorkspacePage } from "./pages/WorkspacePage";
import { WorkspacesPage } from "./pages/WorkspacesPage";
import { getWrapperSettings, useSettingsSections } from "./shell/nav";
import { useWorkspace } from "./shell/workspace";

// A workspace switch keeps Settings open, so a workspace's page starts again for the new one.
function ResetOnWorkspaceSwitch({ children }: { children: ReactNode }) {
  const { workspace } = useWorkspace();
  return <Fragment key={workspace.name}>{children}</Fragment>;
}

function FirstSettingsPage() {
  const [first] = useSettingsSections();
  // Until it's known, the list may start with a Users page the server doesn't have.
  if (usePasswordLogin() === undefined) return null;
  return <Navigate to={first.items[0].to} replace />;
}

function MovedWorkspaceTab() {
  const { tab } = useParams();
  return <Navigate to={`/settings/workspace/${tab}`} replace />;
}

export function renderSettingsRoutes() {
  const { account, workspace, organization } = getWrapperSettings();
  return (
    <>
      <Route path="/settings" element={<FirstSettingsPage />} />
      <Route
        path="/settings/workspace"
        element={<Navigate to="evaluators" replace />}
      />
      <Route
        path="/settings/workspace/:tab"
        element={
          <ResetOnWorkspaceSwitch>
            <WorkspacePage />
          </ResetOnWorkspaceSwitch>
        }
      />
      <Route path="/settings/users" element={<UsersAdminPage />} />
      <Route path="/settings/workspaces" element={<WorkspacesPage />} />
      <Route path="/settings/trace-sources" element={<TraceSourcesPage />} />
      <Route path="/settings/llm-providers" element={<LlmProvidersPage />} />
      {[...account, ...organization].map((page) => (
        <Route
          key={page.name}
          path={`/settings/${page.name}`}
          element={page.element}
        />
      ))}
      {workspace.map((page) => (
        <Route
          key={page.name}
          path={`/settings/${page.name}`}
          element={
            <ResetOnWorkspaceSwitch>{page.element}</ResetOnWorkspaceSwitch>
          }
        />
      ))}
    </>
  );
}

export function renderMovedSettingsRoutes() {
  return (
    <>
      <Route
        path="/workspace"
        element={<Navigate to="/settings/workspace" replace />}
      />
      <Route path="/workspace/:tab" element={<MovedWorkspaceTab />} />
      <Route
        path="/users"
        element={<Navigate to="/settings/users" replace />}
      />
      <Route
        path="/admin/trace-sources"
        element={<Navigate to="/settings/trace-sources" replace />}
      />
      <Route
        path="/admin/llm-providers"
        element={<Navigate to="/settings/llm-providers" replace />}
      />
    </>
  );
}
