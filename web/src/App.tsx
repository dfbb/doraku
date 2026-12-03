import { useEffect, useState } from "react";
import { apiClient } from "./api/client";
import {
  parseDeepLink,
  shouldAutoEnterWizard,
  type RouteKey,
  type WikiSubTab,
} from "./api/deepLink";
import { JobsLogsDrawer } from "./components/JobsLogsDrawer";
import {
  OnboardingWizardFlow,
  type WizardStatusResponse,
} from "./components/OnboardingWizardFlow";
import { OnboardingPage } from "./pages/OnboardingPage";
import { StudioPage } from "./pages/StudioPage";
import { TodayReadingPage } from "./pages/TodayReadingPage";
import { WikiWorkspacePage } from "./pages/WikiWorkspacePage";

interface HealthSummary {
  status: string;
  documents?: number;
  pending_proposals?: number;
  running_jobs?: number;
  degraded_sources?: number;
}

export function App() {
  const initialLink = parseDeepLink(window.location.pathname, window.location.search);
  const [route, setRoute] = useState<RouteKey>(initialLink.route);
  const [health, setHealth] = useState<HealthSummary>({ status: "connecting" });
  const [wizardState, setWizardState] = useState<WizardStatusResponse | null>(null);
  const [wizardMode, setWizardMode] = useState(false);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [quoteTarget, setQuoteTarget] = useState<{ docId: string; anchor: string } | null>(
    initialLink.docId ? { docId: initialLink.docId, anchor: initialLink.anchor } : null,
  );
  const [wikiTab, setWikiTab] = useState<WikiSubTab>(initialLink.wikiTab);
  const [wikiProposalTarget, setWikiProposalTarget] = useState<string | null>(initialLink.proposalId);
  const [wikiPageTarget, setWikiPageTarget] = useState<string | null>(null);
  const [discussSeed, setDiscussSeed] = useState<{ docId: string; title: string } | null>(null);

  function navigate(next: RouteKey) {
    setRoute(next);
    const targetPath = next === "reading" ? "/reading" : `/${next}`;
    if (window.location.pathname !== targetPath || window.location.search) {
      window.history.pushState({}, "", targetPath);
    }
  }

  useEffect(() => {
    const onPop = () => {
      const parsed = parseDeepLink(window.location.pathname, window.location.search);
      setRoute(parsed.route);
      if (parsed.docId) {
        setQuoteTarget({ docId: parsed.docId, anchor: parsed.anchor });
      }
      if (parsed.route === "wiki") {
        setWikiTab(parsed.wikiTab);
        setWikiProposalTarget(parsed.proposalId);
      }
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  useEffect(() => {
    let cancelled = false;
    async function checkFirstRunWizard() {
      try {
        const wiz = await apiClient.get<WizardStatusResponse>("/api/v1/onboarding/wizard");
        if (cancelled) return;
        setWizardState(wiz);
        if (shouldAutoEnterWizard(wiz.wizard_completed, initialLink, window.location.pathname)) {
          setWizardMode(true);
        }
      } catch {
        // Keep workspace accessible if wizard status check fails
      }
    }
    void checkFirstRunWizard();
    return () => {
      cancelled = true;
    };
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

  async function handleSkipWizard() {
    try {
      await apiClient.post("/api/v1/onboarding/wizard/state", { wizard_completed: true });
    } catch {
      // Allow exiting wizard view even if persistence fails transiently
    }
    setWizardMode(false);
    navigate("reading");
  }

  return (
    <div>
      <header className="topbar">
        <div style={{ display: "flex", alignItems: "center", gap: "28px", height: "100%" }}>
          <span className="brand">Doraku</span>
          {wizardMode ? (
            <span className="badge-pill" data-tone="accent">
              首次启动引导
            </span>
          ) : (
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
          )}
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
        {wizardMode ? (
          <OnboardingWizardFlow
            mode="wizard"
            initialWizard={wizardState}
            onCompleteToProgress={() => {
              setWizardMode(false);
              navigate("progress");
            }}
            onSkipWizard={() => void handleSkipWizard()}
          />
        ) : (
          <>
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
                initialProposalId={wikiProposalTarget}
                onOpenQuote={openQuoteInReader}
              />
            )}
            {route === "studio" && (
              <StudioPage
                seedDiscussDoc={discussSeed}
                onConsumeSeed={() => setDiscussSeed(null)}
              />
            )}
            {route === "onboarding" && (
              <OnboardingPage
                onOpenQuote={openQuoteInReader}
                onNavigateProgress={() => navigate("progress")}
              />
            )}
            {route === "progress" && (
              <section className="workspace">
                <div className="surface" style={{ maxWidth: "760px", margin: "0 auto" }}>
                  <h1 className="page-title">后台抓取与 Wiki 编译已启动</h1>
                  <p className="prose">
                    双泳道流水线正在后台串行抓取选定渠道并 4 路并行编译主题 Wiki 与当前关注档案。
                  </p>
                  <div style={{ display: "flex", gap: "10px", flexWrap: "wrap", marginTop: "14px" }}>
                    <button type="button" className="btn-primary" onClick={() => setDrawerOpen(true)}>
                      查看实时任务与日志
                    </button>
                    <button type="button" className="btn-subtle" onClick={() => navigate("reading")}>
                      前往今日阅读
                    </button>
                    <button type="button" className="btn-subtle" onClick={() => navigate("onboarding")}>
                      返回导入与引导
                    </button>
                  </div>
                </div>
              </section>
            )}
          </>
        )}
      </main>

      <JobsLogsDrawer open={drawerOpen} onClose={() => setDrawerOpen(false)} />
    </div>
  );
}
