import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { apiClient } from "../api/client";

export interface BarSegments {
  donePct: number;
  failedPct: number;
  pctLabel: number;
}

export function computeBarSegments(done: number, failed: number, total: number): BarSegments {
  if (!Number.isFinite(total) || total <= 0) {
    return { donePct: 0, failedPct: 0, pctLabel: 0 };
  }
  const safeDone = Number.isFinite(done) ? Math.max(0, Math.min(total, done)) : 0;
  const safeFailed = Number.isFinite(failed) ? Math.max(0, failed) : 0;
  const donePct = Math.round((safeDone / total) * 1000) / 10;
  const remainingPct = Math.max(0, Math.round((100 - donePct) * 10) / 10);
  const rawFailedPct = Math.round((safeFailed / total) * 1000) / 10;
  const failedPct = Math.min(remainingPct, rawFailedPct);
  const pctLabel = Math.min(100, Math.round(donePct + failedPct));
  return { donePct, failedPct, pctLabel };
}

export interface PipelineStageInfo {
  stage: string;
  label: string;
  mode: string;
  status: string;
  done: number;
  total: number;
  failed: number;
  phase?: string;
}

export interface SourceCrawlProgress {
  done: number;
  failed: number;
  total: number;
  status: string;
  discovering: boolean;
}

export interface PipelineCheckpoint {
  lane: string;
  stage: string;
  item_key: string;
  source_id: string;
  status: string;
  title: string;
  doc_id?: string | null;
  error_msg: string;
  retry_count: number;
  updated_at: string;
}

export interface CompileLlmTelemetry {
  model: string;
  tps: number;
  avg_tps: number;
  run_prompt_tokens: number;
  run_completion_tokens: number;
  run_total_tokens: number;
  run_calls: number;
  history_prompt_tokens: number;
  history_completion_tokens: number;
  history_total_tokens: number;
  history_calls: number;
}

export function formatTokenCount(raw: number | null | undefined): string {
  const n = typeof raw === "number" && Number.isFinite(raw) ? Math.max(0, Math.round(raw)) : 0;
  if (n >= 1_000_000) {
    return `${(n / 1_000_000).toFixed(2)}M`;
  }
  return n.toLocaleString("en-US");
}

export interface PipelineStatusResponse {
  run_id: string | null;
  kind: string;
  status: string;
  auto_resumed: boolean;
  current_stage: string;
  error_msg: string;
  stages: PipelineStageInfo[];
  crawl: {
    done: number;
    total: number;
    failed: number;
    percent: number;
    rss_headlines_indexed: number;
    discovering: string[];
    by_source: Record<string, SourceCrawlProgress>;
  };
  compile: {
    done: number;
    total: number;
    failed: number;
    percent: number;
    running?: boolean;
    me_core_done?: number;
    me_core_total?: number;
    me_core_failed?: number;
    me_core_running?: boolean;
    me_core_phase?: string;
    focus_done?: number;
    focus_total?: number;
    focus_failed?: number;
    focus_running?: boolean;
    rated_done: number;
    rated_total: number;
    rated_failed: number;
    classified_done?: number;
    classified_total?: number;
    classified_failed?: number;
    extracted_done: number;
    extracted_total: number;
    extracted_failed: number;
    topics_done: number;
    topics_total: number;
    topics_failed: number;
    llm?: CompileLlmTelemetry;
  };
  checkpoints: PipelineCheckpoint[];
  failed_items: PipelineCheckpoint[];
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string | null;
}

export type StatusFilter = "all" | "failed" | "active" | "done";
export type LaneFilter = "all" | "import" | "crawl" | "compile" | "draft";

export function filterCheckpoints(
  items: PipelineCheckpoint[],
  statusFilter: StatusFilter,
  laneFilter: LaneFilter,
): PipelineCheckpoint[] {
  return items.filter((cp) => {
    if (laneFilter !== "all" && cp.lane !== laneFilter) {
      return false;
    }
    if (statusFilter === "failed") return cp.status === "failed";
    if (statusFilter === "active") return cp.status === "running" || cp.status === "pending";
    if (statusFilter === "done") return cp.status === "done" || cp.status === "skipped";
    return true;
  });
}

export interface PipelineActionAvailability {
  canResume: boolean;
  canRetryAll: boolean;
}

export function getPipelineActionAvailability(
  status: string | null | undefined,
  failedCount: number,
): PipelineActionAvailability {
  if (!status || status === "idle" || status === "running" || status === "awaiting_media") {
    return { canResume: false, canRetryAll: false };
  }
  const canResume = status !== "completed";
  const canRetryAll =
    failedCount > 0 || status === "completed_with_errors" || status === "failed";
  return { canResume, canRetryAll };
}

const DEFAULT_STAGES: PipelineStageInfo[] = [
  { stage: "import_personal", label: "个人导入", mode: "parallel", status: "pending", done: 0, total: 0, failed: 0 },
  { stage: "draft_me_core", label: "方法论/世界观", mode: "parallel", status: "pending", done: 0, total: 0, failed: 0 },
  { stage: "crawl", label: "媒体抓取", mode: "serial", status: "pending", done: 0, total: 0, failed: 0 },
  { stage: "draft_focus", label: "当前关注", mode: "parallel", status: "pending", done: 0, total: 0, failed: 0 },
  { stage: "compile", label: "Wiki 编译", mode: "parallel", status: "pending", done: 0, total: 0, failed: 0 },
];

const STAGE_ORDINALS = ["①", "②", "③", "④", "⑤"];

const SOURCE_LABELS: Record<string, string> = {
  rss: "RSS",
  zhihu: "知乎",
  weibo: "微博",
  x: "X",
  youtube: "YouTube",
  hackernews: "Hacker News",
  personal: "个人目录",
};

const STAGE_LABELS: Record<string, string> = {
  import_personal: "个人导入",
  draft_me_core: "方法论/世界观",
  crawl_list: "列表发现",
  crawl_item: "条目抓取",
  draft_focus: "当前关注",
  rate: "文档评分",
  classify_focus: "关注问题归类",
  extract: "事实抽取",
  compile_topic: "专题编译",
  digest: "今日摘要",
};

const LANE_LABELS: Record<string, string> = {
  import: "导入",
  crawl: "抓取",
  compile: "编译",
  draft: "草案",
};

function runStatusBadge(status: string | undefined, hasRun: boolean): { text: string; tone: string } {
  if (!hasRun || !status || status === "idle") {
    return { text: "无历史任务", tone: "neutral" };
  }
  switch (status) {
    case "running":
      return { text: "运行中", tone: "accent" };
    case "awaiting_media":
      return { text: "等待媒体配置", tone: "warn" };
    case "completed":
      return { text: "已完成", tone: "ok" };
    case "completed_with_errors":
      return { text: "含失败项", tone: "warn" };
    case "failed":
      return { text: "执行失败", tone: "err" };
    case "paused":
      return { text: "已暂停", tone: "warn" };
    default:
      return { text: status, tone: "neutral" };
  }
}

function stageStatusBadge(status: string): { text: string; tone: string } {
  switch (status) {
    case "running":
      return { text: "进行中", tone: "accent" };
    case "done":
    case "skipped":
      return { text: "已完成", tone: "ok" };
    case "failed":
      return { text: "含失败", tone: "err" };
    case "discovering":
      return { text: "发现中", tone: "accent" };
    default:
      return { text: "等待中", tone: "neutral" };
  }
}

function checkpointStatusBadge(status: string): { text: string; tone: string } {
  switch (status) {
    case "done":
      return { text: "已完成", tone: "ok" };
    case "skipped":
      return { text: "已跳过", tone: "ok" };
    case "running":
      return { text: "进行中", tone: "accent" };
    case "pending":
      return { text: "待执行", tone: "neutral" };
    case "failed":
      return { text: "失败", tone: "err" };
    default:
      return { text: status, tone: "neutral" };
  }
}

interface HorizontalBarProps {
  done: number;
  failed: number;
  total: number;
  fillKind?: "ok" | "accent";
  small?: boolean;
  active?: boolean;
  label?: string;
}

function HorizontalBar({
  done,
  failed,
  total,
  fillKind = "ok",
  small = false,
  active = false,
  label,
}: HorizontalBarProps) {
  const { donePct, failedPct } = computeBarSegments(done, failed, total);
  const fillClass = fillKind === "accent" ? "hbar-fill-accent" : "hbar-fill-ok";
  const showRunning = active && donePct + failedPct < 100;
  return (
    <div
      className={`hbar-track${small ? " hbar-track-sm" : ""}`}
      role="progressbar"
      aria-label={label}
      aria-valuenow={done}
      aria-valuemin={0}
      aria-valuemax={Math.max(total, 0)}
    >
      {donePct > 0 && <div className={fillClass} style={{ width: `${donePct}%` }} />}
      {failedPct > 0 && <div className="hbar-fill-err" style={{ width: `${failedPct}%` }} />}
      {showRunning && (
        <div
          className={`hbar-fill-running${fillKind === "accent" ? " hbar-fill-running-accent" : ""}`}
        />
      )}
    </div>
  );
}

interface ProgressPageProps {
  onNavigateOnboarding?: () => void;
  onNavigateReading?: () => void;
}

export function ProgressPage({ onNavigateOnboarding, onNavigateReading }: ProgressPageProps) {
  const [data, setData] = useState<PipelineStatusResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [errorMsg, setErrorMsg] = useState("");
  const [notice, setNotice] = useState("");
  const [busyAction, setBusyAction] = useState<"resume" | "retry_all" | "refresh" | null>(null);
  const [retryingKey, setRetryingKey] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [laneFilter, setLaneFilter] = useState<LaneFilter>("all");
  const [showAllCheckpoints, setShowAllCheckpoints] = useState(false);
  const [sseConnected, setSseConnected] = useState(false);

  const throttleTimerRef = useRef<number | null>(null);
  const lastFetchAtRef = useRef<number>(0);

  const loadStatus = useCallback(async (showSpinner = false) => {
    if (showSpinner) setLoading(true);
    try {
      const resp = await apiClient.get<PipelineStatusResponse>("/api/v1/pipeline/status");
      setData(resp);
      setErrorMsg("");
      lastFetchAtRef.current = Date.now();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      if (showSpinner) setLoading(false);
    }
  }, []);

  const scheduleRefresh = useCallback(() => {
    const elapsed = Date.now() - lastFetchAtRef.current;
    if (elapsed >= 600 && throttleTimerRef.current === null) {
      void loadStatus(false);
      return;
    }
    if (throttleTimerRef.current !== null) return;
    const waitMs = Math.max(250, 600 - elapsed);
    throttleTimerRef.current = window.setTimeout(() => {
      throttleTimerRef.current = null;
      void loadStatus(false);
    }, waitMs);
  }, [loadStatus]);

  useEffect(() => {
    void loadStatus(true);
  }, [loadStatus]);

  useEffect(() => {
    if (typeof EventSource === "undefined") return;
    const streamUrl = apiClient.downloadUrl("/api/v1/jobs/stream");
    const es = new EventSource(streamUrl);

    const handlePayload = (raw: string) => {
      try {
        const parsed = JSON.parse(raw) as {
          event?: string;
          run_id?: string;
          status?: string;
          current_stage?: string;
          stages?: PipelineStageInfo[];
          crawl?: PipelineStatusResponse["crawl"];
          compile?: PipelineStatusResponse["compile"];
        };
        if (parsed.event === "connected") {
          setSseConnected(true);
          return;
        }
        if (
          parsed.event === "pipeline_progress" ||
          parsed.event === "pipeline_stage" ||
          parsed.event === "pipeline_checkpoint"
        ) {
          if (parsed.event === "pipeline_progress" && parsed.crawl && parsed.compile) {
            setData((prev) => {
              if (!prev || (prev.run_id && parsed.run_id && prev.run_id !== parsed.run_id)) {
                return prev;
              }
              return {
                ...prev,
                status: parsed.status ?? prev.status,
                current_stage: parsed.current_stage ?? prev.current_stage,
                stages: parsed.stages ?? prev.stages,
                crawl: parsed.crawl ?? prev.crawl,
                compile: parsed.compile ?? prev.compile,
              };
            });
          }
          scheduleRefresh();
        }
      } catch {
        // Ignore malformed SSE payload
      }
    };

    es.onopen = () => setSseConnected(true);
    es.onerror = () => setSseConnected(false);
    es.onmessage = (ev) => handlePayload(ev.data);
    for (const evName of ["pipeline_progress", "pipeline_stage", "pipeline_checkpoint"]) {
      es.addEventListener(evName, (ev) => {
        if (ev instanceof MessageEvent) handlePayload(ev.data);
      });
    }

    return () => {
      es.close();
      if (throttleTimerRef.current !== null) {
        window.clearTimeout(throttleTimerRef.current);
        throttleTimerRef.current = null;
      }
    };
  }, [scheduleRefresh]);

  useEffect(() => {
    if (data?.status !== "running") return;
    const timer = window.setInterval(() => {
      void loadStatus(false);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [data?.status, loadStatus]);

  async function handleResume(retryFailed: boolean) {
    if (!data?.run_id) return;
    setBusyAction(retryFailed ? "retry_all" : "resume");
    setNotice("");
    setErrorMsg("");
    try {
      await apiClient.post("/api/v1/pipeline/resume", {
        run_id: data.run_id,
        retry_failed: retryFailed,
      });
      setNotice(retryFailed ? "已触发重试全部失败检查点。" : "已触发从断点恢复流水线。");
      await loadStatus(false);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleManualRefresh() {
    setBusyAction("refresh");
    try {
      await loadStatus(false);
    } finally {
      setBusyAction(null);
    }
  }

  async function handleRetryCheckpoint(cp: PipelineCheckpoint) {
    if (!data?.run_id) return;
    const key = `${cp.stage}::${cp.item_key}`;
    setRetryingKey(key);
    setNotice("");
    setErrorMsg("");
    try {
      await apiClient.post("/api/v1/pipeline/checkpoints/retry", {
        run_id: data.run_id,
        stage: cp.stage,
        item_key: cp.item_key,
      });
      setNotice(`已重试检查点：${cp.title || cp.item_key}`);
      await loadStatus(false);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setRetryingKey(null);
    }
  }

  const hasRun = Boolean(data?.run_id);
  const topBadge = runStatusBadge(data?.status, hasRun);
  const stagesToRender = data?.stages && data.stages.length > 0 ? data.stages : DEFAULT_STAGES;

  const crawlDone = data?.crawl.done ?? 0;
  const crawlFailed = data?.crawl.failed ?? 0;
  const crawlTotal = data?.crawl.total ?? 0;
  const crawlSeg = computeBarSegments(crawlDone, crawlFailed, crawlTotal);
  const sourceEntries = Object.entries(data?.crawl.by_source ?? {});

  const compileDone = data?.compile.done ?? 0;
  const compileFailed = data?.compile.failed ?? 0;
  const compileTotal = data?.compile.total ?? 0;
  const compileSeg = computeBarSegments(compileDone, compileFailed, compileTotal);
  const compileRunning = Boolean(data?.compile.running);
  const meCoreDone = data?.compile.me_core_done ?? 0;
  const meCoreFailed = data?.compile.me_core_failed ?? 0;
  const meCoreTotal = data?.compile.me_core_total ?? 0;
  const meCoreRunning = Boolean(data?.compile.me_core_running);
  const meCorePhase = data?.compile.me_core_phase ?? "";
  const focusDone = data?.compile.focus_done ?? 0;
  const focusFailed = data?.compile.focus_failed ?? 0;
  const focusTotal = data?.compile.focus_total ?? 0;
  const focusRunning = Boolean(data?.compile.focus_running);
  const llmTelemetry = data?.compile.llm;
  const crawlActive = Boolean(
    data?.status === "running" &&
      (data.crawl.discovering.length > 0 ||
        Object.values(data.crawl.by_source).some((s) => s.status === "running" || s.discovering)),
  );

  const allCheckpoints = data?.checkpoints ?? [];
  const filteredCheckpoints = useMemo(
    () => filterCheckpoints(allCheckpoints, statusFilter, laneFilter),
    [allCheckpoints, statusFilter, laneFilter],
  );
  const visibleCheckpoints = showAllCheckpoints
    ? filteredCheckpoints
    : filteredCheckpoints.slice(0, 100);

  const failedTotalCount = data?.failed_items.length ?? 0;
  const actionAvail = getPipelineActionAvailability(hasRun ? data?.status : "idle", failedTotalCount);
  const canResume = actionAvail.canResume && busyAction === null;
  const canRetryAll = actionAvail.canRetryAll && busyAction === null;

  return (
    <div className="workspace">
      <div className="progress-header-strip">
        <div className="progress-meta-group">
          <h1 className="page-title" style={{ margin: 0 }}>
            运行进度
          </h1>
          <span className="badge-pill" data-tone={topBadge.tone}>
            {topBadge.text}
          </span>
          {data?.auto_resumed && (
            <span className="badge-pill" data-tone="accent">
              已从断点自动恢复
            </span>
          )}
          <span className="badge-pill tabular">Run ID：{data?.run_id ?? "—"}</span>
          <span className="badge-pill" data-tone={sseConnected ? "ok" : "neutral"}>
            {sseConnected ? "SSE 实时连接" : "轮询同步"}
          </span>
        </div>

        <div className="progress-actions">
          <button
            type="button"
            className="btn-primary"
            disabled={!canResume}
            onClick={() => void handleResume(false)}
          >
            {busyAction === "resume" ? "恢复中…" : "从断点恢复"}
          </button>
          <button
            type="button"
            className="btn-subtle"
            disabled={!canRetryAll}
            onClick={() => void handleResume(true)}
          >
            {busyAction === "retry_all" ? "重试中…" : `重试全部失败项${failedTotalCount > 0 ? ` (${failedTotalCount})` : ""}`}
          </button>
          <button
            type="button"
            className="btn-subtle"
            disabled={busyAction !== null}
            onClick={() => void handleManualRefresh()}
          >
            {busyAction === "refresh" ? "刷新中…" : "刷新"}
          </button>
        </div>
      </div>

      {notice && <div className="notice-banner" data-tone="ok">{notice}</div>}
      {errorMsg && <div className="notice-banner" data-tone="err">{errorMsg}</div>}
      {data?.error_msg && <div className="notice-banner" data-tone="err">流水线异常：{data.error_msg}</div>}

      {!loading && !hasRun && (
        <div className="surface" style={{ marginBottom: "18px" }}>
          <p className="prose">
            尚无运行中的双泳道流水线记录。请先前往「导入与引导」导入个人文档、OPML 或社媒订阅源并启动抓取与编译。
          </p>
          <div style={{ display: "flex", gap: "10px", flexWrap: "wrap" }}>
            {onNavigateOnboarding && (
              <button type="button" className="btn-primary" onClick={onNavigateOnboarding}>
                前往导入与引导
              </button>
            )}
            {onNavigateReading && (
              <button type="button" className="btn-subtle" onClick={onNavigateReading}>
                前往今日阅读
              </button>
            )}
          </div>
        </div>
      )}

      {hasRun && data?.status === "awaiting_media" && (
        <div className="notice-banner" data-tone="warn">
          <span>个人文档导入与方法论/世界观归纳已完成，等待媒体抓取配置。</span>
          {onNavigateOnboarding && (
            <button
              type="button"
              className="link-action"
              style={{ marginLeft: "8px" }}
              onClick={onNavigateOnboarding}
            >
              前往「导入与引导」启动媒体抓取
            </button>
          )}
        </div>
      )}

      {/* 5-Stage Pipeline Strip */}
      <section className="stage-strip" aria-label="五阶段流水线状态">
        {stagesToRender.map((st, idx) => {
          const badge = stageStatusBadge(st.status);
          const ordinal = STAGE_ORDINALS[idx] ?? `${idx + 1}.`;
          return (
            <div key={st.stage} className="stage-node" data-status={st.status}>
              <div className="stage-node-head">
                <span className="stage-node-title">
                  {ordinal} {st.label}
                </span>
                <span className="badge-pill" data-tone={badge.tone}>
                  {badge.text}
                </span>
              </div>
              <div className="stage-node-foot tabular">
                <span>{st.mode === "serial" ? "串行限速" : "4 路并行"}</span>
                <span>
                  {st.done} / {st.total}
                  {st.failed > 0 ? ` · 失败 ${st.failed}` : ""}
                </span>
              </div>
              {st.status === "running" && st.phase && (
                <div className="stage-node-phase" title={st.phase}>
                  {st.phase}
                </div>
              )}
            </div>
          );
        })}
      </section>

      {/* Dual Horizontal Bar Progress Meters */}
      <section className="progress-bars-grid" aria-label="抓取与编译双柱状进度条">
        {/* Crawl Bar Card */}
        <div className="surface meter-card">
          <div className="meter-head">
            <div>
              <h2 className="section-heading" style={{ margin: "0 0 2px" }}>
                抓取进度（Crawl · 串行限速）
              </h2>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "center" }}>
                <span className="badge-pill tabular" data-tone="accent">
                  已索引 {data?.crawl.rss_headlines_indexed ?? 0} 条 RSS 标题 · 不自动入库
                </span>
                {data && data.crawl.discovering.length > 0 && (
                  <span className="badge-pill" data-tone="warn">
                    发现列表中：{data.crawl.discovering.map((s) => SOURCE_LABELS[s] ?? s).join("、")}
                  </span>
                )}
              </div>
            </div>
            <div className="meter-summary tabular">
              {crawlDone} / {crawlTotal} ({crawlSeg.pctLabel}%)
              {crawlFailed > 0 && <span className="status-err"> · 失败 {crawlFailed}</span>}
            </div>
          </div>

          <HorizontalBar
            done={crawlDone}
            failed={crawlFailed}
            total={crawlTotal}
            fillKind="accent"
            active={crawlActive}
            label="抓取总进度"
          />

          <div className="mini-bars-list">
            {sourceEntries.length === 0 ? (
              <div style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                暂无渠道抓取明细。
              </div>
            ) : (
              sourceEntries.map(([srcId, src]) => {
                const srcBadge = stageStatusBadge(src.discovering ? "discovering" : src.status);
                return (
                  <div key={srcId} className="mini-bar-row">
                    <span className="mini-bar-label" title={srcId}>
                      {SOURCE_LABELS[srcId] ?? srcId}
                    </span>
                    <HorizontalBar
                      done={src.done}
                      failed={src.failed}
                      total={src.total}
                      fillKind="accent"
                      small
                      label={`${SOURCE_LABELS[srcId] ?? srcId} 抓取进度`}
                    />
                    <span className="mini-bar-count tabular">
                      {src.discovering ? srcBadge.text : `${src.done}/${src.total}`}
                      {src.failed > 0 ? ` (!${src.failed})` : ""}
                    </span>
                  </div>
                );
              })
            )}
          </div>
        </div>

        {/* Compile Bar Card */}
        <div className="surface meter-card">
          <div className="meter-head">
            <div>
              <h2 className="section-heading" style={{ margin: "0 0 2px" }}>
                编译进度（Compile · 4 路并行）
              </h2>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "8px", alignItems: "center" }}>
                <span style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                  个人方法论/世界观归纳、外部材料评分、事实抽取与专题 Wiki 增量编译
                </span>
                {meCoreRunning && meCorePhase && (
                  <span className="badge-pill" data-tone="accent">
                    方法论/世界观：{meCorePhase}
                  </span>
                )}
              </div>
            </div>
            <div className="meter-summary tabular">
              {compileDone} / {compileTotal} ({compileSeg.pctLabel}%)
              {compileFailed > 0 && <span className="status-err"> · 失败 {compileFailed}</span>}
            </div>
          </div>

          <HorizontalBar
            done={compileDone}
            failed={compileFailed}
            total={compileTotal}
            fillKind="ok"
            active={compileRunning}
            label="编译总进度"
          />

          <div className="llm-telemetry-grid tabular" aria-label="模型与 Token 实时统计">
            <div className="llm-metric-card">
              <span className="llm-metric-label">当前模型</span>
              <span className="llm-metric-value" title={llmTelemetry?.model || "—"}>
                {llmTelemetry?.model || "—"}
              </span>
            </div>
            <div className="llm-metric-card">
              <span className="llm-metric-label">实时速度 (TPS)</span>
              <span
                className="llm-metric-value"
                title={
                  llmTelemetry && llmTelemetry.avg_tps > 0
                    ? `本次平均 ${llmTelemetry.avg_tps.toFixed(1)} tok/s`
                    : undefined
                }
              >
                {llmTelemetry && llmTelemetry.tps > 0 ? `${llmTelemetry.tps.toFixed(1)} tok/s` : "—"}
              </span>
            </div>
            <div className="llm-metric-card">
              <span className="llm-metric-label">本次编译消耗</span>
              <span
                className="llm-metric-value"
                title={`输入 ${(llmTelemetry?.run_prompt_tokens ?? 0).toLocaleString("en-US")} / 输出 ${(llmTelemetry?.run_completion_tokens ?? 0).toLocaleString("en-US")} tokens`}
              >
                {formatTokenCount(llmTelemetry?.run_total_tokens)} tokens
              </span>
              {(llmTelemetry?.run_total_tokens ?? 0) > 0 && (
                <span className="llm-metric-sub">
                  入 {formatTokenCount(llmTelemetry?.run_prompt_tokens)} / 出 {formatTokenCount(llmTelemetry?.run_completion_tokens)}
                </span>
              )}
            </div>
            <div className="llm-metric-card">
              <span className="llm-metric-label">历史总计消耗</span>
              <span
                className="llm-metric-value"
                title={`累计 ${llmTelemetry?.history_calls ?? 0} 次调用 · 总计 ${(llmTelemetry?.history_total_tokens ?? 0).toLocaleString("en-US")} tokens`}
              >
                {formatTokenCount(llmTelemetry?.history_total_tokens)} tokens
              </span>
              {(llmTelemetry?.history_calls ?? 0) > 0 && (
                <span className="llm-metric-sub">累计 {llmTelemetry?.history_calls} 次调用</span>
              )}
            </div>
          </div>

          <div className="mini-bars-list">
            <div className="mini-bar-row">
              <span className="mini-bar-label">方法论 / 世界观</span>
              <HorizontalBar
                done={meCoreDone}
                failed={meCoreFailed}
                total={meCoreTotal}
                fillKind="ok"
                small
                active={meCoreRunning}
                label="方法论与世界观编译进度"
              />
              <span className="mini-bar-count tabular">
                {meCoreDone}/{meCoreTotal}
                {meCoreFailed > 0 ? ` (!${meCoreFailed})` : ""}
              </span>
            </div>

            <div className="mini-bar-row">
              <span className="mini-bar-label">当前关注归纳</span>
              <HorizontalBar
                done={focusDone}
                failed={focusFailed}
                total={focusTotal}
                fillKind="ok"
                small
                active={focusRunning}
                label="当前关注归纳进度"
              />
              <span className="mini-bar-count tabular">
                {focusDone}/{focusTotal}
                {focusFailed > 0 ? ` (!${focusFailed})` : ""}
              </span>
            </div>

            <div className="mini-bar-row">
              <span className="mini-bar-label">文档评分</span>
              <HorizontalBar
                done={data?.compile.rated_done ?? 0}
                failed={data?.compile.rated_failed ?? 0}
                total={data?.compile.rated_total ?? 0}
                fillKind="ok"
                small
                label="文档评分进度"
              />
              <span className="mini-bar-count tabular">
                {data?.compile.rated_done ?? 0}/{data?.compile.rated_total ?? 0}
                {(data?.compile.rated_failed ?? 0) > 0 ? ` (!${data?.compile.rated_failed})` : ""}
              </span>
            </div>

            <div className="mini-bar-row">
              <span className="mini-bar-label">关注问题归类</span>
              <HorizontalBar
                done={data?.compile.classified_done ?? 0}
                failed={data?.compile.classified_failed ?? 0}
                total={data?.compile.classified_total ?? 0}
                fillKind="ok"
                small
                label="关注问题归类进度"
              />
              <span className="mini-bar-count tabular">
                {data?.compile.classified_done ?? 0}/{data?.compile.classified_total ?? 0}
                {(data?.compile.classified_failed ?? 0) > 0 ? ` (!${data?.compile.classified_failed})` : ""}
              </span>
            </div>

            {(data?.compile.extracted_total ?? 0) > 0 && (
              <div className="mini-bar-row">
                <span className="mini-bar-label">事实抽取</span>
                <HorizontalBar
                  done={data?.compile.extracted_done ?? 0}
                  failed={data?.compile.extracted_failed ?? 0}
                  total={data?.compile.extracted_total ?? 0}
                  fillKind="ok"
                  small
                  label="事实抽取进度"
                />
                <span className="mini-bar-count tabular">
                  {data?.compile.extracted_done ?? 0}/{data?.compile.extracted_total ?? 0}
                  {(data?.compile.extracted_failed ?? 0) > 0 ? ` (!${data?.compile.extracted_failed})` : ""}
                </span>
              </div>
            )}

            {(data?.compile.topics_total ?? 0) > 0 && (
              <div className="mini-bar-row">
                <span className="mini-bar-label">专题 Wiki 编译</span>
                <HorizontalBar
                  done={data?.compile.topics_done ?? 0}
                  failed={data?.compile.topics_failed ?? 0}
                  total={data?.compile.topics_total ?? 0}
                  fillKind="ok"
                  small
                  label="专题 Wiki 编译进度"
                />
                <span className="mini-bar-count tabular">
                  {data?.compile.topics_done ?? 0}/{data?.compile.topics_total ?? 0}
                  {(data?.compile.topics_failed ?? 0) > 0 ? ` (!${data?.compile.topics_failed})` : ""}
                </span>
              </div>
            )}
          </div>
        </div>
      </section>

      {/* Checkpoint Ledger */}
      <section className="surface" aria-label="检查点账本">
        <div className="ledger-toolbar">
          <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" }}>
            <h2 className="section-heading" style={{ margin: 0 }}>
              检查点账本
            </h2>
            <span className="badge-pill tabular">
              共 {filteredCheckpoints.length} / {allCheckpoints.length} 项
            </span>
          </div>

          <div style={{ display: "flex", flexWrap: "wrap", gap: "12px", alignItems: "center" }}>
            <div className="filter-chips" role="group" aria-label="按状态筛选">
              {(
                [
                  ["all", "全部"],
                  ["failed", "失败"],
                  ["active", "进行中"],
                  ["done", "已完成"],
                ] as const
              ).map(([val, label]) => (
                <button
                  key={val}
                  type="button"
                  className="filter-chip"
                  aria-pressed={statusFilter === val}
                  onClick={() => setStatusFilter(val)}
                >
                  {label}
                </button>
              ))}
            </div>

            <div className="filter-chips" role="group" aria-label="按泳道筛选">
              {(
                [
                  ["all", "全部"],
                  ["import", "导入"],
                  ["crawl", "抓取"],
                  ["compile", "编译"],
                  ["draft", "草案"],
                ] as const
              ).map(([val, label]) => (
                <button
                  key={val}
                  type="button"
                  className="filter-chip"
                  aria-pressed={laneFilter === val}
                  onClick={() => setLaneFilter(val)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        </div>

        {filteredCheckpoints.length === 0 ? (
          <p className="prose" style={{ marginBottom: 0 }}>
            {loading ? "正在加载检查点…" : "当前筛选条件下无检查点记录。"}
          </p>
        ) : (
          <>
            <div className="checkpoint-table-wrap">
              <table className="checkpoint-table">
                <thead>
                  <tr>
                    <th>条目</th>
                    <th>来源</th>
                    <th>泳道 / 阶段</th>
                    <th>状态</th>
                    <th>重试</th>
                    <th>错误摘要</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {visibleCheckpoints.map((cp) => {
                    const rowKey = `${cp.stage}::${cp.item_key}`;
                    const stBadge = checkpointStatusBadge(cp.status);
                    const isRetrying = retryingKey === rowKey;
                    return (
                      <tr key={rowKey}>
                        <td>
                          <div style={{ fontWeight: 600 }}>{cp.title || cp.item_key}</div>
                          {cp.title && cp.title !== cp.item_key && (
                            <div style={{ color: "var(--ink-muted)", fontSize: "var(--text-sm)" }}>
                              {cp.item_key}
                            </div>
                          )}
                        </td>
                        <td>{SOURCE_LABELS[cp.source_id] ?? (cp.source_id || "—")}</td>
                        <td>
                          <span>{LANE_LABELS[cp.lane] ?? cp.lane}</span>
                          <span style={{ color: "var(--ink-muted)" }}>
                            {" / "}
                            {STAGE_LABELS[cp.stage] ?? cp.stage}
                          </span>
                        </td>
                        <td>
                          <span className="badge-pill" data-tone={stBadge.tone}>
                            {stBadge.text}
                          </span>
                        </td>
                        <td className="tabular">{cp.retry_count}</td>
                        <td className="checkpoint-err">{cp.error_msg || "—"}</td>
                        <td>
                          {cp.status === "failed" ? (
                            <button
                              type="button"
                              className="btn-subtle"
                              disabled={isRetrying || busyAction !== null}
                              onClick={() => void handleRetryCheckpoint(cp)}
                            >
                              {isRetrying ? "重试中…" : "重试"}
                            </button>
                          ) : (
                            <span style={{ color: "var(--ink-muted)" }}>—</span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {filteredCheckpoints.length > 100 && (
              <div style={{ marginTop: "10px", display: "flex", justifyContent: "flex-end" }}>
                <button
                  type="button"
                  className="btn-subtle"
                  onClick={() => setShowAllCheckpoints((prev) => !prev)}
                >
                  {showAllCheckpoints
                    ? "收起为前 100 条"
                    : `显示全部 ${filteredCheckpoints.length} 条`}
                </button>
              </div>
            )}
          </>
        )}
      </section>
    </div>
  );
}
