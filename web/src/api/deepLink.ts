export type RouteKey = "reading" | "wiki" | "studio" | "onboarding" | "progress";
export type WikiSubTab =
  | "focus"
  | "outputs"
  | "methodology"
  | "worldview"
  | "proposals"
  | "viewpoints";

export interface DeepLinkTarget {
  route: RouteKey;
  docId: string | null;
  anchor: string;
  wikiTab: WikiSubTab;
  proposalId: string | null;
}

export function routeFromPathname(pathname: string): RouteKey {
  if (pathname.startsWith("/wiki")) return "wiki";
  if (pathname.startsWith("/studio")) return "studio";
  if (pathname.startsWith("/onboarding")) return "onboarding";
  if (pathname.startsWith("/progress")) return "progress";
  return "reading";
}

export function shouldAutoEnterWizard(
  wizardCompleted: boolean,
  initialLink: DeepLinkTarget,
  pathname: string,
): boolean {
  if (wizardCompleted) return false;
  if (initialLink.docId || initialLink.proposalId) return false;
  if (initialLink.route === "progress" || pathname.startsWith("/progress")) return false;
  if (initialLink.wikiTab !== "focus") return false;
  return true;
}

export function parseDeepLink(pathname: string, search: string): DeepLinkTarget {
  const route = routeFromPathname(pathname);
  const params = new URLSearchParams(search || "");
  const docId = params.get("doc")?.trim() || null;
  const anchor = params.get("anchor")?.trim() || "";
  const proposalId = params.get("proposal")?.trim() || null;
  const rawTab = params.get("tab")?.trim() || "";

  let wikiTab: WikiSubTab = "focus";
  if (proposalId || rawTab === "proposals") {
    wikiTab = "proposals";
  } else if (rawTab === "viewpoints") {
    wikiTab = "viewpoints";
  } else if (rawTab === "outputs") {
    wikiTab = "outputs";
  } else if (rawTab === "methodology") {
    wikiTab = "methodology";
  } else if (rawTab === "worldview") {
    wikiTab = "worldview";
  } else if (rawTab === "pages" || rawTab === "focus") {
    wikiTab = "focus";
  }

  return {
    route,
    docId,
    anchor,
    wikiTab,
    proposalId,
  };
}

export function resolveTabAfterPageLoad(currentTab: WikiSubTab, switchToFocus: boolean): WikiSubTab {
  return switchToFocus ? "focus" : currentTab;
}
