import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import { resolveTabAfterPageLoad } from "../api/deepLink";
import { MarkdownEditor } from "../components/MarkdownEditor";

interface WikiTreeItem {
  rel_path: string;
  page_id: string;
  page_type: string;
  title: string;
  status: string;
}

interface SearchHit {
  doc_id: string;
  scope: string;
  title: string;
  snippet: string;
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
  initialTab?: "pages" | "proposals" | "viewpoints";
  initialPagePath?: string | null;
  initialProposalId?: string | null;
  onOpenQuote: (docId: string, anchor: string) => void;
}

export function WikiWorkspacePage({
  initialTab = "pages",
  initialPagePath,
  initialProposalId,
  onOpenQuote,
}: WikiWorkspacePageProps) {
  const [subTab, setSubTab] = useState<"pages" | "proposals" | "viewpoints">(initialTab);
  const [tree, setTree] = useState<WikiTreeItem[]>([]);
  const [query, setQuery] = useState("");
  const [searchHits, setSearchHits] = useState<SearchHit[]>([]);
  const [selectedPath, setSelectedPath] = useState("");
  const [pageTitle, setPageTitle] = useState("");
  const [pageBody, setPageBody] = useState("");
  const [selectionText, setSelectionText] = useState("");
  const [proposals, setProposals] = useState<ProposalItem[]>([]);
  const [viewpoints, setViewpoints] = useState<ViewpointSummary[]>([]);
  const [activeVpHistory, setActiveVpHistory] = useState<ViewpointHistory | null>(null);
  const [proposalEdits, setProposalEdits] = useState<
    Record<string, { statement: string; conditions: string; reason: string }>
  >({});
  const [vpEditStatement, setVpEditStatement] = useState("");
  const [vpEditConditions, setVpEditConditions] = useState("");
  const [vpEditReason, setVpEditReason] = useState("");
  const [notice, setNotice] = useState("");

  async function loadAll() {
    const [t, p, v] = await Promise.all([
      apiClient.get<WikiTreeItem[]>("/api/v1/wiki/tree"),
      apiClient.get<ProposalItem[]>("/api/v1/proposals"),
      apiClient.get<ViewpointSummary[]>("/api/v1/viewpoints"),
    ]);
    setTree(t);
    setProposals(p);
    setViewpoints(v);
    if (!selectedPath && t.length > 0) {
      void openPage(t[0].rel_path, { switchTab: false });
    }
  }

  useEffect(() => {
    void loadAll();
  }, []);

  useEffect(() => {
    setSubTab(initialTab);
  }, [initialTab]);

  useEffect(() => {
    if (initialPagePath) {
      void openPage(initialPagePath, { switchTab: true });
    }
  }, [initialPagePath]);

  useEffect(() => {
    if (subTab === "proposals" && initialProposalId && proposals.length > 0) {
      const el = document.getElementById(`proposal-${initialProposalId}`);
      if (el && typeof el.scrollIntoView === "function") {
        el.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
  }, [subTab, initialProposalId, proposals]);

  async function openPage(relPath: string, opts?: { switchTab?: boolean }) {
    const data = await apiClient.get<{
      path: string;
      frontmatter: { title?: string };
      body: string;
    }>(`/api/v1/wiki/page?path=${encodeURIComponent(relPath)}`);
    setSelectedPath(data.path);
    setPageTitle(data.frontmatter?.title ?? relPath);
    setPageBody(data.body);
    const shouldSwitch = opts?.switchTab ?? true;
    setSubTab((prev) => resolveTabAfterPageLoad(prev, shouldSwitch));
  }

  async function runSearch() {
    if (!query.trim()) {
      setSearchHits([]);
      return;
    }
    const hits = await apiClient.get<SearchHit[]>(`/api/v1/search?q=${encodeURIComponent(query.trim())}`);
    setSearchHits(hits);
  }

  async function handleSavePage() {
    if (!selectedPath) return;
    await apiClient.put("/api/v1/wiki/page", {
      path: selectedPath,
      title: pageTitle,
      body: pageBody,
      validate_refs: false,
    });
    setNotice(`已保存 ${selectedPath}（如属个人档案已自动备份旧版至 .history/）`);
    void loadAll();
  }

  async function handleProposeSelection() {
    const chosen = selectionText.trim();
    if (!chosen) return;
    const created = await apiClient.post<{ id: string }>("/api/v1/proposals", {
      text: chosen,
      source_id: selectedPath,
    });
    setNotice(`已从选中句子生成待审提案：${created.id}`);
    void loadAll();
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
    void loadAll();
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
    void loadAll();
  }

  function handleSearchHitClick(hit: SearchHit) {
    if (hit.scope === "raw") {
      onOpenQuote(hit.doc_id, "p01");
      return;
    }
    const matched = tree.find((node) => node.page_id === hit.doc_id);
    if (matched) {
      void openPage(matched.rel_path);
      return;
    }
    if (hit.scope === "wiki/proposals") {
      setSubTab("proposals");
    } else if (hit.scope === "wiki/me" && hit.doc_id.startsWith("vp_")) {
      setSubTab("viewpoints");
      void openViewpointHistory(hit.doc_id);
    }
  }

  const pendingProposals = proposals.filter((p) => p.status === "pending");

  return (
    <div className="workspace">
      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "16px" }}>
        <h1 className="page-title" style={{ margin: 0 }}>
          我的 Wiki 与个人立场
        </h1>
        <div className="segmented" role="group" aria-label="Wiki 子视图">
          <button type="button" aria-pressed={subTab === "pages"} onClick={() => setSubTab("pages")}>
            文档编辑
          </button>
          <button type="button" aria-pressed={subTab === "proposals"} onClick={() => setSubTab("proposals")}>
            待审提案（{pendingProposals.length}）
          </button>
          <button type="button" aria-pressed={subTab === "viewpoints"} onClick={() => setSubTab("viewpoints")}>
            观点版本链（{viewpoints.length}）
          </button>
        </div>
      </div>

      {notice && <p style={{ color: "var(--accent)", margin: "0 0 14px" }}>{notice}</p>}

      <div className="split-wiki">
        <aside className="rail">
          <div className="field-group">
            <label className="field-label" htmlFor="wiki-search">
              全文检索（支持中英文）
            </label>
            <div style={{ display: "flex", gap: "6px" }}>
              <input
                id="wiki-search"
                className="input"
                value={query}
                placeholder="输入关键词..."
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && void runSearch()}
              />
              <button type="button" className="btn-subtle" onClick={() => void runSearch()}>
                查
              </button>
            </div>
          </div>

          {searchHits.length > 0 && (
            <div style={{ marginBottom: "14px", paddingBottom: "10px", borderBottom: "1px solid var(--border-hairline)" }}>
              <div className="field-label">检索命中（{searchHits.length}）</div>
              {searchHits.map((hit, idx) => (
                <button
                  key={`${hit.doc_id}-${idx}`}
                  type="button"
                  className="tree-item"
                  onClick={() => handleSearchHitClick(hit)}
                >
                  <div style={{ fontWeight: 600 }}>{hit.title}</div>
                  <div style={{ color: "var(--ink-muted)" }}>{hit.snippet.slice(0, 60)}</div>
                </button>
              ))}
            </div>
          )}

          <div className="field-label">知识库目录</div>
          {tree.length === 0 ? (
            <div style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>尚无已生成 Wiki 页面。</div>
          ) : (
            tree.map((node) => (
              <button
                key={node.rel_path}
                type="button"
                className="tree-item"
                data-active={selectedPath === node.rel_path && subTab === "pages"}
                onClick={() => void openPage(node.rel_path)}
              >
                <div>{node.title}</div>
                <div style={{ color: "var(--ink-muted)", fontSize: "var(--text-sm)" }}>{node.rel_path}</div>
              </button>
            ))
          )}
        </aside>

        <section className="surface">
          {subTab === "pages" && (
            <div>
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "10px" }}>
                <h2 className="section-heading" style={{ margin: 0 }}>
                  {pageTitle || "请选择左侧页面"}
                </h2>
                <div style={{ display: "flex", gap: "10px" }}>
                  {selectionText.trim() && (
                    <button type="button" className="btn-subtle" onClick={() => void handleProposeSelection()}>
                      选中句子送审为观点
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn-primary"
                    disabled={!selectedPath}
                    onClick={() => void handleSavePage()}
                  >
                    保存页面
                  </button>
                </div>
              </div>
              <div className="meta-line">{selectedPath || "无选中路径"}</div>
              <MarkdownEditor
                value={pageBody}
                onChange={setPageBody}
                onSelectionChange={setSelectionText}
              />
            </div>
          )}

          {subTab === "proposals" && (
            <div>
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
            </div>
          )}

          {subTab === "viewpoints" && (
            <div>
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
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
