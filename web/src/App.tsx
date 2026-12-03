import { useEffect, useRef, useState } from "react";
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
import { ProgressPage } from "./pages/ProgressPage";
import { StudioPage } from "./pages/StudioPage";
import { TodayReadingPage } from "./pages/TodayReadingPage";
import { WikiWorkspacePage } from "./pages/WikiWorkspacePage";
import {
  applyDisplayPreferences,
  loadFontSize,
  loadThemeMode,
  type FontSizeOption,
  type ThemeMode,
} from "./styles/preferences";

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
  const [fontSize, setFontSize] = useState<FontSizeOption>(() => loadFontSize());
  const [themeMode, setThemeMode] = useState<ThemeMode>(() => loadThemeMode());
  const [fontMenuOpen, setFontMenuOpen] = useState(false);
  const fontMenuRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    applyDisplayPreferences(fontSize, themeMode);
  }, [fontSize, themeMode]);

  useEffect(() => {
    if (!fontMenuOpen) return;
    const onPointerDown = (ev: MouseEvent) => {
      if (fontMenuRef.current && !fontMenuRef.current.contains(ev.target as Node)) {
        setFontMenuOpen(false);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") setFontMenuOpen(false);
    };
    window.addEventListener("mousedown", onPointerDown);
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("mousedown", onPointerDown);
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [fontMenuOpen]);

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
                  ["progress", "运行进度"],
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

          <div className="font-menu-wrap" ref={fontMenuRef}>
            <button
              type="button"
              className="icon-btn"
              aria-label="字体大小"
              aria-haspopup="menu"
              aria-expanded={fontMenuOpen}
              title="切换字体大小（大 / 中 / 小）"
              onClick={() => setFontMenuOpen((v) => !v)}
            >
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M4 19L9.5 5L15 19" />
                <path d="M6.2 14h6.6" />
                <path d="M16.5 11.5c.8-.9 2.7-1.1 3.5.1.5.7.5 2 .5 3.4v4" />
                <path d="M20.5 15.2c-1.8-.1-4 .3-4 2.1 0 1.2 1 1.8 2.1 1.8 1 0 1.7-.5 1.9-1.2" />
              </svg>
            </button>
            {fontMenuOpen && (
              <div className="font-menu" role="menu" aria-label="选择字体风格">
                {(
                  [
                    ["large", "大", "大号舒适阅读"],
                    ["medium", "中", "标准清晰字号"],
                    ["small", "小", "紧凑原版字号"],
                  ] as const
                ).map(([sizeKey, label, desc]) => (
                  <button
                    key={sizeKey}
                    type="button"
                    role="menuitemradio"
                    aria-checked={fontSize === sizeKey}
                    className="font-menu-item"
                    data-active={fontSize === sizeKey ? "true" : "false"}
                    onClick={() => {
                      setFontSize(sizeKey);
                      setFontMenuOpen(false);
                    }}
                  >
                    <span className="font-menu-item-main">
                      <span className="font-menu-sample" data-sample={sizeKey}>Aa</span>
                      <span>{label}</span>
                      <span className="font-menu-desc">{desc}</span>
                    </span>
                    {fontSize === sizeKey && <span aria-hidden="true">✓</span>}
                  </button>
                ))}
              </div>
            )}
          </div>

          <button
            type="button"
            className="icon-btn"
            aria-label={themeMode === "dark" ? "切换浅色主题" : "切换深色主题"}
            title={themeMode === "dark" ? "当前深色主题，点击切换浅色" : "当前浅色主题，点击切换深色"}
            onClick={() => setThemeMode((prev) => (prev === "dark" ? "light" : "dark"))}
          >
            {themeMode === "dark" ? (
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <circle cx="12" cy="12" r="4.5" />
                <path d="M12 2.5v2.2M12 19.3v2.2M4.9 4.9l1.6 1.6M17.5 17.5l1.6 1.6M2.5 12h2.2M19.3 12h2.2M4.9 19.1l1.6-1.6M17.5 6.5l1.6-1.6" />
              </svg>
            ) : (
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M20.2 14.8A8.5 8.5 0 0 1 9.2 3.8a8.5 8.5 0 1 0 11 11z" />
              </svg>
            )}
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
                  if (relPath.includes("methodology")) {
                    setWikiTab("methodology");
                  } else if (relPath.includes("worldview")) {
                    setWikiTab("worldview");
                  } else {
                    setWikiTab("focus");
                  }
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
              <ProgressPage
                onNavigateOnboarding={() => navigate("onboarding")}
                onNavigateReading={() => navigate("reading")}
              />
            )}
          </>
        )}
      </main>

      <JobsLogsDrawer open={drawerOpen} onClose={() => setDrawerOpen(false)} />
    </div>
  );
}
