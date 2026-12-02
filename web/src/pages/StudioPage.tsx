import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import { MarkdownEditor } from "../components/MarkdownEditor";

interface ChatSession {
  id: string;
  title: string;
  model: string;
  context_refs: Array<{ type: string; id: string; version?: number }>;
}

interface ChatMessage {
  id: string;
  role: string;
  content: string;
  citations: string[];
}

interface SkillInfo {
  name: string;
  slug: string;
  description: string;
}

interface WorkDetail {
  id: string;
  work_type: string;
  title: string;
  status: string;
  skill_name: string;
  source_md: string;
  speaker_notes_md: string;
  pptx_path: string;
}

interface ViewpointRefOption {
  id: string;
  title: string;
  current_version: number;
}

interface AffectedWork {
  work_id: string;
  title: string;
  used_version: number;
  current_version: number;
}

interface StudioPageProps {
  seedDiscussDoc?: { docId: string; title: string } | null;
  onConsumeSeed?: () => void;
}

export function StudioPage({ seedDiscussDoc, onConsumeSeed }: StudioPageProps) {
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [activeSessionId, setActiveSessionId] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [chatInput, setChatInput] = useState("");
  const [streamingReply, setStreamingReply] = useState("");
  const [selectedModel, setSelectedModel] = useState("claude-sonnet-5-5");

  const [skills, setSkills] = useState<SkillInfo[]>([]);
  const [viewpoints, setViewpoints] = useState<ViewpointRefOption[]>([]);
  const [selectedVpIds, setSelectedVpIds] = useState<string[]>([]);
  const [works, setWorks] = useState<Array<{ id: string; title: string; work_type: string; status: string }>>([]);
  const [activeWork, setActiveWork] = useState<WorkDetail | null>(null);
  const [affectedWorks, setAffectedWorks] = useState<AffectedWork[]>([]);

  const [workType, setWorkType] = useState<"ppt" | "blog" | "social">("ppt");
  const [skillName, setSkillName] = useState("speech-ppt");
  const [topic, setTopic] = useState("");
  const [audience, setAudience] = useState("行业从业者与管理层");
  const [durationMin, setDurationMin] = useState(15);
  const [instructions, setInstructions] = useState("");
  const [workStreamLog, setWorkStreamLog] = useState("");
  const [notice, setNotice] = useState("");

  async function loadAll() {
    const [s, sk, vp, w] = await Promise.all([
      apiClient.get<ChatSession[]>("/api/v1/chat/sessions"),
      apiClient.get<SkillInfo[]>("/api/v1/skills"),
      apiClient.get<ViewpointRefOption[]>("/api/v1/viewpoints"),
      apiClient.get<Array<{ id: string; title: string; work_type: string; status: string }>>("/api/v1/works"),
    ]);
    setSessions(s);
    setSkills(sk);
    setViewpoints(vp);
    setWorks(w);
    if (!activeSessionId && s.length > 0) {
      void selectSession(s[0].id);
    }
  }

  useEffect(() => {
    void loadAll();
  }, []);

  useEffect(() => {
    if (!seedDiscussDoc) return;
    const seed = seedDiscussDoc;
    onConsumeSeed?.();
    void (async () => {
      const created = await apiClient.post<ChatSession>("/api/v1/chat/sessions", {
        title: `研讨：${seed.title}`,
        context_refs: [{ type: "document", id: seed.docId }],
        model: selectedModel,
      });
      await loadAll();
      void selectSession(created.id);
    })();
  }, [seedDiscussDoc]);

  async function selectSession(id: string) {
    setActiveSessionId(id);
    const msgs = await apiClient.get<ChatMessage[]>(`/api/v1/chat/sessions/${id}/messages`);
    setMessages(msgs);
  }

  async function createNewSession() {
    const refs = selectedVpIds.map((id) => {
      const vp = viewpoints.find((v) => v.id === id);
      return { type: "viewpoint", id, version: vp?.current_version ?? 1 };
    });
    const created = await apiClient.post<ChatSession>("/api/v1/chat/sessions", {
      title: topic.trim() ? `讨论：${topic.trim()}` : "新研究对话",
      context_refs: refs,
      model: selectedModel,
    });
    await loadAll();
    void selectSession(created.id);
  }

  async function handleSendChat() {
    if (!chatInput.trim()) return;
    let sid = activeSessionId;
    if (!sid) {
      const refs = selectedVpIds.map((id) => {
        const vp = viewpoints.find((v) => v.id === id);
        return { type: "viewpoint", id, version: vp?.current_version ?? 1 };
      });
      const created = await apiClient.post<ChatSession>("/api/v1/chat/sessions", {
        title: chatInput.slice(0, 20),
        context_refs: refs,
        model: selectedModel,
      });
      sid = created.id;
      setActiveSessionId(sid);
    }
    const text = chatInput;
    setChatInput("");
    setMessages((prev) => [...prev, { id: `tmp-${Date.now()}`, role: "user", content: text, citations: [] }]);
    setStreamingReply("");

    let acc = "";
    await apiClient.postSse(
      `/api/v1/chat/sessions/${sid}/messages`,
      { text, model: selectedModel },
      (ev) => {
        if (ev.type === "delta" && typeof ev.delta === "string") {
          acc += ev.delta;
          setStreamingReply(acc);
        } else if (ev.type === "error") {
          setNotice(`Pi 对话出错：${String(ev.error ?? "")}`);
        }
      },
    );
    setStreamingReply("");
    await selectSession(sid);
  }

  async function openWork(workId: string) {
    const detail = await apiClient.get<WorkDetail>(`/api/v1/works/${workId}`);
    setActiveWork(detail);
  }

  async function handleGenerateWork() {
    if (!topic.trim()) return;
    setWorkStreamLog("正在调用 Pi Agent 与 Skill 交互生成草稿与视觉演示稿...");
    const vpRefs = selectedVpIds.map((id) => {
      const vp = viewpoints.find((v) => v.id === id);
      return { id, version: vp?.current_version ?? 1 };
    });
    let createdWorkId = "";
    await apiClient.postSse(
      "/api/v1/works/generate",
      {
        work_type: workType,
        skill_name: skillName,
        topic: topic.trim(),
        audience,
        duration_min: workType === "ppt" ? durationMin : null,
        viewpoint_refs: vpRefs,
        instructions,
        session_id: activeSessionId || null,
        model: selectedModel,
      },
      (ev) => {
        if (ev.type === "delta" && typeof ev.delta === "string") {
          setWorkStreamLog((prev) => prev + ev.delta);
        } else if (ev.type === "done" && typeof ev.work_id === "string") {
          createdWorkId = ev.work_id;
          setNotice(`作品生成完成：${createdWorkId}`);
        } else if (ev.type === "error") {
          setNotice(`生成失败：${String(ev.error ?? "")}`);
        }
      },
    );
    await loadAll();
    if (createdWorkId) {
      await openWork(createdWorkId);
    }
  }

  async function handleSaveWorkSource() {
    if (!activeWork) return;
    const updated = await apiClient.put<WorkDetail>(`/api/v1/works/${activeWork.id}/source`, {
      source_md: activeWork.source_md,
    });
    setActiveWork(updated);
    setNotice("作品源稿已保存，可点击「Pi 重新导出 PPTX」同步更新演示文稿。");
  }

  async function handleReexportPptx() {
    if (!activeWork) return;
    setWorkStreamLog("正在由 Pi Agent 读取改后 source.md 交互重导 deck.pptx...");
    await apiClient.postSse(
      `/api/v1/works/${activeWork.id}/export-pptx`,
      { instructions, model: selectedModel },
      (ev) => {
        if (ev.type === "delta" && typeof ev.delta === "string") {
          setWorkStreamLog((prev) => prev + ev.delta);
        } else if (ev.type === "done") {
          setNotice("PPTX 已重新导出完成，可直接下载。");
        } else if (ev.type === "error") {
          setNotice(`重导失败（已完整保留你的修改稿）：${String(ev.error ?? "")}`);
        }
      },
    );
    await openWork(activeWork.id);
  }

  async function handleFinalizeWork() {
    if (!activeWork) return;
    const finalized = await apiClient.post<WorkDetail>(`/api/v1/works/${activeWork.id}/finalize`);
    setActiveWork(finalized);
    setNotice("作品已定稿冻结快照。");
    void loadAll();
  }

  async function checkAffectedByViewpoint(vpId: string) {
    const list = await apiClient.get<AffectedWork[]>(`/api/v1/viewpoints/${vpId}/affected-works`);
    setAffectedWorks(list);
  }

  return (
    <div className="workspace">
      <h1 className="page-title">讨论与创作工作台（Pi Agent + Skills）</h1>
      {notice && <p style={{ color: "var(--accent)", margin: "0 0 14px" }}>{notice}</p>}

      <div className="split-3col">
        <aside className="rail">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "10px" }}>
            <strong style={{ fontSize: "var(--text-body)" }}>研究会话</strong>
            <button type="button" className="link-action" onClick={() => void createNewSession()}>
              新建
            </button>
          </div>
          {sessions.map((s) => (
            <button
              key={s.id}
              type="button"
              className="tree-item"
              data-active={activeSessionId === s.id}
              onClick={() => void selectSession(s.id)}
            >
              {s.title}
            </button>
          ))}

          <div style={{ marginTop: "16px", paddingTop: "12px", borderTop: "1px solid var(--border-hairline)" }}>
            <div className="field-label">挂载个人观点（影响反向追踪）</div>
            {viewpoints.map((vp) => (
              <div key={vp.id} style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "4px" }}>
                <label style={{ fontSize: "var(--text-sm)" }}>
                  <input
                    type="checkbox"
                    checked={selectedVpIds.includes(vp.id)}
                    onChange={() =>
                      setSelectedVpIds((prev) =>
                        prev.includes(vp.id) ? prev.filter((x) => x !== vp.id) : [...prev, vp.id],
                      )
                    }
                  />{" "}
                  {vp.title} (v{vp.current_version})
                </label>
                <button
                  type="button"
                  className="link-action"
                  onClick={() => void checkAffectedByViewpoint(vp.id)}
                >
                  查影响
                </button>
              </div>
            ))}
            {affectedWorks.length > 0 && (
              <div style={{ marginTop: "8px", fontSize: "var(--text-sm)" }}>
                <div className="status-warn">受观点升版影响的旧作品：</div>
                {affectedWorks.map((aw) => (
                  <div key={aw.work_id}>
                    {aw.title}（引用 v{aw.used_version}，现行 v{aw.current_version}）
                  </div>
                ))}
              </div>
            )}
          </div>
        </aside>

        <section className="surface" style={{ display: "flex", flexDirection: "column", minHeight: "560px" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "10px" }}>
            <h2 className="section-heading" style={{ margin: 0 }}>
              Pi 深度讨论
            </h2>
            <select
              className="select"
              style={{ width: "200px" }}
              value={selectedModel}
              onChange={(e) => setSelectedModel(e.target.value)}
            >
              <option value="claude-sonnet-5-5">claude-sonnet-5-5</option>
              <option value="claude-opus-5-5">claude-opus-5-5</option>
              <option value="claude-fable-5-2">claude-fable-5-2</option>
              <option value="gpt-6.2-astra">gpt-6.2-astra</option>
              <option value="gpt-6.2-sol">gpt-6.2-sol</option>
            </select>
          </div>

          <div style={{ flex: 1, overflowY: "auto", padding: "8px 0", borderTop: "1px solid var(--border-hairline)" }}>
            {messages.length === 0 && !streamingReply && (
              <p className="prose">向 Pi 提问或结合已挂载观点展开反方质询，所有回答自动关联原始文档引文。</p>
            )}
            {messages.map((m) => (
              <div key={m.id} style={{ marginBottom: "14px" }}>
                <div className="field-label">{m.role === "user" ? "你" : "Pi 研究助手"}</div>
                <p className="prose" style={{ whiteSpace: "pre-wrap", margin: 0 }}>
                  {m.content}
                </p>
              </div>
            ))}
            {streamingReply && (
              <div style={{ marginBottom: "14px" }}>
                <div className="field-label">Pi 研究助手</div>
                <p className="prose" style={{ whiteSpace: "pre-wrap", margin: 0 }}>
                  {streamingReply}
                </p>
              </div>
            )}
          </div>

          <div style={{ display: "flex", gap: "8px", paddingTop: "10px", borderTop: "1px solid var(--border-hairline)" }}>
            <input
              className="input"
              placeholder="输入研讨问题..."
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && void handleSendChat()}
            />
            <button type="button" className="btn-primary" onClick={() => void handleSendChat()}>
              发送
            </button>
          </div>
        </section>

        <section className="surface">
          <h2 className="section-heading">Skills 交互创作与 PPTX 重导</h2>

          <div className="field-group">
            <label className="field-label" htmlFor="work-type">
              作品形态与创作 Skill
            </label>
            <div style={{ display: "grid", gridTemplateColumns: "100px 1fr", gap: "8px" }}>
              <select
                id="work-type"
                className="select"
                value={workType}
                onChange={(e) => {
                  const v = e.target.value as "ppt" | "blog" | "social";
                  setWorkType(v);
                  setSkillName(v === "ppt" ? "speech-ppt" : v === "blog" ? "viewpoint-blog" : "social-post");
                }}
              >
                <option value="ppt">演讲 PPT</option>
                <option value="blog">深度博客</option>
                <option value="social">社媒短帖</option>
              </select>
              <select className="select" value={skillName} onChange={(e) => setSkillName(e.target.value)}>
                {skills.map((sk) => (
                  <option key={sk.slug} value={sk.slug}>
                    {sk.name}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="field-group">
            <label className="field-label" htmlFor="work-topic">
              主题与受众
            </label>
            <input
              id="work-topic"
              className="input"
              placeholder="演讲/文章主题"
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
              style={{ marginBottom: "6px" }}
            />
            <div style={{ display: "grid", gridTemplateColumns: "1fr 90px", gap: "8px" }}>
              <input
                className="input"
                placeholder="目标受众"
                value={audience}
                onChange={(e) => setAudience(e.target.value)}
              />
              {workType === "ppt" && (
                <input
                  className="input tabular"
                  type="number"
                  min={3}
                  max={120}
                  value={durationMin}
                  onChange={(e) => setDurationMin(Number(e.target.value))}
                />
              )}
            </div>
          </div>

          <div className="field-group">
            <input
              className="input"
              placeholder="补充风格或视觉方向要求（可选）"
              value={instructions}
              onChange={(e) => setInstructions(e.target.value)}
            />
          </div>

          <button type="button" className="btn-primary" onClick={() => void handleGenerateWork()}>
            由 Pi + Skill 生成作品
          </button>

          {workStreamLog && (
            <div
              style={{
                marginTop: "10px",
                padding: "8px",
                backgroundColor: "var(--bg-rail)",
                fontSize: "var(--text-sm)",
                maxHeight: "90px",
                overflowY: "auto",
              }}
            >
              {workStreamLog}
            </div>
          )}

          <div style={{ marginTop: "16px", paddingTop: "12px", borderTop: "1px solid var(--border-hairline)" }}>
            <div className="field-label">历史作品</div>
            {works.map((w) => (
              <button
                key={w.id}
                type="button"
                className="tree-item"
                data-active={activeWork?.id === w.id}
                onClick={() => void openWork(w.id)}
              >
                {w.title}（{w.work_type} / {w.status}）
              </button>
            ))}
          </div>

          {activeWork && (
            <div style={{ marginTop: "14px", paddingTop: "12px", borderTop: "1px solid var(--border-hairline)" }}>
              <div className="field-label">
                编辑作品源稿（{activeWork.status === "finalized" ? "已定稿只读" : "草稿可编辑"}）
              </div>
              <MarkdownEditor
                value={activeWork.source_md}
                readOnly={activeWork.status === "finalized"}
                onChange={(next) => setActiveWork((prev) => (prev ? { ...prev, source_md: next } : prev))}
              />
              <div style={{ display: "flex", flexWrap: "wrap", gap: "8px", marginTop: "10px" }}>
                {activeWork.status !== "finalized" && (
                  <button type="button" className="btn-subtle" onClick={() => void handleSaveWorkSource()}>
                    保存源稿
                  </button>
                )}
                {activeWork.work_type === "ppt" && (
                  <>
                    {activeWork.status !== "finalized" && (
                      <button type="button" className="btn-primary" onClick={() => void handleReexportPptx()}>
                        Pi 重新导出 PPTX
                      </button>
                    )}
                    {activeWork.pptx_path && (
                      <a
                        className="link-action"
                        href={apiClient.downloadUrl(`/api/v1/works/${activeWork.id}/download/pptx`)}
                        style={{ alignSelf: "center" }}
                      >
                        下载 deck.pptx
                      </a>
                    )}
                  </>
                )}
                {activeWork.status !== "finalized" && (
                  <button type="button" className="link-action" onClick={() => void handleFinalizeWork()}>
                    定稿冻结
                  </button>
                )}
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
