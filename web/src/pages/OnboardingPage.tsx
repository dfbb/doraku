import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import { MarkdownEditor } from "../components/MarkdownEditor";
import { OnboardingWizardFlow } from "../components/OnboardingWizardFlow";

interface DraftItem {
  exists: boolean;
  rel_path: string;
  status: string;
  body: string;
}

interface OnboardingPageProps {
  onOpenQuote: (docId: string, anchor: string) => void;
  onNavigateProgress?: () => void;
}

const DRAFT_STAGE_NOTES: Record<"methodology" | "worldview" | "focus", string> = {
  methodology: "阶段 A：导入个人文档目录后自动归纳生成",
  worldview: "阶段 A：导入个人文档目录后自动归纳生成",
  focus: "阶段 B：完成媒体抓取后结合近期关注线索自动生成",
};

export function OnboardingPage({ onOpenQuote, onNavigateProgress }: OnboardingPageProps) {
  const [drafts, setDrafts] = useState<Record<string, DraftItem>>({});
  const [activeDraft, setActiveDraft] = useState<"methodology" | "worldview" | "focus">("methodology");
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  async function loadDrafts() {
    try {
      const d = await apiClient.get<Record<string, DraftItem>>("/api/v1/onboarding/drafts");
      setDrafts(d);
      setErrorMsg("");
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  useEffect(() => {
    void loadDrafts();
  }, []);

  async function handleSaveDraft() {
    const cur = drafts[activeDraft];
    if (!cur) return;
    try {
      await apiClient.put(`/api/v1/onboarding/drafts/${activeDraft}`, { body: cur.body });
      setStatusMsg(`已保存草案 ${activeDraft}`);
      setErrorMsg("");
      await loadDrafts();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleConfirmDraft() {
    try {
      await apiClient.post(`/api/v1/onboarding/drafts/${activeDraft}/confirm`);
      setStatusMsg(`已确认正式生效：${activeDraft}`);
      setErrorMsg("");
      await loadDrafts();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleConfirmAll() {
    try {
      await apiClient.post("/api/v1/onboarding/drafts/all/confirm");
      setStatusMsg("已确认全部已生成的个人基础档案生效。");
      setErrorMsg("");
      await loadDrafts();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  const currentDraft = drafts[activeDraft];
  const citedRefs = Array.from(
    (currentDraft?.body ?? "").matchAll(/\[\[([A-Za-z0-9_-]+)@v\d+#([^\]]+)\]\]/g),
  );

  return (
    <div className="workspace" style={{ display: "flex", flexDirection: "column", gap: "20px" }}>
      <OnboardingWizardFlow
        mode="manage"
        onCompleteToProgress={() => {
          if (onNavigateProgress) {
            onNavigateProgress();
          } else {
            window.history.pushState({}, "", "/progress");
          }
        }}
        onDraftsUpdated={() => void loadDrafts()}
      />

      <section className="surface">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap", marginBottom: "10px" }}>
          <div>
            <h2 className="section-heading" style={{ margin: 0 }}>
              三份个人基础档案草案审阅与确认
            </h2>
            <p style={{ margin: "4px 0 0", fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
              方法论与世界观在「第 1 步个人目录导入」后即时生成（阶段 A）；当前关注四象限在「第 3 步媒体抓取」完成后生成（阶段 B）。
            </p>
          </div>
          <div className="segmented" role="group" aria-label="草案切换">
            {(
              [
                ["methodology", "方法论"],
                ["worldview", "世界观"],
                ["focus", "当前关注"],
              ] as const
            ).map(([key, label]) => {
              const st = drafts[key]?.status ?? "missing";
              return (
                <button
                  key={key}
                  type="button"
                  aria-pressed={activeDraft === key}
                  onClick={() => setActiveDraft(key)}
                >
                  {label}
                  {st === "confirmed" ? " ✓" : ""}
                </button>
              );
            })}
          </div>
        </div>

        {statusMsg && (
          <div className="notice-banner" data-tone="ok" role="status">
            {statusMsg}
          </div>
        )}
        {errorMsg && (
          <div className="notice-banner" data-tone="err" role="alert">
            {errorMsg}
          </div>
        )}

        <div className="meta-line">
          <span>路径：{currentDraft?.rel_path ?? ""}</span>
          <span>状态：{currentDraft?.status ?? "missing"}</span>
          <span>生成时机：{DRAFT_STAGE_NOTES[activeDraft]}</span>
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

        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", flexWrap: "wrap", marginTop: "12px" }}>
          <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
            <button type="button" className="btn-subtle" onClick={() => void handleSaveDraft()}>
              保存修改
            </button>
            <button type="button" className="btn-subtle" onClick={() => void handleConfirmAll()}>
              全部确认生效
            </button>
          </div>
          <button
            type="button"
            className="btn-primary"
            disabled={!currentDraft?.exists}
            onClick={() => void handleConfirmDraft()}
          >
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
  );
}
