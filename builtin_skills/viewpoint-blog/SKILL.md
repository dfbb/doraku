---
name: viewpoint-blog
description: 基于已确认的个人观点版本链、反方论证与原始证据引文，撰写长篇深度博客文章（source.md）。
---

# Viewpoint Blog Creation Skill

## 1. 权限与来源
- 仅在 `DORAKU_STAGING_DIR` 内写入 `source.md`。
- 所有论据必须引用 `DORAKU_VAULT_DIR` 中真实存在的 `[[doc_id@vN#anchor]]`；严禁编造数据、人名或引文 ID。

## 2. 文章结构要求
- Frontmatter 必须包含 `work_type: blog`、`status: draft`、`title`、`audience`、`used_viewpoints: [{id, version}]`、`citations: [...]`。
- 开篇直出核心论点与适用边界条件（不写空洞铺垫）。
- 中段展开正方一手数据与案例，并单设一节正面回应**最强反方论证**与适用前提。
- 结尾给出可检验的未来观察指标或行动建议。
- 风格克制、短句为主、主动语态、逻辑链透明。
