---
name: speech-ppt
description: 基于个人观点、证据引文与受众时长约束，交互生成结构化演讲源稿（source.md）、配套发言稿（speaker_notes.md）与定制化视觉 PPTX（deck.pptx），并支持改稿后重新设计/重导 deck.pptx。
---

# Speech & PPT Creation Skill (Interactive Pi Agent Workflow)

## 1. 输入与权限边界
- **只读输入**：从 `DORAKU_VAULT_DIR` 读取用户个人方法论（`wiki/me/methodology.md`）、世界观（`wiki/me/worldview.md`）、相关已确认观点（`wiki/me/viewpoints/*.md`）以及 `raw/` 原文证据段落。
- **唯一可写目录**：所有中间脚本、配图（PNG/SVG）、`source.md`、`speaker_notes.md` 与 `deck.pptx` **只能写入当前工作目录（`DORAKU_STAGING_DIR`）**，严禁直接修改 `DORAKU_VAULT_DIR`。

## 2. `source.md` 结构规范
生成的 `source.md` 必须包含完整 YAML frontmatter 与逐幕逐页结构：

```yaml
---
work_type: ppt
status: draft
title: "<演讲标题>"
audience: "<目标受众>"
duration_min: 20
used_viewpoints:
  - id: vp_xxx
    version: 2
citations:
  - "doc_xxx@v1#p01"
---
```

正文严格采用以下骨架：
- `# 第一幕：<幕标题>`（按叙事节奏划分 3–5 幕）
- `## P01 · <页面核心判断句>`（每页标题本身即一句论断，而非空泛名词）
- 页内视觉要点（3–5 条短句或数据卡，严禁大段粘贴；所有事实与数据附精确引文 `[[doc_xxx@v1#p01]]`）
- `> 讲稿：<口语化讲者备注，不念屏，补充故事/案例/转场>`

同时将全部 `> 讲稿：` 按页号汇总输出为独立的 `speaker_notes.md`。

## 3. 动态视觉设计与 `deck.pptx` 生成（严禁硬编码单一模板）
- 根据本次演讲的 **受众气质、主题领域、时长节奏**，自主选择契合的配色方案、版式节奏（封面页、大数字冲击页、双栏对比页、流程/架构图页、金句留白页、总结收束页），而非套用千篇一律的白底项目符号模板。
- 使用当前环境已安装的 Python 工具链（`python-pptx`、`matplotlib`、`Pillow`）在 `DORAKU_STAGING_DIR` 内动态编写并执行构建脚本产出 `deck.pptx`（16:9 宽屏 `13.333 x 7.5 inches`）：
  - 中文字体优先选用 Linux/容器开源中文字体 `Noto Sans CJK SC`（或回退 `WenQuanYi Micro Hei` / `DejaVu Sans`），严禁依赖 macOS/Windows 私有字体。
  - 若某页含定量趋势或对比数据，用 `matplotlib` 生成高分辨率（300 DPI）透明/同色底图表 PNG 插入幻灯片，并在图注保留数据来源。
  - 每页对应将 `> 讲稿：` 写入幻灯片 `notes_slide.notes_text_frame`，实现一稿双出。
- 生成后检查：`deck.pptx` 必须非空、页数与 `source.md` 中 `## PXX` 页数一致、无明显文本框重叠截断。

## 4. 改稿后重导（Re-export）流程
当用户修改了 `source.md` 并触发重导时：
1. 读取最新 `source.md` 与原作品的视觉风格说明。
2. 保留整体视觉语言的一致性，仅针对新增/删改的页面调整版式、重绘数据图表并同步更新 `speaker_notes.md` 与 `deck.pptx`。
3. 严禁擅自改写用户已手工修订的 `source.md` 核心措辞。
