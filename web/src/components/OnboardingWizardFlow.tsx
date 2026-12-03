import { useEffect, useRef, useState } from "react";
import { apiClient } from "../api/client";

export interface CredentialStatus {
  platform: string;
  source?: string;
  total_count?: number;
  valid_count: number;
  expired_count: number;
  has_auth: boolean;
  auth_keys_present?: string[];
}

export interface PluginInfo {
  id: string;
  plugin_id?: string;
  display_name: string;
  stage: string;
  enabled: boolean;
  status: string;
  message?: string;
  config?: Record<string, unknown>;
}

export interface WizardStatusResponse {
  wizard_completed: boolean;
  first_run: boolean;
  wizard_step: number;
  personal_docs_dir: string;
  owner_names: string[];
  counts: {
    personal_docs: number;
    external_docs: number;
    rss_sources: number;
    rss_entries: number;
  };
  drafts: Record<string, { exists: boolean; rel_path: string; status: string }>;
  cookie_statuses: Record<string, CredentialStatus>;
  agent_reach_browser: {
    available: boolean;
    display_available: boolean;
    chrome_found: boolean;
    status: string;
    hint: string;
  };
  latest_run: {
    run_id: string | null;
    kind: string;
    status: string;
    current_stage: string;
  };
}

interface DirPreviewResponse {
  path: string;
  total_files: number;
  categories: Record<string, number>;
  preview: Array<{ rel_path: string; source_type: string; size_bytes: number }>;
  truncated: boolean;
}

interface RssSourcesResponse {
  total: number;
  items: Array<{
    id: string;
    name: string;
    url: string;
    enabled: boolean;
    health_status: string;
    last_error: string;
    last_synced_at: string | null;
    entry_count: number;
  }>;
}

interface PipelineStageSnapshot {
  stage: string;
  label: string;
  mode: string;
  status: string;
  done: number;
  total: number;
  failed: number;
  phase?: string;
}

interface PipelineStatusSnapshot {
  run_id: string | null;
  kind: string;
  status: string;
  current_stage: string;
  error_msg: string;
  stages: PipelineStageSnapshot[];
  compile?: {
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
    llm?: {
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
    };
  };
}

interface AgentReachLoginResponse {
  ok: boolean;
  available: boolean;
  display_available: boolean;
  chrome_found: boolean;
  status: string;
  hint: string;
  platform: string;
  opened_url: string | null;
}

interface AgentReachSyncResponse {
  ok: boolean;
  platform: string;
  source: string;
  imported_count: number;
  cookie_status: CredentialStatus;
  plugin_status: { plugin_id: string; status: string; message: string } | null;
  statuses: Record<string, CredentialStatus>;
}

export interface OnboardingWizardFlowProps {
  mode: "wizard" | "manage";
  onCompleteToProgress: () => void;
  onSkipWizard?: () => void;
  onDraftsUpdated?: () => void;
  initialWizard?: WizardStatusResponse | null;
}

export const SUPPORTED_PERSONAL_EXTS = [".md", ".markdown", ".txt", ".pdf", ".epub"] as const;
const IGNORED_PATH_PARTS = new Set(["node_modules", "__pycache__", ".git"]);

export const STEP3_CHANNEL_ORDER = ["zhihu", "weibo", "x", "youtube", "hackernews", "active_search"] as const;
const SOCIAL_PLATFORMS = new Set(["zhihu", "weibo", "x", "youtube", "hackernews"]);
const CHANNEL_FALLBACK_NAMES: Record<string, { display_name: string; stage: string }> = {
  zhihu: { display_name: "知乎收藏", stage: "M2" },
  weibo: { display_name: "微博收藏", stage: "M2" },
  x: { display_name: "X / Twitter 书签", stage: "M2" },
  youtube: { display_name: "YouTube 收藏", stage: "M2" },
  hackernews: { display_name: "Hacker News 收藏", stage: "M2" },
  active_search: { display_name: "主动搜索（GitHub / arXiv / X）", stage: "M2" },
};

const BOOKMARK_CONFIG_HINTS: Record<string, { field: string; label: string; placeholder: string }> = {
  zhihu: { field: "collection_ids", label: "收藏夹 ID（逗号分隔）", placeholder: "101, 202" },
  youtube: { field: "playlist_ids", label: "播放列表 ID（默认 LL）", placeholder: "LL, WL" },
  hackernews: { field: "username", label: "HN 用户名（公开收藏可免 Cookie）", placeholder: "pg" },
};

const CATEGORY_LABELS: Record<string, string> = {
  personal_interview: "采访/访谈",
  personal_speech: "演讲/分享",
  personal_note: "思考/笔记",
  upload: "书籍/PDF/EPUB",
};

export function isSupportedPersonalFilePath(relPath: string): boolean {
  const normalized = (relPath || "").replace(/\\/g, "/").replace(/^\/+|\/+$/g, "");
  if (!normalized) return false;
  const parts = normalized.split("/").filter(Boolean);
  if (parts.length === 0) return false;
  for (const part of parts) {
    if (part === "." || part === ".." || part.startsWith(".") || IGNORED_PATH_PARTS.has(part)) {
      return false;
    }
  }
  const lower = parts[parts.length - 1].toLowerCase();
  return SUPPORTED_PERSONAL_EXTS.some((ext) => lower.endsWith(ext));
}

export function normalizeUploadRelativePath(file: { webkitRelativePath?: string; name: string }): string {
  const raw = (file.webkitRelativePath || file.name || "document.md")
    .replace(/\\/g, "/")
    .replace(/^\/+|\/+$/g, "");
  return raw || "document.md";
}

export function parseOwnerNamesInput(raw: string): string[] {
  return raw
    .split(/[,，;；\n]+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

export function resolvePipelineSourcesFromPlugins(plugins: PluginInfo[]): string[] {
  const social = plugins
    .filter((p) => p.enabled && p.id !== "active_search" && p.id !== "rss")
    .map((p) => p.id);
  return ["rss", ...social];
}

export function formatCookieBadge(cred?: CredentialStatus): { text: string; tone: "ok" | "warn" | "muted" } {
  if (!cred) {
    return { text: "未登录", tone: "warn" };
  }
  if (cred.has_auth) {
    return { text: `已登录 · ${cred.valid_count} 条有效 Cookie`, tone: "ok" };
  }
  if (cred.expired_count > 0) {
    return { text: `已过期（${cred.expired_count} 条）`, tone: "warn" };
  }
  return { text: "未登录", tone: "warn" };
}

export function getAgentReachButtonLabels(hasAuth?: boolean): {
  loginLabel: string;
  syncLabel: string;
} {
  return hasAuth
    ? { loginLabel: "重新登录", syncLabel: "刷新登录态" }
    : { loginLabel: "使用 Agent-Reach 登录", syncLabel: "同步登录态" };
}

function formatStageAChip(
  wizard: WizardStatusResponse | null,
  pipeline: PipelineStatusSnapshot | null,
): { text: string; tone: "ok" | "warn" | "accent" | "muted" } {
  if (pipeline && pipeline.status === "running") {
    const imp = pipeline.stages.find((s) => s.stage === "import_personal");
    const core = pipeline.stages.find((s) => s.stage === "draft_me_core");
    if (imp && imp.status === "running") {
      return { text: `正在导入个人文档 ${imp.done}/${imp.total}`, tone: "accent" };
    }
    if (core && core.status === "running") {
      const progressText = core.total > 0 ? ` ${core.done}/${core.total}` : "";
      const phaseText = core.phase ? ` · ${core.phase}` : "";
      return { text: `阶段 A：方法论与世界观编译中${progressText}${phaseText}`, tone: "accent" };
    }
    return { text: `后台处理中（${pipeline.current_stage || "running"}）`, tone: "accent" };
  }
  const meth = wizard?.drafts?.methodology;
  const world = wizard?.drafts?.worldview;
  if (meth?.exists && world?.exists) {
    if (meth.status === "confirmed" && world.status === "confirmed") {
      return { text: "阶段 A 已确认生效（方法论 & 世界观）", tone: "ok" };
    }
    return { text: "阶段 A 草案已生成（方法论 & 世界观）", tone: "ok" };
  }
  if ((wizard?.counts.personal_docs ?? 0) > 0) {
    return { text: `已导入 ${wizard?.counts.personal_docs ?? 0} 篇个人文档`, tone: "muted" };
  }
  return { text: "尚未导入个人目录", tone: "muted" };
}

export function OnboardingWizardFlow({
  mode,
  onCompleteToProgress,
  onSkipWizard,
  onDraftsUpdated,
  initialWizard = null,
}: OnboardingWizardFlowProps) {
  const [step, setStep] = useState<1 | 2 | 3>(() => {
    if (mode === "wizard" && initialWizard?.wizard_step) {
      const s = initialWizard.wizard_step;
      if (s === 2 || s === 3) return s;
    }
    return 1;
  });

  const [wizard, setWizard] = useState<WizardStatusResponse | null>(initialWizard);
  const [ownerNames, setOwnerNames] = useState(() => (initialWizard?.owner_names ?? []).join(", "));
  const [personalDirPath, setPersonalDirPath] = useState(() => initialWizard?.personal_docs_dir ?? "");
  const [dirPreview, setDirPreview] = useState<DirPreviewResponse | null>(null);
  const [activeRunId, setActiveRunId] = useState<string | null>(initialWizard?.latest_run?.run_id ?? null);
  const [pipelineStatus, setPipelineStatus] = useState<PipelineStatusSnapshot | null>(null);

  const [rssSources, setRssSources] = useState<RssSourcesResponse>({ total: 0, items: [] });
  const [opmlSummary, setOpmlSummary] = useState<string>("");
  const [urlInput, setUrlInput] = useState("");

  const [isSelf, setIsSelf] = useState(true);
  const [importAsSkill, setImportAsSkill] = useState(false);
  const [sourceType, setSourceType] = useState("auto");

  const [plugins, setPlugins] = useState<PluginInfo[]>([]);
  const [credStatus, setCredStatus] = useState<Record<string, CredentialStatus>>(
    initialWizard?.cookie_statuses ?? {},
  );
  const [pluginConfigInputs, setPluginConfigInputs] = useState<Record<string, string>>({});
  const [platformFeedback, setPlatformFeedback] = useState<
    Record<string, { tone: "info" | "ok" | "warn" | "err"; text: string }>
  >({});

  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [statusMsg, setStatusMsg] = useState("");
  const [errorMsg, setErrorMsg] = useState("");

  const folderInputRef = useRef<HTMLInputElement | null>(null);
  const hydratedInitialRef = useRef(false);

  async function refreshAll(overrideRunId?: string | null) {
    try {
      const [wiz, rss, pl, creds] = await Promise.all([
        apiClient.get<WizardStatusResponse>("/api/v1/onboarding/wizard"),
        apiClient.get<RssSourcesResponse>("/api/v1/onboarding/rss-sources"),
        apiClient.get<PluginInfo[]>("/api/v1/plugins"),
        apiClient.get<Record<string, CredentialStatus>>("/api/v1/credentials/status"),
      ]);
      setWizard(wiz);
      if (!hydratedInitialRef.current) {
        hydratedInitialRef.current = true;
        setOwnerNames((prev) => prev || (wiz.owner_names ?? []).join(", "));
        setPersonalDirPath((prev) => prev || wiz.personal_docs_dir || "");
        if (mode === "wizard" && (wiz.wizard_step === 1 || wiz.wizard_step === 2 || wiz.wizard_step === 3)) {
          setStep(wiz.wizard_step);
        }
      }
      setRssSources(rss);
      setPlugins(pl);
      setCredStatus(creds);

      setPluginConfigInputs((prev) => {
        const next: Record<string, string> = { ...prev };
        for (const p of pl) {
          if (next[p.id] !== undefined) continue;
          const hint = BOOKMARK_CONFIG_HINTS[p.id];
          if (!hint) continue;
          const val = p.config?.[hint.field];
          next[p.id] = Array.isArray(val) ? val.join(", ") : String(val ?? "");
        }
        return next;
      });

      const targetRunId = overrideRunId ?? activeRunId ?? wiz.latest_run?.run_id;
      if (targetRunId) {
        setActiveRunId(targetRunId);
        try {
          const st = await apiClient.get<PipelineStatusSnapshot>(
            `/api/v1/pipeline/status?run_id=${encodeURIComponent(targetRunId)}`,
          );
          setPipelineStatus(st);
        } catch {
          // ignore if run no longer exists
        }
      }
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  useEffect(() => {
    void refreshAll();
  }, []);

  useEffect(() => {
    if (!activeRunId) return;
    const isRunning = pipelineStatus?.status === "running" || wizard?.latest_run?.status === "running";
    if (!isRunning) return;

    const timer = window.setInterval(() => {
      void (async () => {
        try {
          const [st, wiz] = await Promise.all([
            apiClient.get<PipelineStatusSnapshot>(
              `/api/v1/pipeline/status?run_id=${encodeURIComponent(activeRunId)}`,
            ),
            apiClient.get<WizardStatusResponse>("/api/v1/onboarding/wizard"),
          ]);
          setPipelineStatus(st);
          setWizard(wiz);
          if (st.status !== "running") {
            onDraftsUpdated?.();
          }
        } catch {
          // ignore transient poll error
        }
      })();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [activeRunId, pipelineStatus?.status, wizard?.latest_run?.status]);

  function goToStep(nextStep: 1 | 2 | 3) {
    setStep(nextStep);
    setErrorMsg("");
    if (mode === "wizard") {
      void apiClient
        .post("/api/v1/onboarding/wizard/state", { wizard_step: nextStep })
        .catch(() => undefined);
    }
  }

  async function saveOwnerNames() {
    setBusyAction("save-owners");
    setErrorMsg("");
    try {
      const names = parseOwnerNamesInput(ownerNames);
      await apiClient.patch("/api/v1/config", { owner_names: names });
      setStatusMsg(names.length ? `已保存本人姓名与别名：${names.join("、")}` : "已清空本人姓名配置。");
      await refreshAll();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleFolderUpload(files: FileList | null) {
    if (!files || files.length === 0) return;
    setErrorMsg("");
    const allFiles = Array.from(files);
    const matched = allFiles
      .map((file) => ({ file, relPath: normalizeUploadRelativePath(file) }))
      .filter(({ relPath }) => isSupportedPersonalFilePath(relPath));

    if (matched.length === 0) {
      setErrorMsg("所选文件夹中未找到支持的个人文稿（支持 .md / .markdown / .txt / .pdf / .epub）。");
      return;
    }

    setBusyAction("folder-upload");
    try {
      const form = new FormData();
      for (const item of matched) {
        form.append("files", item.file);
        form.append("relative_paths", item.relPath);
      }
      form.append("owner_names", JSON.stringify(parseOwnerNamesInput(ownerNames)));

      const res = await apiClient.upload<{ run_id: string; staged_files: number }>(
        "/api/v1/onboarding/personal-dir/upload",
        form,
      );
      setActiveRunId(res.run_id);
      setStatusMsg(
        `已上传 ${res.staged_files} 份文稿并启动后台导入与阶段 A 归纳（任务 ${res.run_id}）。你可直接点击「下一步」继续配置，无需等待归纳完成。`,
      );
      if (folderInputRef.current) {
        folderInputRef.current.value = "";
      }
      await refreshAll(res.run_id);
      onDraftsUpdated?.();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handlePreviewPersonalDir() {
    const trimmed = personalDirPath.trim();
    if (!trimmed) {
      setErrorMsg("请先输入宿主机个人文档目录路径。");
      return;
    }
    setBusyAction("dir-preview");
    setErrorMsg("");
    try {
      const res = await apiClient.post<DirPreviewResponse>("/api/v1/onboarding/personal-dir/preview", {
        path: trimmed,
      });
      setDirPreview(res);
      setStatusMsg(`目录扫描完成：共发现 ${res.total_files} 份支持的个人文稿。`);
    } catch (err) {
      setDirPreview(null);
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleImportPersonalDir() {
    const trimmed = personalDirPath.trim();
    if (!trimmed) {
      setErrorMsg("请先输入宿主机个人文档目录路径。");
      return;
    }
    setBusyAction("dir-import");
    setErrorMsg("");
    try {
      const names = parseOwnerNamesInput(ownerNames);
      const res = await apiClient.post<{ run_id: string; status: string }>(
        "/api/v1/onboarding/personal-dir/import",
        {
          path: trimmed,
          owner_names: names,
        },
      );
      setActiveRunId(res.run_id);
      setStatusMsg(
        `已启动宿主机目录递归导入与阶段 A 归纳（任务 ${res.run_id}）。可随时进入第 2 步。`,
      );
      await refreshAll(res.run_id);
      onDraftsUpdated?.();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleSingleFilesUpload(files: FileList | null) {
    if (!files || files.length === 0) return;
    setBusyAction("single-upload");
    setErrorMsg("");
    try {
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
      setStatusMsg(`已手动导入 ${count} 份文件。`);
      await refreshAll();
      onDraftsUpdated?.();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleOpmlUpload(files: FileList | null) {
    if (!files || files.length === 0) return;
    setBusyAction("opml");
    setErrorMsg("");
    try {
      const form = new FormData();
      form.append("file", files[0]);
      const res = await apiClient.upload<{ added: number; deduplicated: number }>(
        "/api/v1/onboarding/opml",
        form,
      );
      const summary = `OPML 导入完成：新增 ${res.added} 条订阅源，跳过重复 ${res.deduplicated} 条。`;
      setOpmlSummary(summary);
      setStatusMsg(summary);
      await refreshAll();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleUrlImport() {
    const trimmed = urlInput.trim();
    if (!trimmed) return;
    setBusyAction("url");
    setErrorMsg("");
    try {
      const res = await apiClient.post<{ doc_id: string }>("/api/v1/onboarding/url", {
        url: trimmed,
      });
      setUrlInput("");
      setStatusMsg(`链接已抓取并归档：${res.doc_id}`);
      await refreshAll();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleCookieUpload(files: FileList | null) {
    if (!files || files.length === 0) return;
    setBusyAction("cookies");
    setErrorMsg("");
    try {
      const form = new FormData();
      form.append("file", files[0]);
      const res = await apiClient.upload<{
        imported: Record<string, number>;
        statuses: Record<string, CredentialStatus>;
      }>("/api/v1/credentials/cookies/upload", form);
      const summary = Object.entries(res.imported)
        .filter(([, cnt]) => cnt > 0)
        .map(([k, cnt]) => `${k}: ${cnt}`)
        .join(" / ");
      setCredStatus(res.statuses);
      setStatusMsg(`Cookie 导入完成（仅存放于 0600 私密目录）：${summary || "未匹配到平台条目"}`);
      await refreshAll();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function togglePluginEnabled(pluginId: string, nextEnabled: boolean) {
    setErrorMsg("");
    try {
      await apiClient.patch(`/api/v1/plugins/${pluginId}`, { enabled: nextEnabled });
      await refreshAll();
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    }
  }

  async function savePluginConfig(pluginId: string) {
    const hint = BOOKMARK_CONFIG_HINTS[pluginId];
    if (!hint) return;
    const raw = (pluginConfigInputs[pluginId] ?? "").trim();
    const value =
      hint.field === "username"
        ? raw
        : raw
            .split(/[,，]/)
            .map((s) => s.trim())
            .filter(Boolean);
    setBusyAction(`cfg:${pluginId}`);
    setErrorMsg("");
    try {
      await apiClient.patch(`/api/v1/plugins/${pluginId}/config`, { config: { [hint.field]: value } });
      setPlatformFeedback((prev) => ({
        ...prev,
        [pluginId]: { tone: "ok", text: "配置已保存。" },
      }));
      await refreshAll();
    } catch (err) {
      setPlatformFeedback((prev) => ({
        ...prev,
        [pluginId]: { tone: "err", text: err instanceof Error ? err.message : String(err) },
      }));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleAgentReachLogin(platform: string) {
    setBusyAction(`ar-login:${platform}`);
    setErrorMsg("");
    try {
      const res = await apiClient.post<AgentReachLoginResponse>(
        `/api/v1/credentials/agent-reach/${platform}/login`,
      );
      if (res.status === "launching") {
        setPlatformFeedback((prev) => ({
          ...prev,
          [platform]: {
            tone: "info",
            text: `已在后台启动 Agent-Reach 专用浏览器打开 ${res.opened_url ?? platform}；完成登录后请点击「同步登录态」。`,
          },
        }));
      } else if (res.status === "display_unavailable") {
        setPlatformFeedback((prev) => ({
          ...prev,
          [platform]: {
            tone: "warn",
            text: `当前无图形桌面环境（display_unavailable）：${res.hint}`,
          },
        }));
      } else if (res.status === "setup_required") {
        setPlatformFeedback((prev) => ({
          ...prev,
          [platform]: {
            tone: "warn",
            text: `尚未检测到 Agent-Reach 浏览器（setup_required）：${res.hint}`,
          },
        }));
      } else {
        setPlatformFeedback((prev) => ({
          ...prev,
          [platform]: {
            tone: res.ok ? "info" : "warn",
            text: res.hint || `登录预检状态：${res.status}`,
          },
        }));
      }
    } catch (err) {
      setPlatformFeedback((prev) => ({
        ...prev,
        [platform]: { tone: "err", text: err instanceof Error ? err.message : String(err) },
      }));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleAgentReachSync(platform: string) {
    setBusyAction(`ar-sync:${platform}`);
    setErrorMsg("");
    try {
      const res = await apiClient.post<AgentReachSyncResponse>(
        `/api/v1/credentials/agent-reach/${platform}/sync`,
      );
      setCredStatus(res.statuses);
      if (res.ok || res.imported_count > 0) {
        setPlatformFeedback((prev) => ({
          ...prev,
          [platform]: {
            tone: "ok",
            text: `已从 ${res.source} 同步 ${res.imported_count} 条 Cookie（有效 ${res.cookie_status.valid_count} 条）。`,
          },
        }));
      } else {
        setPlatformFeedback((prev) => ({
          ...prev,
          [platform]: {
            tone: "warn",
            text: `未检测到 ${platform} 的有效登录 Cookie（来源：${res.source}）。请先完成浏览器登录或直接上传 Netscape cookies.txt。`,
          },
        }));
      }
      await refreshAll();
    } catch (err) {
      setPlatformFeedback((prev) => ({
        ...prev,
        [platform]: { tone: "err", text: err instanceof Error ? err.message : String(err) },
      }));
    } finally {
      setBusyAction(null);
    }
  }

  async function diagnosePlugin(pluginId: string) {
    setBusyAction(`diag:${pluginId}`);
    setErrorMsg("");
    try {
      const res = await apiClient.post<{ status: string; message: string }>(
        `/api/v1/plugins/${pluginId}/diagnose`,
      );
      setPlatformFeedback((prev) => ({
        ...prev,
        [pluginId]: {
          tone: res.status === "ready" || res.status === "healthy" ? "ok" : "warn",
          text: `诊断：${res.status}${res.message ? ` — ${res.message}` : ""}`,
        },
      }));
      await refreshAll();
    } catch (err) {
      setPlatformFeedback((prev) => ({
        ...prev,
        [pluginId]: { tone: "err", text: err instanceof Error ? err.message : String(err) },
      }));
    } finally {
      setBusyAction(null);
    }
  }

  async function triggerActiveSearch() {
    setBusyAction("active-search");
    setErrorMsg("");
    try {
      const res = await apiClient.post<{ job_id: string }>("/api/v1/search/active", {});
      setStatusMsg(`已启动 GitHub / arXiv / X 主动搜索任务（${res.job_id}）`);
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyAction(null);
    }
  }

  async function handleCompleteAndStart() {
    setBusyAction("start-pipeline");
    setErrorMsg("");
    try {
      const selectedSources =
        plugins.length > 0 ? resolvePipelineSourcesFromPlugins(plugins) : undefined;
      await apiClient.post<{ run_id: string; status: string }>("/api/v1/pipeline/start", {
        sources: selectedSources,
        mark_wizard_completed: true,
      });
      onCompleteToProgress();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      if (msg.includes("409")) {
        try {
          await apiClient.post("/api/v1/onboarding/wizard/state", { wizard_completed: true });
        } catch {
          // best-effort: redirect to progress even if wizard state update fails
        }
        setStatusMsg("后台抓取与编译任务已在运行中，即将跳转至运行进度视图。");
        onCompleteToProgress();
      } else {
        setErrorMsg(msg);
      }
    } finally {
      setBusyAction(null);
    }
  }

  const stageAChip = formatStageAChip(wizard, pipelineStatus);
  const pluginById = new Map<string, PluginInfo>();
  for (const p of plugins) {
    pluginById.set(p.id, p);
  }

  const step1Done = Boolean(wizard?.drafts?.methodology?.exists && wizard?.drafts?.worldview?.exists);
  const step2Done = rssSources.total > 0;
  const step3Done = Object.values(credStatus).some((c) => c.has_auth);

  return (
    <section className={mode === "wizard" ? "wizard-shell" : ""}>
      <div className="wizard-header">
        <div>
          <h1 className="page-title" style={{ marginBottom: 0 }}>
            {mode === "wizard" ? "欢迎使用 Doraku · 3 步初始化向导" : "来源导入、凭据与全渠道引导"}
          </h1>
          <p className="wizard-subtitle">
            {mode === "wizard"
              ? "依次导入个人表达目录、RSS 订阅与社媒凭据，随即开启增量抓取与知识 Wiki 编译。"
              : "可随时重新导入个人目录、增补 OPML 订阅或刷新各平台 Cookie 登录态。"}
          </p>
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" }}>
          <span className="badge-pill" data-tone={stageAChip.tone}>
            {stageAChip.text}
          </span>
          {mode === "wizard" && onSkipWizard && (
            <button type="button" className="btn-subtle" onClick={onSkipWizard}>
              跳过进入工作区
            </button>
          )}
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

      <nav className="wizard-stepper" aria-label="引导步骤">
        {(
          [
            [1, "1. 个人文档目录", "只读导入并归纳方法论/世界观", step1Done],
            [2, "2. RSS OPML", "导入订阅列表（仅抓标题索引）", step2Done],
            [3, "3. Cookie 与社媒登录", "同步收藏渠道并启动编译", step3Done],
          ] as const
        ).map(([num, title, caption, done]) => (
          <button
            key={num}
            type="button"
            className="wizard-step-btn"
            aria-current={step === num ? "step" : undefined}
            data-done={done ? "true" : "false"}
            onClick={() => goToStep(num)}
          >
            <span className="wizard-step-num">{done && step !== num ? "✓" : num}</span>
            <span>
              <span className="wizard-step-title">{title}</span>
              <span className="wizard-step-caption">{caption}</span>
            </span>
          </button>
        ))}
      </nav>

      {step === 1 && (
        <div className="surface">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap", marginBottom: "12px" }}>
            <h2 className="section-heading" style={{ margin: 0 }}>
              第 1 步：指定初始个人文档目录
            </h2>
            <span className="badge-pill" data-tone={stageAChip.tone}>
              {stageAChip.text}
            </span>
          </div>

          <div className="notice-banner" data-tone="warn">
            <strong>只读导入目录说明：</strong>此处指定的目录<strong>仅作为只读递归导入/上传源目录</strong>（用于扫描个人演讲、采访与思考笔记），<strong>绝不是 Wiki / Vault 存储目录</strong>，也不会改动原目录中的任何文件。
          </div>

          {(() => {
            const impStage = pipelineStatus?.stages.find((s) => s.stage === "import_personal");
            const coreStage = pipelineStatus?.stages.find((s) => s.stage === "draft_me_core");
            const showStageAProgress =
              pipelineStatus?.status === "running" &&
              (impStage?.status === "running" || coreStage?.status === "running");
            if (!showStageAProgress) return null;
            const impTotal = impStage?.total ?? 0;
            const impDone = impStage?.done ?? 0;
            const impPct = impTotal > 0 ? Math.min(100, Math.round((impDone / impTotal) * 100)) : 0;
            const coreTotal = coreStage?.total ?? 0;
            const coreDone = coreStage?.done ?? 0;
            const corePct = coreTotal > 0 ? Math.min(100, Math.round((coreDone / coreTotal) * 100)) : 0;
            const corePhase = coreStage?.phase || pipelineStatus?.compile?.me_core_phase || "";
            return (
              <div className="import-option-box" style={{ marginBottom: "14px" }} aria-label="阶段 A 编译进度">
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                  <strong>阶段 A 实时编译进度（个人导入 & 方法论/世界观归纳）</strong>
                  {corePhase && (
                    <span className="badge-pill" data-tone="accent">
                      {corePhase}
                    </span>
                  )}
                </div>
                <div className="mini-bars-list" style={{ borderTop: "none", paddingTop: 0 }}>
                  {impTotal > 0 && (
                    <div className="mini-bar-row">
                      <span className="mini-bar-label">个人文档导入</span>
                      <div className="hbar-track hbar-track-sm" role="progressbar" aria-label="个人文档导入进度" aria-valuenow={impDone} aria-valuemin={0} aria-valuemax={impTotal}>
                        {impPct > 0 && <div className="hbar-fill-accent" style={{ width: `${impPct}%` }} />}
                        {impStage?.status === "running" && impPct < 100 && <div className="hbar-fill-running hbar-fill-running-accent" />}
                      </div>
                      <span className="mini-bar-count tabular">{impDone}/{impTotal}</span>
                    </div>
                  )}
                  <div className="mini-bar-row">
                    <span className="mini-bar-label">方法论 / 世界观</span>
                    <div className="hbar-track hbar-track-sm" role="progressbar" aria-label="方法论与世界观编译进度" aria-valuenow={coreDone} aria-valuemin={0} aria-valuemax={Math.max(coreTotal, 1)}>
                      {corePct > 0 && <div className="hbar-fill-ok" style={{ width: `${corePct}%` }} />}
                      {coreStage?.status === "running" && corePct < 100 && <div className="hbar-fill-running" />}
                    </div>
                    <span className="mini-bar-count tabular">{coreDone}/{Math.max(coreTotal, 1)}</span>
                  </div>
                </div>
                {pipelineStatus?.compile?.llm && (
                  <div className="meta-line tabular" style={{ marginBottom: 0 }}>
                    <span>模型：{pipelineStatus.compile.llm.model || "—"}</span>
                    <span>
                      TPS：{pipelineStatus.compile.llm.tps > 0 ? `${pipelineStatus.compile.llm.tps.toFixed(1)} tok/s` : "—"}
                    </span>
                    <span>本次：{pipelineStatus.compile.llm.run_total_tokens.toLocaleString("en-US")} tokens</span>
                    <span>历史总计：{pipelineStatus.compile.llm.history_total_tokens.toLocaleString("en-US")} tokens</span>
                  </div>
                )}
              </div>
            );
          })()}

          <div className="field-group">
            <label className="field-label" htmlFor="wizard-owner-names">
              本人姓名与别名（用于访谈速记严格区分本人发言与主持人提问）
            </label>
            <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
              <input
                id="wizard-owner-names"
                className="input"
                style={{ flex: 1, minWidth: "220px" }}
                placeholder="例如：方汉, Han"
                value={ownerNames}
                onChange={(e) => setOwnerNames(e.target.value)}
              />
              <button
                type="button"
                className="btn-subtle"
                disabled={busyAction === "save-owners"}
                onClick={() => void saveOwnerNames()}
              >
                保存姓名
              </button>
            </div>
          </div>

          <div className="import-dual-grid">
            <div className="import-option-box">
              <div>
                <div className="field-label" style={{ marginBottom: "2px" }}>
                  方式 A：浏览器选择文件夹递归上传（跨网 / macOS / Docker）
                </div>
                <p style={{ margin: 0, fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                  保留子目录层级（如 <code>caifang/</code>、<code>speech/</code>、<code>think/</code>），自动过滤至 <code>.md / .markdown / .txt / .pdf / .epub</code>。
                </p>
              </div>
              <input
                ref={(el) => {
                  folderInputRef.current = el;
                  if (el) {
                    el.setAttribute("webkitdirectory", "");
                    el.setAttribute("directory", "");
                  }
                }}
                id="wizard-folder-upload"
                aria-label="选择个人文件夹递归上传"
                type="file"
                multiple
                disabled={busyAction === "folder-upload"}
                onChange={(e) => void handleFolderUpload(e.target.files)}
              />
            </div>

            <div className="import-option-box">
              <div>
                <label className="field-label" htmlFor="wizard-local-dir" style={{ marginBottom: "2px" }}>
                  方式 B：宿主机本地路径递归扫描导入（Linux 本机零拷贝）
                </label>
                <p style={{ margin: 0, fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                  输入运行守护进程所在机器上的绝对路径，先扫描预览文件分类再导入。
                </p>
              </div>
              <input
                id="wizard-local-dir"
                className="input"
                placeholder="/path/to/personal"
                value={personalDirPath}
                onChange={(e) => setPersonalDirPath(e.target.value)}
              />
              <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="btn-subtle"
                  disabled={busyAction === "dir-preview"}
                  onClick={() => void handlePreviewPersonalDir()}
                >
                  {busyAction === "dir-preview" ? "扫描中..." : "扫描预览"}
                </button>
                <button
                  type="button"
                  className="btn-primary"
                  disabled={busyAction === "dir-import"}
                  onClick={() => void handleImportPersonalDir()}
                >
                  {busyAction === "dir-import" ? "导入启动中..." : "导入并归纳方法论与世界观"}
                </button>
              </div>
            </div>
          </div>

          {dirPreview && (
            <div className="notice-banner" data-tone="info">
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px", flexWrap: "wrap", marginBottom: "8px" }}>
                <strong>
                  扫描结果：{dirPreview.path}（共 {dirPreview.total_files} 份文档）
                </strong>
                <div style={{ display: "flex", gap: "6px", flexWrap: "wrap" }}>
                  {Object.entries(dirPreview.categories).map(([cat, cnt]) => (
                    <span key={cat} className="badge-pill" data-tone="accent">
                      {CATEGORY_LABELS[cat] ?? cat}: {cnt}
                    </span>
                  ))}
                </div>
              </div>
              {dirPreview.preview.length > 0 && (
                <div className="rss-preview-list" style={{ maxHeight: "160px" }}>
                  {dirPreview.preview.map((item) => (
                    <div key={item.rel_path} className="rss-preview-row">
                      <span>{item.rel_path}</span>
                      <span style={{ color: "var(--ink-muted)" }}>
                        {CATEGORY_LABELS[item.source_type] ?? item.source_type}
                      </span>
                    </div>
                  ))}
                </div>
              )}
              {dirPreview.truncated && (
                <div style={{ marginTop: "6px", color: "var(--ink-muted)" }}>
                  仅预览前 50 个文件，导入时将处理全部 {dirPreview.total_files} 份。
                </div>
              )}
            </div>
          )}

          <details className="collapsible-box">
            <summary>补充：手动上传单个/多个文件或导入创作 Skill</summary>
            <div style={{ marginTop: "10px", display: "flex", flexDirection: "column", gap: "10px" }}>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "14px", alignItems: "center", fontSize: "var(--text-sm)" }}>
                <label>
                  <input
                    type="checkbox"
                    checked={isSelf}
                    onChange={(e) => setIsSelf(e.target.checked)}
                  />{" "}
                  本人公开表达（纳入个人档案归纳）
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
                  style={{ width: "180px" }}
                  aria-label="材料类型"
                  value={sourceType}
                  onChange={(e) => setSourceType(e.target.value)}
                >
                  <option value="auto">自动识别类型</option>
                  <option value="personal_interview">个人采访/访谈速记</option>
                  <option value="personal_speech">个人演讲/分享稿</option>
                  <option value="personal_note">个人思考/世界观</option>
                  <option value="upload">外部上传参考资料</option>
                </select>
              </div>
              <input
                aria-label="手动上传单文件或多文件"
                type="file"
                multiple
                disabled={busyAction === "single-upload"}
                onChange={(e) => void handleSingleFilesUpload(e.target.files)}
              />
            </div>
          </details>

          <div className="wizard-footer">
            <span style={{ fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
              已入库个人文档 {wizard?.counts.personal_docs ?? 0} 篇 · 阶段 A 后台运行期间可直接进入下一步
            </span>
            <button type="button" className="btn-primary" onClick={() => goToStep(2)}>
              下一步：RSS OPML →
            </button>
          </div>
        </div>
      )}

      {step === 2 && (
        <div className="surface">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap", marginBottom: "12px" }}>
            <h2 className="section-heading" style={{ margin: 0 }}>
              第 2 步：导入 RSS OPML 订阅列表
            </h2>
            <span className="badge-pill" data-tone={rssSources.total > 0 ? "ok" : "muted"}>
              已订阅 {rssSources.total} 个 RSS 源
            </span>
          </div>

          <div className="notice-banner" data-tone="info">
            <strong>按需抓取策略：</strong>所有 RSS 订阅源仅全量抓取文章标题与元数据存入 <code>rss_entries</code> 索引，<strong>不会自动抓取全文或编译消耗 LLM 额度</strong>；仅当你在「今日阅读」点击某篇文章时才按需抓全文并入库。
          </div>

          <div className="field-group">
            <label className="field-label" htmlFor="wizard-opml-file">
              选择或拖拽上传 <code>.opml</code> / <code>.xml</code> 文件
            </label>
            <input
              id="wizard-opml-file"
              type="file"
              accept=".opml,.xml"
              disabled={busyAction === "opml"}
              onChange={(e) => void handleOpmlUpload(e.target.files)}
            />
            {opmlSummary && (
              <p style={{ margin: "8px 0 0", fontSize: "var(--text-sm)", color: "var(--status-ok)" }}>
                {opmlSummary}
              </p>
            )}
          </div>

          {rssSources.total > 0 ? (
            <div style={{ marginTop: "12px" }}>
              <div className="field-label">已导入 RSS 订阅源预览（共 {rssSources.total} 条）</div>
              <div className="rss-preview-list">
                {rssSources.items.map((src) => (
                  <div key={src.id} className="rss-preview-row">
                    <div style={{ minWidth: 0 }}>
                      <div style={{ fontWeight: 600, color: "var(--ink-primary)" }}>{src.name}</div>
                      <div style={{ color: "var(--ink-muted)", overflowWrap: "anywhere" }}>{src.url}</div>
                    </div>
                    <div style={{ display: "flex", alignItems: "center", gap: "8px", flexShrink: 0 }}>
                      <span className="badge-pill" data-tone={src.health_status === "healthy" ? "ok" : "muted"}>
                        {src.entry_count} 篇索引
                      </span>
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : (
            <p className="prose" style={{ color: "var(--ink-muted)", fontSize: "var(--text-sm)" }}>
              当前暂无 RSS 订阅源；若暂不订阅可直接跳过进入第 3 步。
            </p>
          )}

          <details className="collapsible-box">
            <summary>补充：粘贴单篇文章 URL 立即抓取归档</summary>
            <div style={{ marginTop: "10px", display: "flex", gap: "8px" }}>
              <input
                className="input"
                aria-label="单篇文章链接"
                placeholder="https://..."
                value={urlInput}
                onChange={(e) => setUrlInput(e.target.value)}
              />
              <button
                type="button"
                className="btn-subtle"
                disabled={busyAction === "url"}
                onClick={() => void handleUrlImport()}
              >
                {busyAction === "url" ? "抓取中..." : "抓取"}
              </button>
            </div>
          </details>

          <div className="wizard-footer">
            <button type="button" className="btn-subtle" onClick={() => goToStep(1)}>
              ← 上一步：个人文档目录
            </button>
            <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
              {rssSources.total === 0 && (
                <button type="button" className="btn-subtle" onClick={() => goToStep(3)}>
                  跳过（暂不订阅 RSS）
                </button>
              )}
              <button type="button" className="btn-primary" onClick={() => goToStep(3)}>
                下一步：Cookie 与社媒登录 →
              </button>
            </div>
          </div>
        </div>
      )}

      {step === 3 && (
        <div className="surface">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "12px", flexWrap: "wrap", marginBottom: "12px" }}>
            <h2 className="section-heading" style={{ margin: 0 }}>
              第 3 步：上传 Cookie、勾选渠道与 Agent-Reach 登录
            </h2>
            {wizard?.agent_reach_browser && (
              <span
                className="badge-pill"
                data-tone={wizard.agent_reach_browser.available ? "ok" : "warn"}
              >
                {wizard.agent_reach_browser.available
                  ? "Agent-Reach 浏览器就绪"
                  : `页内浏览器：${wizard.agent_reach_browser.status}`}
              </span>
            )}
          </div>

          <div className="import-option-box" style={{ marginBottom: "14px" }}>
            <label className="field-label" htmlFor="wizard-cookie-file" style={{ margin: 0 }}>
              一键导入 Netscape <code>cookies.txt</code>（独立保存在 <code>0600</code> 私密目录，绝不进入 Vault 或日志）
            </label>
            <input
              id="wizard-cookie-file"
              type="file"
              accept=".txt"
              disabled={busyAction === "cookies"}
              onChange={(e) => void handleCookieUpload(e.target.files)}
            />
            {wizard?.agent_reach_browser && !wizard.agent_reach_browser.available && wizard.agent_reach_browser.hint && (
              <p style={{ margin: 0, fontSize: "var(--text-sm)", color: "var(--status-warn)" }}>
                提示：{wizard.agent_reach_browser.hint}
              </p>
            )}
          </div>

          <div className="platform-grid">
            {STEP3_CHANNEL_ORDER.map((pid) => {
              const plugin = pluginById.get(pid);
              const fallback = CHANNEL_FALLBACK_NAMES[pid];
              const displayName = plugin?.display_name ?? fallback.display_name;
              const stage = plugin?.stage ?? fallback.stage;
              const enabled = plugin?.enabled ?? false;
              const isSocial = SOCIAL_PLATFORMS.has(pid);
              const cred = credStatus[pid];
              const badge = formatCookieBadge(cred);
              const hint = BOOKMARK_CONFIG_HINTS[pid];
              const fb = platformFeedback[pid];

              return (
                <div
                  key={pid}
                  className="platform-card"
                  data-enabled={enabled ? "true" : "false"}
                >
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px" }}>
                    <label style={{ display: "flex", alignItems: "center", gap: "8px", fontWeight: 600, cursor: "pointer" }}>
                      <input
                        type="checkbox"
                        checked={enabled}
                        onChange={() => void togglePluginEnabled(pid, !enabled)}
                      />
                      <span>{displayName}</span>
                    </label>
                    <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                      {isSocial && (
                        <span className="badge-pill" data-tone={badge.tone}>
                          {badge.text}
                        </span>
                      )}
                      {pid === "active_search" && (
                        <span className="badge-pill" data-tone="muted">
                          {stage} · 按需/定时
                        </span>
                      )}
                    </div>
                  </div>

                  {pid === "active_search" && (
                    <p style={{ margin: 0, fontSize: "var(--text-sm)", color: "var(--ink-muted)" }}>
                      此开关仅持久化主动搜索启用状态，不阻塞首次媒体抓取与 <code>focus.md</code> 生成。
                    </p>
                  )}

                  {hint && (
                    <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                      <input
                        className="input"
                        style={{ flex: 1, fontSize: "var(--text-sm)", padding: "6px 8px" }}
                        aria-label={`${displayName} ${hint.label}`}
                        placeholder={hint.placeholder}
                        value={pluginConfigInputs[pid] ?? ""}
                        onChange={(e) =>
                          setPluginConfigInputs((prev) => ({ ...prev, [pid]: e.target.value }))
                        }
                      />
                      <button
                        type="button"
                        className="btn-subtle"
                        disabled={busyAction === `cfg:${pid}`}
                        onClick={() => void savePluginConfig(pid)}
                      >
                        保存
                      </button>
                    </div>
                  )}

                  {isSocial && (() => {
                    const arLabels = getAgentReachButtonLabels(cred?.has_auth);
                    return (
                      <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
                        <button
                          type="button"
                          className="btn-subtle"
                          disabled={busyAction === `ar-login:${pid}`}
                          onClick={() => void handleAgentReachLogin(pid)}
                        >
                          {busyAction === `ar-login:${pid}` ? "启动中..." : arLabels.loginLabel}
                        </button>
                        <button
                          type="button"
                          className="btn-subtle"
                          disabled={busyAction === `ar-sync:${pid}`}
                          onClick={() => void handleAgentReachSync(pid)}
                        >
                          {busyAction === `ar-sync:${pid}` ? "同步中..." : arLabels.syncLabel}
                        </button>
                      </div>
                    );
                  })()}

                  {mode === "manage" && (
                    <div style={{ display: "flex", gap: "8px", flexWrap: "wrap" }}>
                      <button
                        type="button"
                        className="link-action"
                        disabled={busyAction === `diag:${pid}`}
                        onClick={() => void diagnosePlugin(pid)}
                      >
                        诊断连接
                      </button>
                      {pid === "active_search" && (
                        <button
                          type="button"
                          className="link-action"
                          disabled={busyAction === "active-search"}
                          onClick={() => void triggerActiveSearch()}
                        >
                          立即执行主动搜索
                        </button>
                      )}
                    </div>
                  )}

                  {fb && (
                    <div
                      style={{
                        fontSize: "var(--text-sm)",
                        color:
                          fb.tone === "err"
                            ? "var(--status-err)"
                            : fb.tone === "warn"
                              ? "var(--status-warn)"
                              : fb.tone === "ok"
                                ? "var(--status-ok)"
                                : "var(--accent)",
                      }}
                    >
                      {fb.text}
                    </div>
                  )}
                </div>
              );
            })}
          </div>

          <div className="wizard-footer">
            <button type="button" className="btn-subtle" onClick={() => goToStep(2)}>
              ← 上一步：RSS OPML
            </button>
            <button
              type="button"
              className="btn-primary"
              disabled={busyAction === "start-pipeline"}
              onClick={() => void handleCompleteAndStart()}
            >
              {busyAction === "start-pipeline" ? "正在启动..." : "完成引导并启动抓取与编译"}
            </button>
          </div>
        </div>
      )}
    </section>
  );
}
