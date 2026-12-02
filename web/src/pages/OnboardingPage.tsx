import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import { MarkdownEditor } from "../components/MarkdownEditor";

interface DraftItem {
  exists: boolean;
  rel_path: string;
  status: string;
  body: string;
}

interface PluginInfo {
  id: string;
  display_name: string;
  stage: string;
  status: string;
}

interface OnboardingPageProps {
  onOpenQuote: (docId: string, anchor: string) => void;
}

export function OnboardingPage({ onOpenQuote }: OnboardingPageProps) {
  const [ownerNames, setOwnerNames] = useState("");
  const [urlInput, setUrlInput] = useState("");
  const [importAsSkill, setImportAsSkill] = useState(false);
  const [isSelf, setIsSelf] = useState(true);
  const [sourceType, setSourceType] = useState("auto");
  const [drafts, setDrafts] = useState<Record<string, DraftItem>>({});
  const [activeDraft, setActiveDraft] = useState<"methodology" | "worldview" | "focus">("methodology");
  const [plugins, setPlugins] = useState<PluginInfo[]>([]);
  const [statusMsg, setStatusMsg] = useState("");

  async function loadAll() {
    const [cfg, d, pl] = await Promise.all([
      apiClient.get<{ owner_names: string[] }>("/api/v1/config"),
      apiClient.get<Record<string, DraftItem>>("/api/v1/onboarding/drafts"),
      apiClient.get<PluginInfo[]>("/api/v1/plugins"),
    ]);
    setOwnerNames((cfg.owner_names ?? []).join(", "));
    setDrafts(d);
    setPlugins(pl);
  }

  useEffect(() => {
    void loadAll();
  }, []);

  async function saveOwnerNames() {
    const names = ownerNames
      .split(/[,，]/)
      .map((s) => s.trim())
      .filter(Boolean);
    await apiClient.patch("/api/v1/config", { owner_names: names });
    setStatusMsg(`已保存本人姓名与别名：${names.join("、")}`);
  }

  async function handleFileUpload(files: FileList | null) {
    if (!files || files.length === 0) return;
    let count = 0;
    for (const file of Array.from(files)) {
      const form = new FormData();
      form.append("file", file);
      form.append("is_self", String(isSelf));
      form.append("import_as_skill", String(importAsSkill));
      if (sourceType !== "auto") {
        form.append("source_type", sourceType);
      }
      await apiClient.upload("/api/v1/onboarding/upload", form);
      count += 1;
    }
    setStatusMsg(`已导入 ${count} 份文档至个人知识库。`);
  }

  async function handleOpmlUpload(files: FileList | null) {
    if (!files || files.length === 0) return;
    const form = new FormData();
    form.append("file", files[0]);
    const res = await apiClient.upload<{ added: number; deduplicated: number }>(
      "/api/v1/onboarding/opml",
      form,
    );
    setStatusMsg(`OPML 导入完成：新增 ${res.added} 条订阅源，跳过重复 ${res.deduplicated} 条。`);
  }

  async function handleUrlImport() {
    if (!urlInput.trim()) return;
    const res = await apiClient.post<{ doc_id: string }>("/api/v1/onboarding/url", {
      url: urlInput.trim(),
    });
    setUrlInput("");
    setStatusMsg(`链接已抓取并归档：${res.doc_id}`);
  }

  async function handleStartColdStart() {
    const res = await apiClient.post<{ job_id: string }>("/api/v1/onboarding/start");
    setStatusMsg(`已触发后台冷启动双轨任务（${res.job_id}），可在右上角任务抽屉查看实时进度。`);
    window.setTimeout(() => void loadAll(), 1500);
  }

  async function handleSaveDraft() {
    const cur = drafts[activeDraft];
    if (!cur) return;
    await apiClient.put(`/api/v1/onboarding/drafts/${activeDraft}`, { body: cur.body });
    setStatusMsg(`已保存草案 ${activeDraft}`);
  }

  async function handleConfirmDraft() {
    await apiClient.post(`/api/v1/onboarding/drafts/${activeDraft}/confirm`);
    setStatusMsg(`已确认正式生效：${activeDraft}`);
    void loadAll();
  }

  const currentDraft = drafts[activeDraft];
  const citedRefs = Array.from(
    (currentDraft?.body ?? "").matchAll(/\[\[([A-Za-z0-9_-]+)@v\d+#([^\]]+)\]\]/g),
  );

  return (
    <div className="workspace">
      <h1 className="page-title">冷启动导入与个人档案确认</h1>
      {statusMsg && (
        <p style={{ color: "var(--accent)", margin: "0 0 16px", fontWeight: 500 }}>{statusMsg}</p>
      )}

      <div className="split-equal">
        <section className="surface">
          <h2 className="section-heading">个人语料与订阅导入</h2>

          <div className="field-group">
            <label className="field-label" htmlFor="owner-names">
              本人姓名与别名（用于访谈速记严格区分本人发言与主持人提问）
            </label>
            <div style={{ display: "flex", gap: "8px" }}>
              <input
                id="owner-names"
                className="input"
                value={ownerNames}
                placeholder="例如：方汉, Han"
                onChange={(e) => setOwnerNames(e.target.value)}
              />
              <button type="button" className="btn-subtle" onClick={() => void saveOwnerNames()}>
                保存
              </button>
            </div>
          </div>

          <div className="field-group">
            <label className="field-label" htmlFor="personal-files">
              上传演讲、采访、思考笔记、PDF/EPUB 或写作规范
            </label>
            <div style={{ display: "flex", flexWrap: "wrap", gap: "14px", alignItems: "center", marginBottom: "8px", fontSize: "var(--text-sm)" }}>
              <label>
                <input
                  type="checkbox"
                  checked={isSelf}
                  onChange={(e) => setIsSelf(e.target.checked)}
                />{" "}
                本人公开表达（进入冷启动三草案归纳）
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={importAsSkill}
                  onChange={(e) => setImportAsSkill(e.target.checked)}
                />{" "}
                同时导入为创作 Skill
              </label>
              <select
                className="select"
                style={{ width: "170px" }}
                aria-label="材料类型"
                value={sourceType}
                onChange={(e) => setSourceType(e.target.value)}
              >
                <option value="auto">自动识别类型</option>
                <option value="personal_interview">个人采访/访谈速记</option>
                <option value="personal_speech">个人演讲/分享稿</option>
                <option value="personal_note">个人思考/世界观</option>
                <option value="upload">外部上传资料</option>
              </select>
            </div>
            <input
              id="personal-files"
              type="file"
              multiple
              onChange={(e) => void handleFileUpload(e.target.files)}
            />
          </div>

          <div className="field-group">
            <label className="field-label" htmlFor="opml-file">
              导入 RSS 订阅列表（OPML）
            </label>
            <input
              id="opml-file"
              type="file"
              accept=".opml,.xml"
              onChange={(e) => void handleOpmlUpload(e.target.files)}
            />
          </div>

          <div className="field-group">
            <label className="field-label" htmlFor="url-paste">
              粘贴文章链接立即归档
            </label>
            <div style={{ display: "flex", gap: "8px" }}>
              <input
                id="url-paste"
                className="input"
                placeholder="https://..."
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
              />
              <button type="button" className="btn-subtle" onClick={() => void handleUrlImport()}>
                抓取
              </button>
            </div>
          </div>

          <div style={{ marginTop: "18px", paddingTop: "14px", borderTop: "1px solid var(--border-hairline)" }}>
            <button type="button" className="btn-primary" onClick={() => void handleStartColdStart()}>
              启动冷启动三草案归纳与 RSS 初筛
            </button>
          </div>

          <div style={{ marginTop: "22px", paddingTop: "14px", borderTop: "1px solid var(--border-hairline)" }}>
            <h3 style={{ margin: "0 0 8px", fontSize: "var(--text-body)" }}>来源插件状态（含 M2 平台占位）</h3>
            <div style={{ fontSize: "var(--text-sm)" }}>
              {plugins.map((p) => (
                <div
                  key={p.id}
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    padding: "5px 0",
                    borderBottom: "1px solid var(--border-hairline)",
                  }}
                >
                  <span>
                    {p.display_name}（{p.stage}）
                  </span>
                  <span className={p.status === "ready" || p.status === "healthy" ? "status-ok" : "status-warn"}>
                    {p.status}
                  </span>
                </div>
              ))}
            </div>
          </div>
        </section>

        <section className="surface">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "12px" }}>
            <h2 className="section-heading" style={{ margin: 0 }}>
              三份个人基础档案草案
            </h2>
            <div className="segmented" role="group" aria-label="草案切换">
              {(
                [
                  ["methodology", "方法论"],
                  ["worldview", "世界观"],
                  ["focus", "当前关注"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  aria-pressed={activeDraft === key}
                  onClick={() => setActiveDraft(key)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>

          <div className="meta-line">
            <span>路径：{currentDraft?.rel_path ?? ""}</span>
            <span>状态：{currentDraft?.status ?? "未生成"}</span>
          </div>

          <MarkdownEditor
            value={currentDraft?.body ?? ""}
            onChange={(next) =>
              setDrafts((prev) => ({
                ...prev,
                [activeDraft]: {
                  ...(prev[activeDraft] ?? { exists: true, rel_path: "", status: "draft", body: "" }),
                  body: next,
                },
              }))
            }
          />

          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginTop: "12px" }}>
            <button type="button" className="btn-subtle" onClick={() => void handleSaveDraft()}>
              保存修改
            </button>
            <button type="button" className="btn-primary" onClick={() => void handleConfirmDraft()}>
              确认此档案生效
            </button>
          </div>

          {citedRefs.length > 0 && (
            <div style={{ marginTop: "16px", paddingTop: "12px", borderTop: "1px solid var(--border-hairline)" }}>
              <div className="field-label">草案引用的本人原话锚点（点击回跳定位）</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "8px" }}>
                {citedRefs.slice(0, 12).map((m, idx) => (
                  <button
                    key={`${m[1]}-${m[2]}-${idx}`}
                    type="button"
                    className="link-action"
                    onClick={() => onOpenQuote(m[1], m[2])}
                  >
                    {m[1]}#{m[2]}
                  </button>
                ))}
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
