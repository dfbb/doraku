import { useCallback, useEffect, useState } from "react";
import { apiClient } from "../api/client";
import { OnboardingWizardFlow } from "../components/OnboardingWizardFlow";
import {
  ProfileCardList,
  type ProfileCardDraft,
  type ProfileCardItem,
} from "../components/ProfileCardList";

interface ProfileDraftData {
  kind: "methodology" | "worldview" | "focus";
  exists: boolean;
  status: string;
  title: string;
  items: ProfileCardItem[];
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

export function OnboardingPage({ onNavigateProgress }: OnboardingPageProps) {
  const [profiles, setProfiles] = useState<Partial<Record<"methodology" | "worldview" | "focus", ProfileDraftData>>>({});
  const [activeDraft, setActiveDraft] = useState<"methodology" | "worldview" | "focus">("methodology");
  const [addSignal, setAddSignal] = useState(0);
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  const loadProfiles = useCallback(async () => {
    try {
      const [m, w, f] = await Promise.all([
        apiClient.get<ProfileDraftData>("/api/v1/wiki/profile/methodology"),
        apiClient.get<ProfileDraftData>("/api/v1/wiki/profile/worldview"),
        apiClient.get<ProfileDraftData>("/api/v1/wiki/profile/focus"),
      ]);
      setProfiles({ methodology: m, worldview: w, focus: f });
      setErrorMsg("");
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }, []);

  useEffect(() => {
    void loadProfiles();
  }, [loadProfiles]);

  async function handleAdd(draft: ProfileCardDraft & { after_id?: string | null }) {
    await apiClient.post(`/api/v1/wiki/profile/${activeDraft}/items`, draft);
    setStatusMsg("已新增条目并提交本地 Git。");
    await loadProfiles();
  }

  async function handleUpdate(id: string, draft: ProfileCardDraft) {
    await apiClient.put(`/api/v1/wiki/profile/${activeDraft}/items/${encodeURIComponent(id)}`, draft);
    setStatusMsg("已保存条目修改。");
    await loadProfiles();
  }

  async function handleDelete(id: string) {
    await apiClient.requestJson(`/api/v1/wiki/profile/${activeDraft}/items/${encodeURIComponent(id)}`, {
      method: "DELETE",
    });
    setStatusMsg("已删除条目。");
    await loadProfiles();
  }

  async function handleConfirmDraft() {
    try {
      await apiClient.post(`/api/v1/onboarding/drafts/${activeDraft}/confirm`);
      setStatusMsg(`已确认正式生效：${activeDraft}`);
      setErrorMsg("");
      await loadProfiles();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  async function handleConfirmAll() {
    try {
      await apiClient.post("/api/v1/onboarding/drafts/all/confirm");
      setStatusMsg("已确认全部已生成的个人基础档案生效。");
      setErrorMsg("");
      await loadProfiles();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  const currentProfile = profiles[activeDraft];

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
        onDraftsUpdated={() => void loadProfiles()}
      />

      <section className="surface">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap", marginBottom: "10px" }}>
          <div>
            <h2 className="section-heading" style={{ margin: 0 }}>
              三份个人基础档案卡片审阅与确认
            </h2>
            <p style={{ margin: "4px 0 0", fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
              方法论与世界观在「第 1 步个人目录导入」后即时生成（阶段 A）；我目前关注的问题在「第 3 步媒体抓取」完成后生成（阶段 B）。
            </p>
          </div>
          <div className="segmented" role="group" aria-label="档案切换">
            {(
              [
                ["methodology", "方法论"],
                ["worldview", "世界观"],
                ["focus", "关注问题"],
              ] as const
            ).map(([key, label]) => {
              const st = profiles[key]?.status ?? "missing";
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

        <div className="meta-line" style={{ justifyContent: "space-between", alignItems: "center" }}>
          <div style={{ display: "flex", gap: "12px", flexWrap: "wrap" }}>
            <span>状态：{currentProfile?.status ?? "missing"}</span>
            <span>条目数：{currentProfile?.items.length ?? 0}</span>
            <span>生成时机：{DRAFT_STAGE_NOTES[activeDraft]}</span>
          </div>
          <button type="button" className="btn-subtle" onClick={() => setAddSignal((n) => n + 1)}>
            + 新增条目
          </button>
        </div>

        <ProfileCardList
          kind={activeDraft}
          items={currentProfile?.items ?? []}
          externalAddSignal={addSignal}
          onAdd={handleAdd}
          onUpdate={handleUpdate}
          onDelete={handleDelete}
        />

        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "10px", flexWrap: "wrap", marginTop: "14px" }}>
          <button type="button" className="btn-subtle" onClick={() => void handleConfirmAll()}>
            全部确认生效
          </button>
          <button
            type="button"
            className="btn-primary"
            disabled={!currentProfile?.exists}
            onClick={() => void handleConfirmDraft()}
          >
            确认此档案生效
          </button>
        </div>
      </section>
    </div>
  );
}
