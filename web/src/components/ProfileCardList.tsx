import { useEffect, useState } from "react";

export type ProfileKind = "focus" | "methodology" | "worldview";

export interface ProfileCardItem {
  id: string;
  title: string;
  detail: string;
  bucket?: string;
  doc_count?: number;
}

export interface ProfileCardDraft {
  title: string;
  detail: string;
  bucket: string;
}

interface ProfileCardListProps {
  kind: ProfileKind;
  items: ProfileCardItem[];
  selectedId?: string | null;
  clickable?: boolean;
  externalAddSignal?: number;
  onSelect?: (item: ProfileCardItem) => void;
  onAdd: (draft: ProfileCardDraft & { after_id?: string | null }) => Promise<void>;
  onUpdate: (id: string, draft: ProfileCardDraft) => Promise<void>;
  onDelete: (id: string) => Promise<void>;
}

const BUCKET_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "long_term", label: "长期" },
  { value: "current_focus", label: "近期" },
  { value: "occasional", label: "偶发" },
  { value: "paused", label: "暂停" },
];

const BUCKET_LABEL_MAP: Record<string, string> = {
  long_term: "长期",
  current_focus: "近期",
  occasional: "偶发",
  paused: "暂停",
};

function placeholderForKind(kind: ProfileKind): { title: string; detail: string } {
  if (kind === "focus") {
    return {
      title: "输入关注问题标题（如：Agent 上下文工程与可观测性）",
      detail: "可选：补充判断边界或说明",
    };
  }
  if (kind === "methodology") {
    return {
      title: "输入方法论名称（如：第一性原理 / 终局倒推）",
      detail: "用 1–2 句话概括如何使用该方法分析问题",
    };
  }
  return {
    title: "输入核心世界观判断（如：中国生产力依靠 STEM 工程师与电力）",
    detail: "用 1–2 句话说明行业、政治或经济底层逻辑",
  };
}

export function ProfileCardList({
  kind,
  items,
  selectedId,
  clickable = false,
  externalAddSignal = 0,
  onSelect,
  onAdd,
  onUpdate,
  onDelete,
}: ProfileCardListProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editTitle, setEditTitle] = useState("");
  const [editDetail, setEditDetail] = useState("");
  const [editBucket, setEditBucket] = useState("current_focus");

  const [addingAfterId, setAddingAfterId] = useState<string | null | undefined>(undefined);
  const [addTitle, setAddTitle] = useState("");
  const [addDetail, setAddDetail] = useState("");
  const [addBucket, setAddBucket] = useState("current_focus");

  const [busy, setBusy] = useState(false);
  const ph = placeholderForKind(kind);

  useEffect(() => {
    if (externalAddSignal > 0) {
      beginAdd(null);
    }
  }, [externalAddSignal]);

  function beginEdit(item: ProfileCardItem) {
    setAddingAfterId(undefined);
    setEditingId(item.id);
    setEditTitle(item.title);
    setEditDetail(item.detail || "");
    setEditBucket(item.bucket || "current_focus");
  }

  function beginAdd(afterId: string | null, defaultBucket = "current_focus") {
    setEditingId(null);
    setAddingAfterId(afterId);
    setAddTitle("");
    setAddDetail("");
    setAddBucket(defaultBucket || "current_focus");
  }

  async function submitEdit() {
    if (!editingId || !editTitle.trim() || busy) return;
    setBusy(true);
    try {
      await onUpdate(editingId, {
        title: editTitle.trim(),
        detail: editDetail.trim(),
        bucket: kind === "focus" ? editBucket : "",
      });
      setEditingId(null);
    } finally {
      setBusy(false);
    }
  }

  async function submitAdd() {
    if (!addTitle.trim() || busy) return;
    setBusy(true);
    try {
      await onAdd({
        title: addTitle.trim(),
        detail: addDetail.trim(),
        bucket: kind === "focus" ? addBucket : "",
        after_id: addingAfterId ?? null,
      });
      setAddingAfterId(undefined);
      setAddTitle("");
      setAddDetail("");
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(id: string) {
    if (busy) return;
    setBusy(true);
    try {
      await onDelete(id);
      if (editingId === id) setEditingId(null);
      if (addingAfterId === id) setAddingAfterId(undefined);
    } finally {
      setBusy(false);
    }
  }

  function renderComposerCard(key: string) {
    return (
      <div key={key} className="profile-card-editor" onClick={(e) => e.stopPropagation()}>
        <div className="profile-editor-row">
          <input
            className="input"
            autoFocus
            value={addTitle}
            placeholder={ph.title}
            onChange={(e) => setAddTitle(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                void submitAdd();
              } else if (e.key === "Escape") {
                setAddingAfterId(undefined);
              }
            }}
          />
          {kind === "focus" && (
            <select
              className="select profile-bucket-select"
              aria-label="关注优先级"
              value={addBucket}
              onChange={(e) => setAddBucket(e.target.value)}
            >
              {BUCKET_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          )}
        </div>
        <textarea
          className="textarea"
          rows={kind === "focus" ? 1 : 2}
          value={addDetail}
          placeholder={ph.detail}
          onChange={(e) => setAddDetail(e.target.value)}
        />
        <div className="profile-editor-actions">
          <button type="button" className="btn-primary" disabled={busy || !addTitle.trim()} onClick={() => void submitAdd()}>
            {busy ? "保存中…" : "确认新增"}
          </button>
          <button type="button" className="btn-subtle" disabled={busy} onClick={() => setAddingAfterId(undefined)}>
            取消
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="profile-card-list">
      {items.length === 0 && addingAfterId === undefined && (
        <div className="profile-empty-card">
          <span style={{ color: "var(--ink-muted)", fontSize: "var(--text-sm)" }}>
            暂无条目，可点击右侧按钮新增第一条内容。
          </span>
          <button type="button" className="btn-subtle" onClick={() => beginAdd(null)}>
            + 新增
          </button>
        </div>
      )}

      {addingAfterId === null && renderComposerCard("__add_top")}

      {items.map((item) => {
        const isEditing = editingId === item.id;
        const isActive = clickable && selectedId === item.id;
        const bucketLabel = item.bucket ? BUCKET_LABEL_MAP[item.bucket] ?? item.bucket : "";

        return (
          <div key={item.id} style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
            {isEditing ? (
              <div className="profile-card-editor" onClick={(e) => e.stopPropagation()}>
                <div className="profile-editor-row">
                  <input
                    className="input"
                    autoFocus
                    value={editTitle}
                    placeholder={ph.title}
                    onChange={(e) => setEditTitle(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey) {
                        e.preventDefault();
                        void submitEdit();
                      } else if (e.key === "Escape") {
                        setEditingId(null);
                      }
                    }}
                  />
                  {kind === "focus" && (
                    <select
                      className="select profile-bucket-select"
                      aria-label="关注优先级"
                      value={editBucket}
                      onChange={(e) => setEditBucket(e.target.value)}
                    >
                      {BUCKET_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  )}
                </div>
                <textarea
                  className="textarea"
                  rows={kind === "focus" ? 1 : 2}
                  value={editDetail}
                  placeholder={ph.detail}
                  onChange={(e) => setEditDetail(e.target.value)}
                />
                <div className="profile-editor-actions">
                  <button type="button" className="btn-primary" disabled={busy || !editTitle.trim()} onClick={() => void submitEdit()}>
                    {busy ? "保存中…" : "保存修改"}
                  </button>
                  <button type="button" className="btn-subtle" disabled={busy} onClick={() => setEditingId(null)}>
                    取消
                  </button>
                </div>
              </div>
            ) : (
              <div
                className="profile-card"
                data-active={isActive ? "true" : "false"}
                data-clickable={clickable ? "true" : "false"}
                role={clickable ? "button" : undefined}
                tabIndex={clickable ? 0 : undefined}
                aria-pressed={clickable ? isActive : undefined}
                onClick={() => {
                  if (clickable && onSelect) {
                    onSelect(item);
                  }
                }}
                onKeyDown={(e) => {
                  if (clickable && onSelect && (e.key === "Enter" || e.key === " ")) {
                    e.preventDefault();
                    onSelect(item);
                  }
                }}
              >
                <div className="profile-card-main">
                  <div className="profile-card-title-row">
                    {kind === "focus" && bucketLabel && (
                      <span className="profile-bucket-chip" data-bucket={item.bucket}>
                        {bucketLabel}
                      </span>
                    )}
                    <span className="profile-card-title">{item.title}</span>
                    {kind === "focus" && typeof item.doc_count === "number" && (
                      <span className="profile-count-chip tabular">{item.doc_count} 篇</span>
                    )}
                  </div>
                  {item.detail && <div className="profile-card-detail">{item.detail}</div>}
                </div>

                <div className="profile-card-actions" onClick={(e) => e.stopPropagation()}>
                  <button
                    type="button"
                    className="profile-card-btn"
                    title="在此条下方新增"
                    disabled={busy}
                    onClick={() => beginAdd(item.id, item.bucket)}
                  >
                    新增
                  </button>
                  <button
                    type="button"
                    className="profile-card-btn"
                    title="修改此条"
                    disabled={busy}
                    onClick={() => beginEdit(item)}
                  >
                    修改
                  </button>
                  <button
                    type="button"
                    className="profile-card-btn"
                    data-danger="true"
                    title="删除此条"
                    disabled={busy}
                    onClick={() => void handleDelete(item.id)}
                  >
                    删除
                  </button>
                </div>
              </div>
            )}

            {addingAfterId === item.id && renderComposerCard(`__add_after_${item.id}`)}
          </div>
        );
      })}
    </div>
  );
}
