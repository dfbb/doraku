import { useEffect, useRef, useState } from "react";
import { apiClient } from "../api/client";
import { MarkdownView, resolveSafeHref } from "../components/MarkdownView";

interface FeedItem {
  doc_id: string;
  title: string;
  source_type: string;
  channel?: string;
  canonical_url?: string;
  author: string;
  published_at: string | null;
  topic: string;
  why_read_today: string;
  display_score: number;
  stance: string;
  evidence_cluster_id: string | null;
  related_docs?: Array<{
    doc_id: string;
    title: string;
    display_score: number;
    stance: string;
  }>;
}

interface FeedResponse {
  date: string;
  items: FeedItem[];
  sidebar: {
    pending_proposals: number;
    due_predictions: number;
    degraded_sources: Array<{ id: string; name: string; last_error: string }>;
  };
}

interface DocumentDetail {
  id: string;
  title: string;
  author: string;
  source_type: string;
  channel?: string;
  canonical_url?: string;
  published_at?: string | null;
  body: string;
  related_topics?: Array<{ rel_path: string; title: string }>;
  blocks: Array<{
    block_id: string;
    speaker_role: string | null;
    speaker_name: string | null;
    timestamp: string | null;
    snippet: string;
    text?: string;
  }>;
}

interface DuePrediction {
  id: string;
  title: string;
  statement: string;
  deadline: string;
  confidence: number;
}

interface TodayReadingPageProps {
  initialDocId?: string | null;
  initialAnchor?: string | null;
  onStartDiscuss: (docId: string, title: string) => void;
  onNavigateWikiProposals: () => void;
  onOpenWikiPage?: (relPath: string) => void;
}

interface RssSourceOption {
  id: string;
  name: string;
  entry_count: number;
}

interface RssEntryItem {
  id: string;
  source_id: string;
  source_name: string;
  external_id: string;
  title: string;
  url: string;
  canonical_url: string;
  author: string;
  published_at: string | null;
  summary: string;
  ingested_doc_id: string | null;
  status: string;
  discovered_at: string;
  updated_at: string;
}

interface RssEntriesResponse {
  total: number;
  limit: number;
  offset: number;
  items: RssEntryItem[];
}

type ReadingSubTab = "feed" | "rss";

export const RSS_PAGE_SIZE = 100;
export const RSS_SUMMARY_MAX_CHARS = 300;

export function truncateRssSummary(raw: string, maxChars = RSS_SUMMARY_MAX_CHARS): string {
  const cleaned = (raw || "")
    .replace(/<[^>]+>/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!cleaned) return "";
  const chars = Array.from(cleaned);
  if (chars.length <= maxChars) return cleaned;
  return `${chars.slice(0, maxChars).join("").trimEnd()}…`;
}

export function mergeRssEntriesPage<T extends { id: string }>(
  prev: T[],
  incoming: T[],
  append: boolean,
): T[] {
  if (!append) return incoming;
  const seen = new Set(prev.map((it) => it.id));
  return [...prev, ...incoming.filter((it) => !seen.has(it.id))];
}

const STANCES = [
  ["unmarked", "未表态"],
  ["agree", "赞同"],
  ["disagree", "反对"],
  ["nuanced", "有条件"],
] as const;

export function TodayReadingPage({
  initialDocId,
  initialAnchor,
  onStartDiscuss,
  onNavigateWikiProposals,
  onOpenWikiPage,
}: TodayReadingPageProps) {
  const [feed, setFeed] = useState<FeedResponse | null>(null);
  const [duePredictions, setDuePredictions] = useState<DuePrediction[]>([]);
  const [activeDoc, setActiveDoc] = useState<DocumentDetail | null>(null);
  const [highlightAnchor, setHighlightAnchor] = useState<string>(initialAnchor ?? "");
  const [reviewingPredId, setReviewingPredId] = useState<string | null>(null);
  const [reviewOutcome, setReviewOutcome] = useState("verified");
  const [reviewActual, setReviewActual] = useState("");
  const [reviewAnalysis, setReviewAnalysis] = useState("");
  const [notice, setNotice] = useState("");
  const [subTab, setSubTab] = useState<ReadingSubTab>("feed");
  const [rssSources, setRssSources] = useState<RssSourceOption[]>([]);
  const [rssEntries, setRssEntries] = useState<RssEntryItem[]>([]);
  const [rssFilteredTotal, setRssFilteredTotal] = useState(0);
  const [rssAllTotal, setRssAllTotal] = useState(0);
  const [rssSourceFilter, setRssSourceFilter] = useState("");
  const [rssQuery, setRssQuery] = useState("");
  const [rssLoading, setRssLoading] = useState(false);
  const [rssLoadingMore, setRssLoadingMore] = useState(false);
  const [rssError, setRssError] = useState("");
  const [ingestingEntryIds, setIngestingEntryIds] = useState<Set<string>>(() => new Set());
  const rssFilterInitRef = useRef(true);
  const rssRequestSeqRef = useRef(0);

  async function loadFeed() {
    const [f, preds] = await Promise.all([
      apiClient.get<FeedResponse>("/api/v1/feed/today"),
      apiClient.get<DuePrediction[]>("/api/v1/predictions/due"),
    ]);
    setFeed(f);
    setDuePredictions(preds);
  }

  async function loadRssSources() {
    try {
      const resp = await apiClient.get<{ total: number; items: RssSourceOption[] }>(
        "/api/v1/onboarding/rss-sources",
      );
      setRssSources(resp.items ?? []);
    } catch {
      // Non-fatal if rss-sources list fails
    }
  }

  async function loadRssEntries(
    sourceId = rssSourceFilter,
    queryText = rssQuery,
    options?: { offset?: number; append?: boolean },
  ) {
    const append = Boolean(options?.append);
    const offset = options?.offset ?? (append ? rssEntries.length : 0);
    const seq = ++rssRequestSeqRef.current;
    if (append) {
      setRssLoadingMore(true);
    } else {
      setRssLoading(true);
    }
    setRssError("");
    try {
      const params = new URLSearchParams({
        limit: String(RSS_PAGE_SIZE),
        offset: String(offset),
      });
      if (sourceId.trim()) params.set("source_id", sourceId.trim());
      if (queryText.trim()) params.set("q", queryText.trim());
      const resp = await apiClient.get<RssEntriesResponse>(`/api/v1/rss/entries?${params.toString()}`);
      if (seq !== rssRequestSeqRef.current) return;
      const incoming = resp.items ?? [];
      setRssEntries((prev) => mergeRssEntriesPage(prev, incoming, append));
      setRssFilteredTotal(resp.total ?? 0);
      if (!sourceId.trim() && !queryText.trim()) {
        setRssAllTotal(resp.total ?? 0);
      }
    } catch (err) {
      if (seq !== rssRequestSeqRef.current) return;
      setRssError(err instanceof Error ? err.message : String(err));
    } finally {
      if (seq === rssRequestSeqRef.current) {
        setRssLoading(false);
        setRssLoadingMore(false);
      }
    }
  }

  async function openDoc(docId: string, anchor = "") {
    const detail = await apiClient.get<DocumentDetail>(`/api/v1/documents/${docId}`);
    setActiveDoc(detail);
    setHighlightAnchor(anchor);
  }

  useEffect(() => {
    void loadFeed();
    void loadRssSources();
    void loadRssEntries("", "");
  }, []);

  useEffect(() => {
    if (rssFilterInitRef.current) {
      rssFilterInitRef.current = false;
      return;
    }
    const timer = window.setTimeout(() => {
      void loadRssEntries(rssSourceFilter, rssQuery, { offset: 0, append: false });
    }, 200);
    return () => window.clearTimeout(timer);
  }, [rssSourceFilter, rssQuery]);

  useEffect(() => {
    if (initialDocId) {
      void openDoc(initialDocId, initialAnchor ?? "");
    }
  }, [initialDocId, initialAnchor]);

  async function handleRate(docId: string, score: number) {
    await apiClient.patch(`/api/v1/documents/${docId}/rating`, { score });
    setFeed((prev) =>
      prev
        ? {
            ...prev,
            items: prev.items.map((it) => (it.doc_id === docId ? { ...it, display_score: score } : it)),
          }
        : prev,
    );
  }

  async function handleStance(docId: string, stance: string) {
    await apiClient.patch(`/api/v1/documents/${docId}/stance`, { stance });
    setFeed((prev) =>
      prev
        ? {
            ...prev,
            items: prev.items.map((it) => (it.doc_id === docId ? { ...it, stance } : it)),
          }
        : prev,
    );
  }

  async function handleLessLikeThis(item: FeedItem) {
    await apiClient.post("/api/v1/feed/feedback", {
      doc_id: item.doc_id,
      topic_key: item.topic,
      feedback_type: "less_like_this",
    });
    setNotice(`已记录负反馈：后续减少「${item.topic}」类推荐`);
  }

  async function handleRefresh() {
    const res = await apiClient.post<{ job_id: string }>("/api/v1/feed/refresh");
    setNotice(`已触发今日推荐刷新任务（${res.job_id}）`);
  }

  async function handleReadRssOriginal(entry: RssEntryItem) {
    const alreadyIngested = entry.status === "ingested" && Boolean(entry.ingested_doc_id);
    if (alreadyIngested || ingestingEntryIds.has(entry.id)) {
      return;
    }
    setIngestingEntryIds((prev) => {
      const next = new Set(prev);
      next.add(entry.id);
      return next;
    });
    setRssError("");
    try {
      const detail = await apiClient.post<DocumentDetail>(
        `/api/v1/rss/entries/${encodeURIComponent(entry.id)}/open`,
      );
      setRssEntries((prev) =>
        prev.map((it) =>
          it.id === entry.id ? { ...it, status: "ingested", ingested_doc_id: detail.id } : it,
        ),
      );
      setNotice(`已在后台抓取并入库：《${detail.title}》`);
      void loadFeed();
    } catch (err) {
      setRssError(err instanceof Error ? err.message : String(err));
    } finally {
      setIngestingEntryIds((prev) => {
        const next = new Set(prev);
        next.delete(entry.id);
        return next;
      });
    }
  }

  async function handleSubmitPredictionReview(predId: string) {
    await apiClient.post(`/api/v1/predictions/${predId}/review`, {
      outcome: reviewOutcome,
      actual_result: reviewActual,
      analysis: reviewAnalysis,
    });
    setReviewingPredId(null);
    setReviewActual("");
    setReviewAnalysis("");
    setNotice("预测复盘已归档至个人档案。");
    void loadFeed();
  }

  const distinctSourceOptions = rssSources.length > 0
    ? rssSources.map((s) => ({ id: s.id, label: `${s.name} (${s.entry_count})` }))
    : Array.from(
        new Map(
          rssEntries.map((e) => [e.source_id, e.source_name || e.source_id]),
        ).entries(),
      ).map(([id, name]) => ({ id, label: name }));

  return (
    <div className="workspace">
      <div
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          flexWrap: "wrap",
          gap: "12px",
          marginBottom: "16px",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: "16px" }}>
          <h1 className="page-title" style={{ margin: 0 }}>
            今日阅读
          </h1>
          <div className="segmented" role="tablist" aria-label="阅读视图切换">
            <button
              type="button"
              role="tab"
              aria-selected={subTab === "feed"}
              aria-pressed={subTab === "feed"}
              onClick={() => {
                setSubTab("feed");
                setActiveDoc(null);
              }}
            >
              已入库推荐
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={subTab === "rss"}
              aria-pressed={subTab === "rss"}
              onClick={() => {
                setSubTab("rss");
                setActiveDoc(null);
              }}
            >
              RSS 标题流 ({rssAllTotal})
            </button>
          </div>
        </div>
        <button type="button" className="btn-primary" onClick={() => void handleRefresh()}>
          刷新今日推荐
        </button>
      </div>

      {notice && <p style={{ color: "var(--accent)", margin: "0 0 14px" }}>{notice}</p>}

      <div className="split-2col">
        <div className="surface">
          {activeDoc ? (
            <div>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "12px" }}>
                <h2 className="section-heading" style={{ margin: 0 }}>
                  {activeDoc.title}
                </h2>
                <button type="button" className="btn-subtle" onClick={() => setActiveDoc(null)}>
                  {subTab === "rss" ? "返回 RSS 标题流" : "返回推荐列表"}
                </button>
              </div>
              <div className="meta-line">
                <span>文档 ID：{activeDoc.id}</span>
                <span>来源：{activeDoc.channel || activeDoc.source_type}</span>
                {activeDoc.author && <span>作者：{activeDoc.author}</span>}
                {activeDoc.published_at && <span>{activeDoc.published_at.slice(0, 10)}</span>}
                {activeDoc.canonical_url && resolveSafeHref(activeDoc.canonical_url) && (
                  <a
                    href={resolveSafeHref(activeDoc.canonical_url) ?? undefined}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="link-action"
                  >
                    查看原文
                  </a>
                )}
              </div>
              {activeDoc.related_topics && activeDoc.related_topics.length > 0 && (
                <div style={{ display: "flex", flexWrap: "wrap", gap: "8px", marginBottom: "10px", fontSize: "var(--text-sm)" }}>
                  <span style={{ color: "var(--ink-muted)" }}>关联专题：</span>
                  {activeDoc.related_topics.map((tp) => (
                    <button
                      key={tp.rel_path}
                      type="button"
                      className="link-action"
                      onClick={() => onOpenWikiPage?.(tp.rel_path)}
                    >
                      {tp.title}
                    </button>
                  ))}
                </div>
              )}
              <div style={{ borderTop: "1px solid var(--border-hairline)", paddingTop: "12px" }}>
                {activeDoc.blocks.length === 0 ? (
                  <MarkdownView content={activeDoc.body} />
                ) : (
                  activeDoc.blocks.map((blk) => {
                    const matched =
                      highlightAnchor === blk.block_id ||
                      (highlightAnchor.startsWith("t=") && blk.timestamp === highlightAnchor.slice(2));
                    return (
                      <div key={blk.block_id} className="anchor-block" data-highlighted={matched}>
                        <div className="meta-line tabular" style={{ marginBottom: "2px" }}>
                          <span>#{blk.block_id}</span>
                          {blk.speaker_name && (
                            <span>
                              {blk.speaker_name}（{blk.speaker_role}）
                            </span>
                          )}
                          {blk.timestamp && <span>{blk.timestamp}</span>}
                        </div>
                        <MarkdownView content={blk.text || blk.snippet} />
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          ) : subTab === "rss" ? (
            <div>
              <div className="rss-toolbar">
                <select
                  className="select"
                  aria-label="按 RSS 源筛选"
                  value={rssSourceFilter}
                  onChange={(e) => setRssSourceFilter(e.target.value)}
                >
                  <option value="">全部 RSS 源</option>
                  {distinctSourceOptions.map((src) => (
                    <option key={src.id} value={src.id}>
                      {src.label}
                    </option>
                  ))}
                </select>
                <input
                  className="input"
                  aria-label="搜索 RSS 标题或摘要"
                  placeholder="搜索 RSS 标题、摘要或作者…"
                  value={rssQuery}
                  onChange={(e) => setRssQuery(e.target.value)}
                />
                <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                  <span className="badge-pill tabular">
                    {rssLoading ? "加载中…" : `共 ${rssFilteredTotal} 条`}
                  </span>
                  <button
                    type="button"
                    className="btn-subtle"
                    disabled={rssLoading || rssLoadingMore}
                    onClick={() => {
                      void loadRssSources();
                      void loadRssEntries(rssSourceFilter, rssQuery, { offset: 0, append: false });
                    }}
                  >
                    刷新标题
                  </button>
                </div>
              </div>

              {rssError && <div className="notice-banner" data-tone="err">{rssError}</div>}

              {rssEntries.length === 0 ? (
                <p className="prose">
                  {rssLoading
                    ? "正在加载 RSS 标题流…"
                    : "暂无匹配的 RSS 候选标题。请先在「导入与引导」上传 OPML 并启动抓取。"}
                </p>
              ) : (
                <div>
                  {rssEntries.map((entry) => {
                    const isIngested = entry.status === "ingested" && Boolean(entry.ingested_doc_id);
                    const isIngesting = ingestingEntryIds.has(entry.id);
                    const safeOriginUrl = entry.url ? resolveSafeHref(entry.url) : null;
                    const summaryPreview = truncateRssSummary(entry.summary);
                    return (
                      <article key={entry.id} className="rss-entry-row">
                        <div className="rss-entry-head">
                          {safeOriginUrl ? (
                            <a
                              href={safeOriginUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="rss-entry-btn"
                              onClick={() => void handleReadRssOriginal(entry)}
                            >
                              {entry.title}
                            </a>
                          ) : (
                            <button
                              type="button"
                              className="rss-entry-btn"
                              onClick={() => void handleReadRssOriginal(entry)}
                            >
                              {entry.title}
                            </button>
                          )}
                          <div className="rss-entry-actions">
                            {isIngesting && (
                              <span className="badge-pill" data-tone="warn">
                                后台抓取中…
                              </span>
                            )}
                            {!isIngesting && isIngested && (
                              <span className="badge-pill" data-tone="ok">
                                已入库
                              </span>
                            )}
                            {safeOriginUrl ? (
                              <a
                                href={safeOriginUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="btn-subtle rss-read-btn"
                                onClick={() => void handleReadRssOriginal(entry)}
                              >
                                阅读原文
                              </a>
                            ) : (
                              <button
                                type="button"
                                className="btn-subtle rss-read-btn"
                                onClick={() => void handleReadRssOriginal(entry)}
                              >
                                阅读原文
                              </button>
                            )}
                          </div>
                        </div>
                        <div className="meta-line tabular">
                          <span>来源：{entry.source_name || entry.source_id}</span>
                          {entry.author && <span>作者：{entry.author}</span>}
                          {(entry.published_at || entry.discovered_at) && (
                            <span>{(entry.published_at || entry.discovered_at).slice(0, 10)}</span>
                          )}
                          {isIngested && entry.ingested_doc_id && (
                            <button
                              type="button"
                              className="link-action"
                              onClick={() => void openDoc(entry.ingested_doc_id!)}
                            >
                              站内阅读
                            </button>
                          )}
                        </div>
                        {summaryPreview && <p className="prose" style={{ marginBottom: 0 }}>{summaryPreview}</p>}
                      </article>
                    );
                  })}
                  {rssEntries.length < rssFilteredTotal && (
                    <div style={{ marginTop: "16px", display: "flex", justifyContent: "center" }}>
                      <button
                        type="button"
                        className="btn-subtle"
                        disabled={rssLoading || rssLoadingMore}
                        onClick={() =>
                          void loadRssEntries(rssSourceFilter, rssQuery, {
                            offset: rssEntries.length,
                            append: true,
                          })
                        }
                      >
                        {rssLoadingMore
                          ? "加载中…"
                          : `加载更多（已显示 ${rssEntries.length} / ${rssFilteredTotal}）`}
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>
          ) : !feed || feed.items.length === 0 ? (
            <p className="prose">今日尚无推荐条目。请先前往「导入与引导」导入个人文稿与 OPML 订阅源。</p>
          ) : (
            <div>
              {feed.items.map((item) => (
                <article key={item.doc_id} className="feed-row">
                  <h2 className="feed-title" onClick={() => void openDoc(item.doc_id)}>
                    {item.title}
                  </h2>
                  <div className="meta-line tabular">
                    <span>主题：{item.topic}</span>
                    <span>来源：{item.channel || item.source_type}</span>
                    {item.author && <span>作者：{item.author}</span>}
                    {item.published_at && <span>{item.published_at.slice(0, 10)}</span>}
                  </div>
                  <p className="prose">{item.why_read_today}</p>
                  {item.related_docs && item.related_docs.length > 0 && (
                    <div style={{ margin: "0 0 10px", fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                      同事件关联报道（{item.related_docs.length}）：
                      {item.related_docs.map((rd) => (
                        <button
                          key={rd.doc_id}
                          type="button"
                          className="link-action"
                          style={{ marginLeft: "8px" }}
                          onClick={() => void openDoc(rd.doc_id)}
                        >
                          {rd.title}（{rd.display_score}星）
                        </button>
                      ))}
                    </div>
                  )}

                  <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "14px" }}>
                    <div className="segmented" role="group" aria-label="质量星级">
                      {[1, 2, 3, 4, 5].map((star) => (
                        <button
                          key={star}
                          type="button"
                          aria-pressed={item.display_score === star}
                          onClick={() => void handleRate(item.doc_id, star)}
                        >
                          {star}星
                        </button>
                      ))}
                    </div>

                    <div className="segmented" role="group" aria-label="个人立场">
                      {STANCES.map(([val, label]) => (
                        <button
                          key={val}
                          type="button"
                          aria-pressed={item.stance === val}
                          onClick={() => void handleStance(item.doc_id, val)}
                        >
                          {label}
                        </button>
                      ))}
                    </div>

                    <button
                      type="button"
                      className="link-action"
                      onClick={() => onStartDiscuss(item.doc_id, item.title)}
                    >
                      发起讨论
                    </button>
                    <button
                      type="button"
                      className="link-action"
                      onClick={() => void handleLessLikeThis(item)}
                    >
                      减少此类推荐
                    </button>
                  </div>
                </article>
              ))}
            </div>
          )}
        </div>

        <aside className="rail">
          <h2 className="section-heading">研究状态</h2>
          <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
            <div style={{ borderBottom: "1px solid var(--border-hairline)", paddingBottom: "12px" }}>
              <div style={{ fontWeight: 600 }}>待审观点提案</div>
              <div className="tabular" style={{ fontSize: "1.5rem", fontWeight: 700, margin: "4px 0" }}>
                {feed?.sidebar.pending_proposals ?? 0}
              </div>
              <button type="button" className="link-action" onClick={onNavigateWikiProposals}>
                前往我的 Wiki 审批
              </button>
            </div>

            <div style={{ borderBottom: "1px solid var(--border-hairline)", paddingBottom: "12px" }}>
              <div style={{ fontWeight: 600, marginBottom: "6px" }}>
                到期预测复盘（{duePredictions.length}）
              </div>
              {duePredictions.length === 0 ? (
                <div style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>近期无到期预测。</div>
              ) : (
                duePredictions.map((pred) => (
                  <div key={pred.id} style={{ marginBottom: "10px", fontSize: "var(--text-sm)" }}>
                    <div style={{ fontWeight: 600 }}>{pred.title}</div>
                    <div style={{ color: "var(--ink-muted)" }}>截止：{pred.deadline}</div>
                    {reviewingPredId === pred.id ? (
                      <div style={{ marginTop: "6px", display: "flex", flexDirection: "column", gap: "6px" }}>
                        <select
                          className="select"
                          value={reviewOutcome}
                          onChange={(e) => setReviewOutcome(e.target.value)}
                        >
                          <option value="verified">已验证成立</option>
                          <option value="falsified">已证伪</option>
                          <option value="partial">部分成立</option>
                        </select>
                        <input
                          className="input"
                          placeholder="实际发生结果"
                          value={reviewActual}
                          onChange={(e) => setReviewActual(e.target.value)}
                        />
                        <textarea
                          className="textarea"
                          rows={2}
                          placeholder="复盘原因分析"
                          value={reviewAnalysis}
                          onChange={(e) => setReviewAnalysis(e.target.value)}
                        />
                        <button
                          type="button"
                          className="btn-primary"
                          onClick={() => void handleSubmitPredictionReview(pred.id)}
                        >
                          提交复盘
                        </button>
                      </div>
                    ) : (
                      <button
                        type="button"
                        className="link-action"
                        onClick={() => setReviewingPredId(pred.id)}
                      >
                        立即复盘
                      </button>
                    )}
                  </div>
                ))
              )}
            </div>

            <div>
              <div style={{ fontWeight: 600, marginBottom: "6px" }}>来源同步异常</div>
              {!feed || feed.sidebar.degraded_sources.length === 0 ? (
                <div className="status-ok" style={{ fontSize: "var(--text-sm)" }}>
                  所有启用来源均正常
                </div>
              ) : (
                feed.sidebar.degraded_sources.map((src) => (
                  <div key={src.id} style={{ fontSize: "var(--text-sm)", marginBottom: "6px" }}>
                    <div className="status-err">{src.name}</div>
                    <div style={{ color: "var(--ink-muted)" }}>{src.last_error}</div>
                  </div>
                ))
              )}
            </div>
          </div>
        </aside>
      </div>
    </div>
  );
}
