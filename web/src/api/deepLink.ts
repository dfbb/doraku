export type RouteKey = "reading" | "wiki" | "studio" | "onboarding";
export type WikiSubTab = "pages" | "proposals" | "viewpoints";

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
  return "reading";
}

export function parseDeepLink(pathname: string, search: string): DeepLinkTarget {
  const route = routeFromPathname(pathname);
  const params = new URLSearchParams(search || "");
  const docId = params.get("doc")?.trim() || null;
  const anchor = params.get("anchor")?.trim() || "";
  const proposalId = params.get("proposal")?.trim() || null;
  const rawTab = params.get("tab")?.trim() || "";

  let wikiTab: WikiSubTab = "pages";
  if (proposalId || rawTab === "proposals") {
    wikiTab = "proposals";
  } else if (rawTab === "viewpoints") {
    wikiTab = "viewpoints";
  }

  return {
    route,
    docId,
    anchor,
    wikiTab,
    proposalId,
  };
}

export function resolveTabAfterPageLoad(currentTab: WikiSubTab, switchToPages: boolean): WikiSubTab {
  return switchToPages ? "pages" : currentTab;
}
