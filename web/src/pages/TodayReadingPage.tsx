import { useEffect, useState } from "react";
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

  async function loadFeed() {
    const [f, preds] = await Promise.all([
      apiClient.get<FeedResponse>("/api/v1/feed/today"),
      apiClient.get<DuePrediction[]>("/api/v1/predictions/due"),
    ]);
    setFeed(f);
    setDuePredictions(preds);
  }

  async function openDoc(docId: string, anchor = "") {
    const detail = await apiClient.get<DocumentDetail>(`/api/v1/documents/${docId}`);
    setActiveDoc(detail);
    setHighlightAnchor(anchor);
  }

  useEffect(() => {
    void loadFeed();
  }, []);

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

  return (
    <div className="workspace">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline", marginBottom: "16px" }}>
        <h1 className="page-title" style={{ margin: 0 }}>
          今日阅读
        </h1>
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
                  返回推荐列表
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
                {activeDoc.blocks.map((blk) => {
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
                })}
              </div>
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
