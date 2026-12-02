---
name: social-post
description: 将个人核心观点与关键证据浓缩为适合微博/X/朋友圈的高密度短帖（source.md）。
---

# Social Post Creation Skill

## 1. 权限与来源
- 仅在 `DORAKU_STAGING_DIR` 内写入 `source.md`。
- 引用的事实或数据必须在 frontmatter `citations` 中列明真实 `doc_id@vN#anchor`。

## 2. 短帖结构要求
- Frontmatter 必须包含 `work_type: social`、`status: draft`、`title`、`audience`、`used_viewpoints: [{id, version}]`、`citations: [...]`。
- 控制在 280–600 字以内：第一句即高辨识度核心判断，中段给 1–2 个不可反驳的量化事实或实测对比，末句点出边界条件或开放问题。
- 禁止鸡汤、标题党和无意义的表情符号堆砌。
