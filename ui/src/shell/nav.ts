import {
  Activity,
  BookOpenText,
  Bot,
  Boxes,
  BrainCircuit,
  ClipboardCheck,
  Database,
  FlaskConical,
  Layers,
  Users,
  Waypoints,
} from "lucide-react";
import { useMemo } from "react";
import { usePasswordLogin } from "../auth/oidc";
import { extensions } from "../extensions";
import type { NavItem, SettingsPage } from "../lib/extensions";
import { useMe } from "./capabilities";
import { useWorkspace } from "./workspace";

export interface NavSection {
  label?: string;
  items: NavItem[];
}

export const DOCS_NAV: NavItem = {
  to: "/docs",
  label: "Docs",
  icon: BookOpenText,
};

export function getNavSections(): NavSection[] {
  const sections: NavSection[] = [
    {
      label: "Evaluate",
      items: [
        { to: "/datasets", label: "Datasets", icon: Database },
        { to: "/experiments", label: "Experiments", icon: FlaskConical },
        { to: "/reviews", label: "Reviews", icon: ClipboardCheck },
        ...extensions.nav.filter((item) => item.section === "Evaluate"),
      ],
    },
    {
      label: "Observe",
      items: [
        { to: "/runs", label: "Runs", icon: Activity },
        { to: "/agents", label: "Agents", icon: Bot },
        ...extensions.nav.filter((item) => item.section === "Observe"),
      ],
    },
    { items: extensions.nav.filter((item) => !item.section) },
  ];
  return sections.filter((section) => section.items.length > 0);
}

const WORKSPACE_SETTINGS: NavItem = {
  to: "/settings/workspace",
  label: "Workspace",
  icon: Boxes,
};

const USERS_SETTINGS: NavItem = {
  to: "/settings/users",
  label: "Users",
  icon: Users,
};

const APP_SETTINGS: NavItem[] = [
  { to: "/settings/workspaces", label: "Workspaces", icon: Layers },
  { to: "/settings/llm-providers", label: "LLM providers", icon: BrainCircuit },
  { to: "/settings/trace-sources", label: "Trace sources", icon: Waypoints },
];

const EVALKIT_SETTINGS = [
  WORKSPACE_SETTINGS,
  USERS_SETTINGS,
  ...APP_SETTINGS,
].map((item) => item.to);

export function getWrapperSettings(): {
  account: SettingsPage[];
  workspace: SettingsPage[];
  organization: SettingsPage[];
} {
  const taken = new Set(EVALKIT_SETTINGS);
  const claim = (page: SettingsPage) => {
    const to = `/settings/${page.name}`;
    if (!/^[a-z0-9-]+$/.test(page.name) || taken.has(to)) return false;
    taken.add(to);
    return true;
  };
  return {
    account: extensions.accountSettings.filter(claim),
    workspace: (extensions.workspaceSettings ?? []).filter(claim),
    organization: extensions.organizationSettings.filter(claim),
  };
}

function toSettingsItem(page: SettingsPage): NavItem {
  return { to: `/settings/${page.name}`, label: page.label, icon: page.icon };
}

export function useSettingsSections(): NavSection[] {
  const me = useMe();
  const { workspace } = useWorkspace();
  const usersPage = usePasswordLogin() !== "none";
  return useMemo(
    () => getSettingsSections(me.is_admin, workspace.name, usersPage),
    [me.is_admin, workspace.name, usersPage],
  );
}

function getSettingsSections(
  isAdmin: boolean,
  workspace: string,
  usersPage: boolean,
): NavSection[] {
  const wrapperSettings = getWrapperSettings();
  const adminSections: NavSection[] = [
    {
      label: "Organization",
      items: [
        ...(usersPage ? [USERS_SETTINGS] : []),
        ...wrapperSettings.organization.map(toSettingsItem),
      ],
    },
    { label: "App settings", items: APP_SETTINGS },
  ];
  const sections: NavSection[] = [
    {
      label: "Account",
      items: wrapperSettings.account.map(toSettingsItem),
    },
    ...(isAdmin ? adminSections : []),
    {
      label: "Workspace",
      items: [
        { ...WORKSPACE_SETTINGS, label: `@${workspace}` },
        ...wrapperSettings.workspace.map(toSettingsItem),
      ],
    },
  ];
  return sections.filter((section) => section.items.length > 0);
}
