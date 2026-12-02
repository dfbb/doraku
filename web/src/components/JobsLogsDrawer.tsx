import { useEffect, useState } from "react";
import { apiClient } from "../api/client";

interface JobItem {
  id: string;
  job_type: string;
  status: string;
  progress_current: number;
  progress_total: number;
  error_msg: string;
  updated_at: string;
}

interface LogEntry {
  ts: string;
  level: string;
  module: string;
  msg: string;
  job_id?: string;
  plugin_id?: string;
  error_kind?: string;
}

interface JobsLogsDrawerProps {
  open: boolean;
  onClose: () => void;
}

const DEBUGGABLE_MODULES = ["ingest.rss", "llm.router", "agent.pi_rpc", "daemon.jobs"];

export function JobsLogsDrawer({ open, onClose }: JobsLogsDrawerProps) {
  const [jobs, setJobs] = useState<JobItem[]>([]);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [level, setLevel] = useState("");
  const [moduleFilter, setModuleFilter] = useState("");
  const [jobIdFilter, setJobIdFilter] = useState("");
  const [debugModules, setDebugModules] = useState<string[]>([]);
  const [notice, setNotice] = useState("");

  async function refresh() {
    try {
      const [jobList, logList] = await Promise.all([
        apiClient.get<JobItem[]>("/api/v1/jobs?limit=30"),
        apiClient.get<LogEntry[]>(
          `/api/v1/logs?limit=150${level ? `&level=${encodeURIComponent(level)}` : ""}${
            moduleFilter ? `&module=${encodeURIComponent(moduleFilter)}` : ""
          }${jobIdFilter ? `&job_id=${encodeURIComponent(jobIdFilter)}` : ""}`,
        ),
      ]);
      setJobs(jobList);
      setLogs(logList);
    } catch (err) {
      setNotice(String(err));
    }
  }

  useEffect(() => {
    if (!open) return;
    void refresh();
    const timer = window.setInterval(() => {
      void refresh();
    }, 4000);
    return () => window.clearInterval(timer);
  }, [open, level, moduleFilter, jobIdFilter]);

  if (!open) return null;

  async function handleRetry(jobId: string) {
    await apiClient.post(`/api/v1/jobs/${jobId}/retry`);
    setNotice(`已重新入队任务 ${jobId}`);
    void refresh();
  }

  async function toggleDebugModule(mod: string) {
    const next = debugModules.includes(mod)
      ? debugModules.filter((m) => m !== mod)
      : [...debugModules, mod];
    setDebugModules(next);
    await apiClient.patch("/api/v1/logs/debug-modules", { modules: next });
    setNotice(`已更新 DEBUG 模块：${next.length ? next.join(", ") : "无"}`);
  }

  return (
    <div className="drawer-backdrop" role="dialog" aria-label="任务与调试日志" onClick={onClose}>
      <div className="drawer-panel" onClick={(e) => e.stopPropagation()}>
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
          <h2 className="section-heading" style={{ margin: 0 }}>
            任务队列与调试日志
          </h2>
          <button type="button" className="btn-subtle" onClick={onClose}>
            关闭
          </button>
        </div>

        {notice && <div style={{ fontSize: "var(--text-sm)", color: "var(--accent)" }}>{notice}</div>}

        <section>
          <h3 style={{ margin: "0 0 8px", fontSize: "var(--text-body)" }}>最近后台任务</h3>
          {jobs.length === 0 ? (
            <p className="prose">当前没有后台任务记录。</p>
          ) : (
            <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
              {jobs.map((j) => (
                <div
                  key={j.id}
                  style={{
                    borderBottom: "1px solid var(--border-hairline)",
                    paddingBottom: "8px",
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: "12px",
                  }}
                >
                  <div>
                    <div style={{ fontWeight: 600 }}>
                      {j.job_type}{" "}
                      <span
                        className={
                          j.status === "succeeded"
                            ? "status-ok"
                            : j.status === "failed"
                              ? "status-err"
                              : "status-warn"
                        }
                      >
                        {j.status}
                      </span>
                    </div>
                    <div className="meta-line tabular" style={{ marginBottom: 0 }}>
                      <span>{j.id}</span>
                      <span>
                        进度 {j.progress_current}/{j.progress_total}
                      </span>
                      {j.error_msg && <span className="status-err">{j.error_msg}</span>}
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: "8px" }}>
                    <button
                      type="button"
                      className="link-action"
                      onClick={() => setJobIdFilter(j.id)}
                    >
                      筛日志
                    </button>
                    {j.status === "failed" && (
                      <button
                        type="button"
                        className="btn-subtle"
                        onClick={() => void handleRetry(j.id)}
                      >
                        重试
                      </button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          )}
        </section>

        <section>
          <h3 style={{ margin: "0 0 8px", fontSize: "var(--text-body)" }}>单模块 DEBUG 开关</h3>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "12px", fontSize: "var(--text-sm)" }}>
            {DEBUGGABLE_MODULES.map((mod) => (
              <label key={mod} style={{ display: "inline-flex", alignItems: "center", gap: "6px" }}>
                <input
                  type="checkbox"
                  checked={debugModules.includes(mod)}
                  onChange={() => void toggleDebugModule(mod)}
                />
                {mod}
              </label>
            ))}
          </div>
        </section>

        <section>
          <h3 style={{ margin: "0 0 8px", fontSize: "var(--text-body)" }}>脱敏结构化日志</h3>
          <div style={{ display: "grid", gridTemplateColumns: "110px 1fr 1fr", gap: "8px", marginBottom: "10px" }}>
            <select className="select" value={level} onChange={(e) => setLevel(e.target.value)}>
              <option value="">全部级别</option>
              <option value="DEBUG">DEBUG</option>
              <option value="INFO">INFO</option>
              <option value="WARN">WARN</option>
              <option value="ERROR">ERROR</option>
            </select>
            <input
              className="input"
              placeholder="模块（如 ingest.rss）"
              value={moduleFilter}
              onChange={(e) => setModuleFilter(e.target.value)}
            />
            <input
              className="input"
              placeholder="按 job_id 筛选"
              value={jobIdFilter}
              onChange={(e) => setJobIdFilter(e.target.value)}
            />
          </div>

          <div
            style={{
              maxHeight: "340px",
              overflowY: "auto",
              border: "1px solid var(--border-hairline)",
              borderRadius: "var(--radius-sm)",
              padding: "10px",
              backgroundColor: "var(--bg-rail)",
              fontSize: "var(--text-sm)",
            }}
          >
            {logs.length === 0 ? (
              <div>暂无匹配日志。</div>
            ) : (
              logs.map((entry, idx) => (
                <div
                  key={`${entry.ts}-${idx}`}
                  style={{
                    borderBottom: "1px solid var(--border-hairline)",
                    padding: "6px 0",
                  }}
                >
                  <span className="tabular" style={{ color: "var(--ink-muted)", marginRight: "8px" }}>
                    {entry.ts.slice(11, 19)}
                  </span>
                  <span
                    className={
                      entry.level === "ERROR"
                        ? "status-err"
                        : entry.level === "WARN"
                          ? "status-warn"
                          : "status-ok"
                    }
                    style={{ marginRight: "8px" }}
                  >
                    {entry.level}
                  </span>
                  <strong style={{ marginRight: "8px" }}>{entry.module}</strong>
                  <span>{entry.msg}</span>
                </div>
              ))
            )}
          </div>
        </section>
      </div>
    </div>
  );
}
