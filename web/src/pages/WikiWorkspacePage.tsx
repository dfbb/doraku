import { useCallback, useEffect, useState } from "react";
import { apiClient } from "../api/client";
import type { WikiSubTab } from "../api/deepLink";
import { MarkdownView } from "../components/MarkdownView";
import {
  ProfileCardList,
  type ProfileCardDraft,
  type ProfileCardItem,
  type ProfileKind,
} from "../components/ProfileCardList";

interface FocusReclassifyStatus {
  running: boolean;
  done: number;
  total: number;
  phase: string;
  target_focus_ids: string[];
  last_error: string;
}

interface ProfileResponse {
  kind: ProfileKind;
  exists: boolean;
  status: string;
  title: string;
  items: ProfileCardItem[];
  total_docs?: number;
  reclassify?: FocusReclassifyStatus;
  regenerate?: { running: boolean; phase: string; last_error: string };
}

interface FocusDocItem {
  doc_id: string;
  title: string;
  source_type: string;
  channel: string;
  source_label: string;
  created_at: string;
  canonical_url: string;
}

interface FocusDocsResponse {
  focus_id: string;
  focus_title: string;
  total: number;
  items: FocusDocItem[];
}

interface WikiSearchItem {
  doc_id: string;
  title: string;
  source_label: string;
  snippet: string;
  focus_tags: Array<{ focus_id: string; focus_title: string }>;
}

interface WikiSearchResponse {
  query: string;
  total: number;
  items: WikiSearchItem[];
}

interface OutputDocItem {
  doc_id: string;
  title: string;
  output_kind: "interview" | "speech";
  output_label: string;
  occasion: string;
  published_at: string | null;
  created_at: string;
}

interface OutputsResponse {
  total: number;
  counts: { all: number; interview: number; speech: number };
  items: OutputDocItem[];
}

interface DocDetailPayload {
  id: string;
  title: string;
  source_label?: string;
  source_type: string;
  author: string;
  published_at: string | null;
  created_at: string;
  canonical_url: string;
  body: string;
  focus_tags?: Array<{ focus_id: string; focus_title: string }>;
}

interface ProposalItem {
  id: string;
  proposal_type: string;
  status: string;
  target_id: string;
  title: string;
  old_statement: string;
  proposed_statement: string;
  scope_conditions: string;
  strongest_counter: string;
  evidence_refs: string[];
}

interface ViewpointSummary {
  id: string;
  title: string;
  current_version: number;
  statement: string;
  conditions: string;
}

interface ViewpointHistory {
  id: string;
  title: string;
  current_version: number;
  versions: Array<{
    version: number;
    statement: string;
    conditions: string;
    effective_from: string;
    revision_reason: string;
    evidence_refs: string[];
  }>;
}

interface WikiWorkspacePageProps {
  initialTab?: WikiSubTab;
  initialPagePath?: string | null;
  initialProposalId?: string | null;
  onOpenQuote: (docId: string, anchor: string) => void;
}

export function WikiWorkspacePage({
  initialTab = "focus",
  initialProposalId,
  onOpenQuote,
}: WikiWorkspacePageProps) {
  const [subTab, setSubTab] = useState<WikiSubTab>(initialTab);

  // Focus + Focus-grouped browsing + Search
  const [focusItems, setFocusItems] = useState<ProfileCardItem[]>([]);
  const [selectedFocusId, setSelectedFocusId] = useState<string | null>(null);
  const [focusDocs, setFocusDocs] = useState<FocusDocItem[]>([]);
  const [focusDocsTotal, setFocusDocsTotal] = useState(0);
  const [focusDocsLoading, setFocusDocsLoading] = useState(false);
  const [reclassify, setReclassify] = useState<FocusReclassifyStatus | null>(null);
  const [focusAddSignal, setFocusAddSignal] = useState(0);

  const [query, setQuery] = useState("");
  const [searchActive, setSearchActive] = useState(false);
  const [searchResults, setSearchResults] = useState<WikiSearchItem[]>([]);
  const [searchLoading, setSearchLoading] = useState(false);

  // My Outputs (interviews & speeches)
  const [outputKind, setOutputKind] = useState<"all" | "interview" | "speech">("all");
  const [outputQuery, setOutputQuery] = useState("");
  const [outputs, setOutputs] = useState<OutputDocItem[]>([]);
  const [outputCounts, setOutputCounts] = useState({ all: 0, interview: 0, speech: 0 });
  const [outputsLoading, setOutputsLoading] = useState(false);

  // Methodology & Worldview cards
  const [methItems, setMethItems] = useState<ProfileCardItem[]>([]);
  const [methAddSignal, setMethAddSignal] = useState(0);
  const [wvItems, setWvItems] = useState<ProfileCardItem[]>([]);
  const [wvAddSignal, setWvAddSignal] = useState(0);
  const [regenStatus, setRegenStatus] = useState<{ running: boolean; phase: string; last_error: string } | null>(null);

  // Proposals & Viewpoints
  const [proposals, setProposals] = useState<ProposalItem[]>([]);
  const [viewpoints, setViewpoints] = useState<ViewpointSummary[]>([]);
  const [activeVpHistory, setActiveVpHistory] = useState<ViewpointHistory | null>(null);
  const [proposalEdits, setProposalEdits] = useState<
    Record<string, { statement: string; conditions: string; reason: string }>
  >({});
  const [vpEditStatement, setVpEditStatement] = useState("");
  const [vpEditConditions, setVpEditConditions] = useState("");
  const [vpEditReason, setVpEditReason] = useState("");

  // Reader drawer
  const [readerOpen, setReaderOpen] = useState(false);
  const [readerLoading, setReaderLoading] = useState(false);
  const [readerDoc, setReaderDoc] = useState<DocDetailPayload | null>(null);

  const [notice, setNotice] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  const loadFocusDocuments = useCallback(async (focusId: string) => {
    setFocusDocsLoading(true);
    try {
      const data = await apiClient.get<FocusDocsResponse>(
        `/api/v1/wiki/focus/${encodeURIComponent(focusId)}/documents?limit=200`,
      );
      setFocusDocs(data.items);
      setFocusDocsTotal(data.total);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setFocusDocsLoading(false);
    }
  }, []);

  const loadFocusProfile = useCallback(
    async (opts?: { reloadDocs?: boolean }) => {
      try {
        const res = await apiClient.get<ProfileResponse>("/api/v1/wiki/profile/focus");
        setFocusItems(res.items);
        if (res.reclassify) setReclassify(res.reclassify);
        setSelectedFocusId((prev) => {
          const stillValid = prev && res.items.some((it) => it.id === prev);
          const nextId = stillValid ? prev : res.items[0]?.id ?? null;
          if (nextId && (opts?.reloadDocs || nextId !== prev)) {
            void loadFocusDocuments(nextId);
          } else if (!nextId) {
            setFocusDocs([]);
            setFocusDocsTotal(0);
          }
          return nextId;
        });
      } catch (err) {
        setErrorMsg(err instanceof Error ? err.message : String(err));
      }
    },
    [loadFocusDocuments],
  );

  const loadProfile = useCallback(async (kind: "methodology" | "worldview") => {
    try {
      const res = await apiClient.get<ProfileResponse>(`/api/v1/wiki/profile/${kind}`);
      if (kind === "methodology") {
        setMethItems(res.items);
      } else {
        setWvItems(res.items);
      }
      if (res.regenerate) {
        setRegenStatus(res.regenerate);
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }, []);

  const loadOutputs = useCallback(async (kindFilter: "all" | "interview" | "speech", q: string) => {
    setOutputsLoading(true);
    try {
      const params = new URLSearchParams();
      if (kindFilter !== "all") params.set("kind", kindFilter);
      if (q.trim()) params.set("q", q.trim());
      const res = await apiClient.get<OutputsResponse>(`/api/v1/wiki/outputs?${params.toString()}`);
      setOutputs(res.items);
      setOutputCounts(res.counts);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setOutputsLoading(false);
    }
  }, []);

  const loadMetaTabs = useCallback(async () => {
    try {
      const [p, v] = await Promise.all([
        apiClient.get<ProposalItem[]>("/api/v1/proposals"),
        apiClient.get<ViewpointSummary[]>("/api/v1/viewpoints"),
      ]);
      setProposals(p);
      setViewpoints(v);
    } catch {
      // Keep primary wiki views functional
    }
  }, []);

  useEffect(() => {
    void loadFocusProfile({ reloadDocs: true });
    void loadProfile("methodology");
    void loadProfile("worldview");
    void loadOutputs("all", "");
    void loadMetaTabs();
  }, [loadFocusProfile, loadProfile, loadOutputs, loadMetaTabs]);

  useEffect(() => {
    setSubTab(initialTab);
  }, [initialTab]);

  useEffect(() => {
    void loadOutputs(outputKind, outputQuery);
  }, [outputKind, outputQuery, loadOutputs]);

  // Poll while background focus reclassification is running
  useEffect(() => {
    if (!reclassify?.running) return;
    const timer = window.setInterval(() => {
      void loadFocusProfile({ reloadDocs: true });
    }, 2000);
    return () => window.clearInterval(timer);
  }, [reclassify?.running, loadFocusProfile]);

  // Poll while background core profile regeneration is running
  useEffect(() => {
    if (!regenStatus?.running) return;
    const timer = window.setInterval(() => {
      void loadProfile("methodology");
      void loadProfile("worldview");
    }, 2000);
    return () => window.clearInterval(timer);
  }, [regenStatus?.running, loadProfile]);

  useEffect(() => {
    if (subTab === "proposals" && initialProposalId && proposals.length > 0) {
      const el = document.getElementById(`proposal-${initialProposalId}`);
      if (el && typeof el.scrollIntoView === "function") {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
  }, [subTab, initialProposalId, proposals]);

  async function openDocumentReader(docId: string) {
    setReaderOpen(true);
    setReaderLoading(true);
    try {
      const detail = await apiClient.get<DocDetailPayload>(`/api/v1/documents/${encodeURIComponent(docId)}`);
      setReaderDoc(detail);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
      setReaderOpen(false);
    } finally {
      setReaderLoading(false);
    }
  }

  async function runSearch() {
    const trimmed = query.trim();
    if (!trimmed) {
      setSearchActive(false);
      setSearchResults([]);
      return;
    }
    setSearchLoading(true);
    setSearchActive(true);
    try {
      const res = await apiClient.get<WikiSearchResponse>(
        `/api/v1/wiki/search?q=${encodeURIComponent(trimmed)}`,
      );
      setSearchResults(res.items);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setSearchLoading(false);
    }
  }

  function clearSearch() {
    setQuery("");
    setSearchActive(false);
    setSearchResults([]);
  }

  async function handleCardAdd(
    kind: ProfileKind,
    draft: ProfileCardDraft & { after_id?: string | null },
  ) {
    setErrorMsg("");
    const res = await apiClient.post<ProfileResponse & { reclassify_triggered?: boolean }>(
      `/api/v1/wiki/profile/${kind}/items`,
      draft,
    );
    if (kind === "focus") {
      setFocusItems(res.items);
      if (res.reclassify) setReclassify(res.reclassify);
      setNotice(
        res.reclassify_triggered
          ? "已新增关注问题，正在后台重新生成该品类的归类关系。"
          : "已新增关注问题。",
      );
    } else if (kind === "methodology") {
      setMethItems(res.items);
      setNotice("已新增方法论条目（已纳入本地 Git 版本历史）。");
    } else {
      setWvItems(res.items);
      setNotice("已新增世界观条目（已纳入本地 Git 版本历史）。");
    }
  }

  async function handleCardUpdate(kind: ProfileKind, id: string, draft: ProfileCardDraft) {
    setErrorMsg("");
    const res = await apiClient.put<ProfileResponse & { reclassify_triggered?: boolean }>(
      `/api/v1/wiki/profile/${kind}/items/${encodeURIComponent(id)}`,
      draft,
    );
    if (kind === "focus") {
      setFocusItems(res.items);
      if (res.reclassify) setReclassify(res.reclassify);
      if (selectedFocusId === id) {
        void loadFocusDocuments(id);
      }
      setNotice(
        res.reclassify_triggered
          ? "已修改关注问题，正在后台按新品类重新生成归类关系。"
          : "已修改关注问题。",
      );
    } else if (kind === "methodology") {
      setMethItems(res.items);
      setNotice("已更新方法论条目（已提交本地 Git 版本）。");
    } else {
      setWvItems(res.items);
      setNotice("已更新世界观条目（已提交本地 Git 版本）。");
    }
  }

  async function handleCardDelete(kind: ProfileKind, id: string) {
    setErrorMsg("");
    const res = await apiClient.requestJson<ProfileResponse>(
      `/api/v1/wiki/profile/${kind}/items/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    );
    if (kind === "focus") {
      setFocusItems(res.items);
      if (res.reclassify) setReclassify(res.reclassify);
      if (selectedFocusId === id) {
        const nextId = res.items[0]?.id ?? null;
        setSelectedFocusId(nextId);
        if (nextId) {
          void loadFocusDocuments(nextId);
        } else {
          setFocusDocs([]);
          setFocusDocsTotal(0);
        }
      }
      setNotice("已删除该关注问题及其归类标签。");
    } else if (kind === "methodology") {
      setMethItems(res.items);
      setNotice("已删除方法论条目（旧版保留于本地 Git）。");
    } else {
      setWvItems(res.items);
      setNotice("已删除世界观条目（旧版保留于本地 Git）。");
    }
  }

  async function handleForceReclassifyAll() {
    setErrorMsg("");
    const res = await apiClient.post<{ triggered: boolean; reclassify: FocusReclassifyStatus }>(
      "/api/v1/wiki/focus/reclassify",
      { force_all: true },
    );
    setReclassify(res.reclassify);
    if (res.triggered) {
      setNotice("已触发按当前关注问题全量重新生成归类关系。");
    }
  }

  async function handleRegenerateCore() {
    setErrorMsg("");
    const res = await apiClient.post<{ started: boolean; status: { running: boolean; phase: string; last_error: string } }>(
      "/api/v1/wiki/profile/regenerate",
      { kind: "me_core" },
    );
    setRegenStatus(res.status);
    setNotice("已对当前版本打 Tag 并开始重新归纳精炼高层次方法论与世界观。");
  }

  function updateProposalEdit(
    propId: string,
    patch: Partial<{ statement: string; conditions: string; reason: string }>,
  ) {
    setProposalEdits((prev) => {
      const current = prev[propId] ?? { statement: "", conditions: "", reason: "" };
      return { ...prev, [propId]: { ...current, ...patch } };
    });
  }

  async function handleProposalAction(
    propId: string,
    action: "approve" | "edit_approve" | "needs_evidence" | "defer" | "reject",
  ) {
    const draft = proposalEdits[propId] ?? { statement: "", conditions: "", reason: "" };
    await apiClient.post(`/api/v1/proposals/${propId}/action`, {
      action,
      edited_statement: action === "edit_approve" && draft.statement.trim() ? draft.statement.trim() : undefined,
      edited_conditions: action === "edit_approve" && draft.conditions.trim() ? draft.conditions.trim() : undefined,
      revision_reason: draft.reason.trim(),
    });
    setProposalEdits((prev) => {
      const next = { ...prev };
      delete next[propId];
      return next;
    });
    setNotice(`已处理提案 ${propId}（操作：${action}）`);
    void loadMetaTabs();
  }

  async function openViewpointHistory(vpId: string) {
    const hist = await apiClient.get<ViewpointHistory>(`/api/v1/viewpoints/${vpId}/history`);
    setActiveVpHistory(hist);
    const latest = hist.versions[hist.versions.length - 1];
    if (latest) {
      setVpEditStatement(latest.statement);
      setVpEditConditions(latest.conditions);
      setVpEditReason("");
    }
  }

  async function handleDirectEditViewpoint() {
    if (!activeVpHistory || !vpEditStatement.trim()) return;
    await apiClient.put(`/api/v1/viewpoints/${activeVpHistory.id}`, {
      new_statement: vpEditStatement.trim(),
      new_conditions: vpEditConditions.trim(),
      revision_reason: vpEditReason.trim(),
    });
    setNotice(`已升版观点 ${activeVpHistory.id}，旧版本已完整保留。`);
    await openViewpointHistory(activeVpHistory.id);
    void loadMetaTabs();
  }

  const pendingProposals = proposals.filter((p) => p.status === "pending");
  const selectedFocusItem = focusItems.find((it) => it.id === selectedFocusId) ?? null;

  return (
    <div className="workspace">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap", marginBottom: "16px" }}>
        <h1 className="page-title" style={{ margin: 0 }}>
          我的 Wiki 与个人立场
        </h1>
        <div className="segmented" role="group" aria-label="Wiki 与个人立场视图">
          <button type="button" aria-pressed={subTab === "focus"} onClick={() => setSubTab("focus")}>
            我目前关注的问题（{focusItems.length}）
          </button>
          <button type="button" aria-pressed={subTab === "outputs"} onClick={() => setSubTab("outputs")}>
            我的输出（{outputCounts.all}）
          </button>
          <button type="button" aria-pressed={subTab === "methodology"} onClick={() => setSubTab("methodology")}>
            我的方法论（{methItems.length}）
          </button>
          <button type="button" aria-pressed={subTab === "worldview"} onClick={() => setSubTab("worldview")}>
            我的世界观（{wvItems.length}）
          </button>
          <button type="button" aria-pressed={subTab === "proposals"} onClick={() => setSubTab("proposals")}>
            待审提案（{pendingProposals.length}）
          </button>
          <button type="button" aria-pressed={subTab === "viewpoints"} onClick={() => setSubTab("viewpoints")}>
            观点版本链（{viewpoints.length}）
          </button>
        </div>
      </div>

      {notice && (
        <div className="notice-banner" data-tone="ok" role="status">
          {notice}
        </div>
      )}
      {errorMsg && (
        <div className="notice-banner" data-tone="err" role="alert">
          {errorMsg}
        </div>
      )}

      {subTab === "focus" && (
        <section className="surface">
          <div className="wiki-focus-toolbar">
            <div className="wiki-search-box">
              <input
                className="input"
                value={query}
                placeholder="搜索内容标题或正文..."
                aria-label="搜索 Wiki 内容"
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") void runSearch();
                }}
              />
              <button type="button" className="btn-subtle" onClick={() => void runSearch()}>
                搜索
              </button>
              {searchActive && (
                <button type="button" className="btn-subtle" onClick={clearSearch}>
                  返回分类浏览
                </button>
              )}
            </div>

            <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
              {reclassify?.running && (
                <span className="badge-pill" data-tone="accent">
                  {reclassify.phase || "正在归类…"}
                </span>
              )}
              <button
                type="button"
                className="btn-subtle"
                disabled={Boolean(reclassify?.running)}
                onClick={() => void handleForceReclassifyAll()}
              >
                {reclassify?.running ? "归类中…" : "重新生成归类"}
              </button>
              <button
                type="button"
                className="btn-primary"
                onClick={() => {
                  clearSearch();
                  setFocusAddSignal((n) => n + 1);
                }}
              >
                + 新增关注问题
              </button>
            </div>
          </div>

          {searchActive ? (
            <div>
              <div className="meta-line">
                <span>搜索「{query.trim()}」命中 {searchResults.length} 条</span>
              </div>
              {searchLoading ? (
                <p className="prose">检索中…</p>
              ) : searchResults.length === 0 ? (
                <p className="prose">未找到匹配的原始内容条目。</p>
              ) : (
                <div className="wiki-browse-list">
                  {searchResults.map((hit) => (
                    <button
                      key={hit.doc_id}
                      type="button"
                      className="wiki-browse-row"
                      onClick={() => void openDocumentReader(hit.doc_id)}
                    >
                      <div className="wiki-browse-row-main">
                        <span className="wiki-browse-title">{hit.title}</span>
                        {hit.snippet && <span className="wiki-browse-snippet">{hit.snippet}</span>}
                      </div>
                      <span className="badge-pill">{hit.source_label}</span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          ) : (
            <div className="focus-workspace">
              <div>
                <div className="field-label" style={{ marginBottom: "10px" }}>
                  点击关注问题卡片即浏览；鼠标悬停右侧可新增、修改或删除
                </div>
                <ProfileCardList
                  kind="focus"
                  items={focusItems}
                  selectedId={selectedFocusId}
                  clickable
                  externalAddSignal={focusAddSignal}
                  onSelect={(item) => {
                    setSelectedFocusId(item.id);
                    void loadFocusDocuments(item.id);
                  }}
                  onAdd={(draft) => handleCardAdd("focus", draft)}
                  onUpdate={(id, draft) => handleCardUpdate("focus", id, draft)}
                  onDelete={(id) => handleCardDelete("focus", id)}
                />
              </div>

              <div className="focus-docs-pane">
                <div className="focus-docs-header">
                  <h2 className="section-heading" style={{ margin: 0 }}>
                    {selectedFocusItem ? selectedFocusItem.title : "请选择左侧关注问题"}
                  </h2>
                  {selectedFocusItem && (
                    <span className="badge-pill tabular">共 {focusDocsTotal} 篇（按收录时间倒序）</span>
                  )}
                </div>

                {focusDocsLoading ? (
                  <p className="prose">正在加载归类条目…</p>
                ) : !selectedFocusItem ? (
                  <p className="prose">左侧暂无关注问题，请先新增关注问题。</p>
                ) : focusDocs.length === 0 ? (
                  <p className="prose">
                    该关注问题下暂未归类内容。{reclassify?.running ? "后台正在生成归类关系…" : "可在新内容抓取或点击「重新生成归类」后查看。"}
                  </p>
                ) : (
                  <div className="wiki-browse-list">
                    {focusDocs.map((doc) => (
                      <button
                        key={doc.doc_id}
                        type="button"
                        className="wiki-browse-row"
                        onClick={() => void openDocumentReader(doc.doc_id)}
                      >
                        <span className="wiki-browse-title">{doc.title}</span>
                        <span className="badge-pill">{doc.source_label}</span>
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </div>
          )}
        </section>
      )}

      {subTab === "outputs" && (
        <section className="surface">
          <div className="wiki-focus-toolbar">
            <div className="segmented" role="group" aria-label="输出类型筛选">
              <button type="button" aria-pressed={outputKind === "all"} onClick={() => setOutputKind("all")}>
                全部（{outputCounts.all}）
              </button>
              <button type="button" aria-pressed={outputKind === "interview"} onClick={() => setOutputKind("interview")}>
                采访（{outputCounts.interview}）
              </button>
              <button type="button" aria-pressed={outputKind === "speech"} onClick={() => setOutputKind("speech")}>
                演讲（{outputCounts.speech}）
              </button>
            </div>
            <input
              className="input"
              style={{ maxWidth: "320px" }}
              value={outputQuery}
              placeholder="筛选采访或演讲标题..."
              onChange={(e) => setOutputQuery(e.target.value)}
            />
          </div>

          {outputsLoading ? (
            <p className="prose">加载个人采访与演讲列表…</p>
          ) : outputs.length === 0 ? (
            <p className="prose">暂无采访或演讲记录。在「导入与引导」导入个人采访/演讲目录后将自动在此列出。</p>
          ) : (
            <div className="wiki-browse-list">
              {outputs.map((item) => (
                <button
                  key={item.doc_id}
                  type="button"
                  className="wiki-browse-row"
                  onClick={() => void openDocumentReader(item.doc_id)}
                >
                  <div className="wiki-browse-row-main">
                    <span className="wiki-browse-title">{item.title}</span>
                    {item.occasion && item.occasion !== item.title && (
                      <span className="wiki-browse-snippet">{item.occasion}</span>
                    )}
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: "8px", flexShrink: 0 }}>
                    {item.published_at && (
                      <span className="tabular" style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                        {item.published_at}
                      </span>
                    )}
                    <span className="badge-pill" data-tone={item.output_kind === "interview" ? "accent" : "neutral"}>
                      {item.output_label}
                    </span>
                  </div>
                </button>
              ))}
            </div>
          )}
        </section>
      )}

      {subTab === "methodology" && (
        <section className="surface">
          <div className="wiki-focus-toolbar">
            <div>
              <h2 className="section-heading" style={{ margin: 0 }}>
                我的方法论
              </h2>
              <p style={{ margin: "4px 0 0", fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                聚焦第一性原理、终局倒推等高层次思考与判断分析方法；悬停右侧可新增、修改或删除。
              </p>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
              {regenStatus?.running && <span className="badge-pill" data-tone="accent">{regenStatus.phase}</span>}
              <button
                type="button"
                className="btn-subtle"
                disabled={Boolean(regenStatus?.running)}
                onClick={() => void handleRegenerateCore()}
              >
                {regenStatus?.running ? "归纳中…" : "重新归纳精炼"}
              </button>
              <button type="button" className="btn-primary" onClick={() => setMethAddSignal((n) => n + 1)}>
                + 新增方法论
              </button>
            </div>
          </div>

          <ProfileCardList
            kind="methodology"
            items={methItems}
            externalAddSignal={methAddSignal}
            onAdd={(draft) => handleCardAdd("methodology", draft)}
            onUpdate={(id, draft) => handleCardUpdate("methodology", id, draft)}
            onDelete={(id) => handleCardDelete("methodology", id)}
          />
        </section>
      )}

      {subTab === "worldview" && (
        <section className="surface">
          <div className="wiki-focus-toolbar">
            <div>
              <h2 className="section-heading" style={{ margin: 0 }}>
                我的世界观
              </h2>
              <p style={{ margin: "4px 0 0", fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                聚焦对行业、政治、经济与生产力的核心判断；悬停右侧可新增、修改或删除。
              </p>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
              {regenStatus?.running && <span className="badge-pill" data-tone="accent">{regenStatus.phase}</span>}
              <button
                type="button"
                className="btn-subtle"
                disabled={Boolean(regenStatus?.running)}
                onClick={() => void handleRegenerateCore()}
              >
                {regenStatus?.running ? "归纳中…" : "重新归纳精炼"}
              </button>
              <button type="button" className="btn-primary" onClick={() => setWvAddSignal((n) => n + 1)}>
                + 新增世界观
              </button>
            </div>
          </div>

          <ProfileCardList
            kind="worldview"
            items={wvItems}
            externalAddSignal={wvAddSignal}
            onAdd={(draft) => handleCardAdd("worldview", draft)}
            onUpdate={(id, draft) => handleCardUpdate("worldview", id, draft)}
            onDelete={(id) => handleCardDelete("worldview", id)}
          />
        </section>
      )}

      {subTab === "proposals" && (
        <section className="surface">
          <h2 className="section-heading">待审观点与方法论提案</h2>
          {proposals.length === 0 ? (
            <p className="prose">当前没有提案记录。仅当出现实质性新增证据时才会生成提案。</p>
          ) : (
            proposals.map((prop) => (
              <div
                key={prop.id}
                id={`proposal-${prop.id}`}
                className="feed-row"
                style={
                  initialProposalId === prop.id
                    ? { borderLeft: "3px solid var(--accent)", paddingLeft: "12px" }
                    : undefined
                }
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
                  <h3 style={{ margin: "0 0 6px", fontSize: "var(--text-heading)", fontFamily: "var(--font-display)" }}>
                    {prop.title}
                  </h3>
                  <span className={prop.status === "approved" ? "status-ok" : "status-warn"}>
                    {prop.status}
                  </span>
                </div>
                <div className="diff-pane">
                  <div>
                    <div className="field-label">原有表述</div>
                    <p className="prose">{prop.old_statement || "（新立观点）"}</p>
                  </div>
                  <div>
                    <div className="field-label">建议新表述</div>
                    <p className="prose">{prop.proposed_statement}</p>
                    {prop.scope_conditions && (
                      <div style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                        适用条件：{prop.scope_conditions}
                      </div>
                    )}
                  </div>
                </div>
                {prop.strongest_counter && (
                  <p className="prose" style={{ marginTop: "8px" }}>
                    最强反驳：{prop.strongest_counter}
                  </p>
                )}
                {prop.status === "pending" && (
                  <div style={{ marginTop: "10px", display: "flex", flexDirection: "column", gap: "8px" }}>
                    <input
                      className="input"
                      placeholder="可选：改写后再批准的新表述"
                      value={proposalEdits[prop.id]?.statement ?? ""}
                      onChange={(e) => updateProposalEdit(prop.id, { statement: e.target.value })}
                    />
                    <input
                      className="input"
                      placeholder="可选：修订原因"
                      value={proposalEdits[prop.id]?.reason ?? ""}
                      onChange={(e) => updateProposalEdit(prop.id, { reason: e.target.value })}
                    />
                    <div style={{ display: "flex", flexWrap: "wrap", gap: "10px" }}>
                      <button
                        type="button"
                        className="btn-primary"
                        onClick={() => void handleProposalAction(prop.id, "approve")}
                      >
                        批准写入个人库
                      </button>
                      <button
                        type="button"
                        className="btn-subtle"
                        onClick={() => void handleProposalAction(prop.id, "edit_approve")}
                      >
                        改写后批准
                      </button>
                      <button
                        type="button"
                        className="link-action"
                        onClick={() => void handleProposalAction(prop.id, "needs_evidence")}
                      >
                        待补证据
                      </button>
                      <button
                        type="button"
                        className="link-action"
                        onClick={() => void handleProposalAction(prop.id, "defer")}
                      >
                        暂缓
                      </button>
                      <button
                        type="button"
                        className="link-action"
                        onClick={() => void handleProposalAction(prop.id, "reject")}
                      >
                        拒绝
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ))
          )}
        </section>
      )}

      {subTab === "viewpoints" && (
        <section className="surface">
          <h2 className="section-heading">已确认个人观点与历史版本对比</h2>
          {viewpoints.length === 0 ? (
            <p className="prose">尚无已确认的个人观点。批准提案后将在此展示完整版本演化链。</p>
          ) : (
            <div className="split-equal">
              <div>
                {viewpoints.map((vp) => (
                  <button
                    key={vp.id}
                    type="button"
                    className="tree-item"
                    data-active={activeVpHistory?.id === vp.id}
                    onClick={() => void openViewpointHistory(vp.id)}
                  >
                    <div style={{ fontWeight: 600 }}>
                      {vp.title}（v{vp.current_version}）
                    </div>
                    <div style={{ color: "var(--ink-muted)" }}>{vp.statement}</div>
                  </button>
                ))}
              </div>
              <div>
                {activeVpHistory ? (
                  <div>
                    <h3 style={{ margin: "0 0 10px" }}>{activeVpHistory.title}</h3>
                    {activeVpHistory.versions.map((ver) => (
                      <div
                        key={ver.version}
                        style={{
                          borderBottom: "1px solid var(--border-hairline)",
                          paddingBottom: "8px",
                          marginBottom: "8px",
                        }}
                      >
                        <div className="meta-line tabular">
                          <strong>v{ver.version}</strong>
                          <span>生效：{ver.effective_from}</span>
                          {ver.revision_reason && <span>原因：{ver.revision_reason}</span>}
                        </div>
                        <p className="prose" style={{ margin: 0 }}>
                          {ver.statement}
                        </p>
                      </div>
                    ))}
                    <div style={{ marginTop: "12px", display: "flex", flexDirection: "column", gap: "8px" }}>
                      <div className="field-label">直接修订（自动升版并保留旧版）</div>
                      <textarea
                        className="textarea"
                        rows={2}
                        value={vpEditStatement}
                        onChange={(e) => setVpEditStatement(e.target.value)}
                      />
                      <input
                        className="input"
                        placeholder="适用条件"
                        value={vpEditConditions}
                        onChange={(e) => setVpEditConditions(e.target.value)}
                      />
                      <input
                        className="input"
                        placeholder="修订原因"
                        value={vpEditReason}
                        onChange={(e) => setVpEditReason(e.target.value)}
                      />
                      <button
                        type="button"
                        className="btn-primary"
                        onClick={() => void handleDirectEditViewpoint()}
                      >
                        保存为新版本
                      </button>
                    </div>
                  </div>
                ) : (
                  <p className="prose">选择左侧观点查看完整历史版本链并支持直接升版。</p>
                )}
              </div>
            </div>
          )}
        </section>
      )}

      {readerOpen && (
        <div
          className="wiki-reader-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={readerDoc?.title || "内容阅读"}
          onClick={() => setReaderOpen(false)}
        >
          <div className="wiki-reader-drawer" onClick={(e) => e.stopPropagation()}>
            <div className="wiki-reader-head">
              <div>
                <h2 className="section-heading" style={{ margin: 0 }}>
                  {readerLoading ? "正在加载正文…" : readerDoc?.title || ""}
                </h2>
                {readerDoc && (
                  <div className="meta-line" style={{ marginTop: "6px", marginBottom: 0 }}>
                    <span>来源：{readerDoc.source_label || readerDoc.source_type}</span>
                    {readerDoc.author && <span>作者：{readerDoc.author}</span>}
                    {readerDoc.published_at && <span>日期：{readerDoc.published_at}</span>}
                  </div>
                )}
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: "8px", flexShrink: 0 }}>
                {readerDoc?.canonical_url && (
                  <a
                    href={readerDoc.canonical_url}
                    target="_blank"
                    rel="noopener noreferrer"
                    className="btn-subtle"
                    style={{ textDecoration: "none" }}
                  >
                    阅读原文
                  </a>
                )}
                {readerDoc && (
                  <button
                    type="button"
                    className="btn-subtle"
                    onClick={() => {
                      setReaderOpen(false);
                      onOpenQuote(readerDoc.id, "p01");
                    }}
                  >
                    在今日阅读打开
                  </button>
                )}
                <button type="button" className="btn-subtle" onClick={() => setReaderOpen(false)}>
                  关闭
                </button>
              </div>
            </div>

            {readerDoc?.focus_tags && readerDoc.focus_tags.length > 0 && (
              <div style={{ display: "flex", flexWrap: "wrap", gap: "6px", margin: "10px 0 14px" }}>
                {readerDoc.focus_tags.map((tg) => (
                  <span key={tg.focus_id} className="badge-pill" data-tone="accent">
                    {tg.focus_title}
                  </span>
                ))}
              </div>
            )}

            <div className="wiki-reader-body">
              {readerLoading ? <p className="prose">加载中…</p> : <MarkdownView content={readerDoc?.body || ""} />}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
