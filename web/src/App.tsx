import { useEffect, useState } from "react";
import { apiClient } from "./api/client";
import { JobsLogsDrawer } from "./components/JobsLogsDrawer";
import { OnboardingPage } from "./pages/OnboardingPage";
import { StudioPage } from "./pages/StudioPage";
import { TodayReadingPage } from "./pages/TodayReadingPage";
import { WikiWorkspacePage } from "./pages/WikiWorkspacePage";

type RouteKey = "reading" | "wiki" | "studio" | "onboarding";

interface HealthSummary {
  status: string;
  documents?: number;
  pending_proposals?: number;
  running_jobs?: number;
  degraded_sources?: number;
}

function routeFromPathname(pathname: string): RouteKey {
  if (pathname.startsWith("/wiki")) return "wiki";
  if (pathname.startsWith("/studio")) return "studio";
  if (pathname.startsWith("/onboarding")) return "onboarding";
  return "reading";
}

export function App() {
  const [route, setRoute] = useState<RouteKey>(() => routeFromPathname(window.location.pathname));
  const [health, setHealth] = useState<HealthSummary>({ status: "connecting" });
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [quoteTarget, setQuoteTarget] = useState<{ docId: string; anchor: string } | null>(null);
  const [wikiTab, setWikiTab] = useState<"pages" | "proposals" | "viewpoints">("pages");
  const [wikiPageTarget, setWikiPageTarget] = useState<string | null>(null);
  const [discussSeed, setDiscussSeed] = useState<{ docId: string; title: string } | null>(null);

  function navigate(next: RouteKey) {
    setRoute(next);
    const targetPath = next === "reading" ? "/reading" : `/${next}`;
    if (window.location.pathname !== targetPath) {
      window.history.pushState({}, "", targetPath);
    }
  }

  useEffect(() => {
    const onPop = () => setRoute(routeFromPathname(window.location.pathname));
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  useEffect(() => {
    async function pollHealth() {
      try {
        const h = await apiClient.get<HealthSummary>("/api/v1/health");
        setHealth(h);
      } catch {
        setHealth({ status: "offline" });
      }
    }
    void pollHealth();
    const timer = window.setInterval(() => void pollHealth(), 8000);
    return () => window.clearInterval(timer);
  }, []);

  function openQuoteInReader(docId: string, anchor: string) {
    setQuoteTarget({ docId, anchor });
    navigate("reading");
  }

  return (
    <div>
      <header className="topbar">
        <div style={{ display: "flex", alignItems: "center", gap: "28px", height: "100%" }}>
          <span className="brand">Doraku</span>
          <nav className="nav-tabs" aria-label="主工作区导航">
            {(
              [
                ["reading", "今日阅读"],
                ["wiki", "我的 Wiki"],
                ["studio", "讨论与创作"],
                ["onboarding", "导入与引导"],
              ] as const
            ).map(([key, label]) => (
              <button
                key={key}
                type="button"
                className="nav-tab"
                aria-current={route === key ? "page" : undefined}
                onClick={() => navigate(key)}
              >
                {label}
              </button>
            ))}
          </nav>
        </div>

        <div className="topbar-right tabular">
          <span className={health.status === "ok" ? "status-ok" : "status-err"}>
            {health.status === "ok" ? "守护在线" : "离线"}
          </span>
          {typeof health.running_jobs === "number" && <span>运行任务 {health.running_jobs}</span>}
          {typeof health.degraded_sources === "number" && health.degraded_sources > 0 && (
            <span className="status-warn">异常源 {health.degraded_sources}</span>
          )}
          <button type="button" className="btn-subtle" onClick={() => setDrawerOpen(true)}>
            任务与日志
          </button>
        </div>
      </header>

      <main>
        {route === "reading" && (
          <TodayReadingPage
            initialDocId={quoteTarget?.docId}
            initialAnchor={quoteTarget?.anchor}
            onStartDiscuss={(docId, title) => {
              setDiscussSeed({ docId, title });
              navigate("studio");
            }}
            onNavigateWikiProposals={() => {
              setWikiTab("proposals");
              navigate("wiki");
            }}
            onOpenWikiPage={(relPath) => {
              setWikiTab("pages");
              setWikiPageTarget(relPath);
              navigate("wiki");
            }}
          />
        )}
        {route === "wiki" && (
          <WikiWorkspacePage
            initialTab={wikiTab}
            initialPagePath={wikiPageTarget}
            onOpenQuote={openQuoteInReader}
          />
        )}
        {route === "studio" && (
          <StudioPage
            seedDiscussDoc={discussSeed}
            onConsumeSeed={() => setDiscussSeed(null)}
          />
        )}
        {route === "onboarding" && <OnboardingPage onOpenQuote={openQuoteInReader} />}
      </main>

      <JobsLogsDrawer open={drawerOpen} onClose={() => setDrawerOpen(false)} />
    </div>
  );
}
