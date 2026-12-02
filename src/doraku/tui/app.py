from __future__ import annotations

from typing import Any

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Label,
    ListItem,
    ListView,
    Static,
    TabbedContent,
    TabPane,
)

from doraku.tui.client import DorakuHttpClient


class DorakuTuiApp(App[None]):
    """Doraku Textual TUI workbench sharing 100% state with WebGUI via /api/v1/*."""

    TITLE = "Doraku — Research & Writing TUI"
    CSS = """
    Screen { background: #14171a; color: #eceef0; }
    .split { height: 1fr; }
    .left-pane { width: 42%; border-right: solid #2b3440; padding: 0 1; }
    .right-pane { width: 58%; padding: 0 1; }
    .bar { height: auto; padding: 0 0 1 0; }
    .status-banner { height: 1; background: #1d3e63; color: #f7f7f5; padding: 0 1; }
    ListView { height: 1fr; border: round #2b3440; }
    VerticalScroll { height: 1fr; border: round #2b3440; padding: 1; }
    """

    BINDINGS = [
        Binding("r", "refresh_all", "Refresh"),
        Binding("1", "rate_1", "1★", show=False),
        Binding("2", "rate_2", "2★", show=False),
        Binding("3", "rate_3", "3★", show=False),
        Binding("4", "rate_4", "4★", show=False),
        Binding("5", "rate_5", "5★", show=False),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, client: DorakuHttpClient) -> None:
        super().__init__()
        self.client = client
        self.feed_items: list[dict[str, Any]] = []
        self.selected_doc_id: str | None = None
        self.search_hits: list[dict[str, Any]] = []
        self.proposals: list[dict[str, Any]] = []
        self.selected_proposal_id: str | None = None
        self.due_predictions: list[dict[str, Any]] = []
        self.chat_sessions: list[dict[str, Any]] = []
        self.active_session_id: str | None = None
        self.skills: list[dict[str, Any]] = []
        self.jobs: list[dict[str, Any]] = []
        self.logs: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Connected to Doraku daemon.", id="status-banner", classes="status-banner")
        with TabbedContent(id="tabs"):
            with TabPane("1. 今日阅读", id="reading"):
                with Horizontal(classes="split"):
                    with Vertical(classes="left-pane"):
                        with Horizontal(classes="bar"):
                            yield Button("刷新推荐", id="btn-refresh-feed")
                            yield Button("5★", id="btn-rate-5")
                            yield Button("反对立场", id="btn-stance-disagree")
                        yield ListView(id="feed-list")
                    with VerticalScroll(classes="right-pane"):
                        yield Static("选择左侧推荐文章查看详情。", id="reading-detail")

            with TabPane("2. 检索", id="search"):
                with Horizontal(classes="bar"):
                    yield Input(placeholder="搜索知识库 / 原文 / 观点...", id="search-input")
                    yield Button("检索", id="btn-search")
                with Horizontal(classes="split"):
                    with Vertical(classes="left-pane"):
                        yield ListView(id="search-list")
                    with VerticalScroll(classes="right-pane"):
                        yield Static("输入关键词并点击检索。", id="search-detail")

            with TabPane("3. 提案审批", id="proposals"):
                with Horizontal(classes="split"):
                    with Vertical(classes="left-pane"):
                        with Horizontal(classes="bar"):
                            yield Button("批准", id="btn-prop-approve", variant="success")
                            yield Button("补证", id="btn-prop-evidence")
                            yield Button("搁置", id="btn-prop-defer")
                            yield Button("驳回", id="btn-prop-reject", variant="error")
                        yield ListView(id="proposals-list")
                    with VerticalScroll(classes="right-pane"):
                        yield Static("暂无选中的待审提案。", id="proposal-detail")

            with TabPane("4. 对话与创作", id="chat"):
                with Horizontal(classes="split"):
                    with Vertical(classes="left-pane"):
                        with Horizontal(classes="bar"):
                            yield Button("新建会话", id="btn-new-session")
                            yield Button("Skill 写博客", id="btn-run-skill")
                        yield ListView(id="sessions-list")
                    with Vertical(classes="right-pane"):
                        with VerticalScroll():
                            yield Static("选择或创建会话开始与 Pi Agent 讨论。", id="chat-transcript")
                        with Horizontal(classes="bar"):
                            yield Input(placeholder="输入问题发送给 Pi Agent...", id="chat-input")
                            yield Button("发送", id="btn-send-chat", variant="primary")

            with TabPane("5. 任务与日志", id="logs"):
                with Horizontal(classes="bar"):
                    yield Input(placeholder="级别 (INFO/WARN/ERROR)", id="log-level")
                    yield Input(placeholder="job_id", id="log-job")
                    yield Input(placeholder="source/plugin", id="log-source")
                    yield Button("筛选日志", id="btn-filter-logs")
                    yield Button("主动搜索", id="btn-active-search")
                with VerticalScroll():
                    yield Static("加载日志中...", id="logs-view")
        yield Footer()

    def _set_status(self, msg: str) -> None:
        self.query_one("#status-banner", Static).update(msg)

    async def on_mount(self) -> None:
        await self.refresh_all_data()

    async def on_unmount(self) -> None:
        await self.client.aclose()

    async def refresh_all_data(self) -> None:
        await self.load_feed()
        await self.load_proposals()
        await self.load_chat_and_skills()
        await self.load_logs()

    async def action_refresh_all(self) -> None:
        await self.refresh_all_data()
        self._set_status("已刷新全部视图。")

    async def action_rate_1(self) -> None:
        await self.rate_selected_doc(1)

    async def action_rate_2(self) -> None:
        await self.rate_selected_doc(2)

    async def action_rate_3(self) -> None:
        await self.rate_selected_doc(3)

    async def action_rate_4(self) -> None:
        await self.rate_selected_doc(4)

    async def action_rate_5(self) -> None:
        await self.rate_selected_doc(5)

    # --- Workspace 1: Reading ---
    async def load_feed(self) -> list[dict[str, Any]]:
        try:
            data = await self.client.get_today_feed()
            self.feed_items = list(data.get("items") or [])
        except Exception as exc:
            self._set_status(f"加载推荐失败: {exc}")
            return []

        lv = self.query_one("#feed-list", ListView)
        await lv.clear()
        for item in self.feed_items:
            score = item.get("display_score") or item.get("auto_score") or "-"
            stance = item.get("stance") or "unmarked"
            title = str(item.get("title") or item.get("doc_id"))
            await lv.append(ListItem(Label(f"[{score}★ | {stance}] {title}")))
        if self.feed_items:
            self.selected_doc_id = str(self.feed_items[0]["doc_id"])
            await self._render_selected_doc()
        return self.feed_items

    async def _render_selected_doc(self) -> None:
        if not self.selected_doc_id:
            return
        try:
            doc = await self.client.get_document(self.selected_doc_id)
            rating = doc.get("rating") or {}
            header = (
                f"# {doc.get('title', '')}\n"
                f"ID: {doc.get('id')} | Score: {rating.get('display_score')}★ "
                f"(manual={rating.get('manual_score')}, auto={rating.get('auto_score')}) | "
                f"Stance: {rating.get('stance') or doc.get('stance') or 'unmarked'}\n"
                "---\n"
            )
            self.query_one("#reading-detail", Static).update(header + str(doc.get("body") or ""))
        except Exception as exc:
            self.query_one("#reading-detail", Static).update(f"加载正文失败: {exc}")

    async def rate_selected_doc(self, score: int) -> dict[str, Any] | None:
        if not self.selected_doc_id:
            return None
        try:
            res = await self.client.set_rating(self.selected_doc_id, score)
        except Exception as exc:
            self._set_status(f"评分失败: {exc}")
            return None
        self._set_status(f"已给 {self.selected_doc_id} 评为 {score}★（独立于个人立场）")
        await self._render_selected_doc()
        return res

    async def set_selected_stance(self, stance: str) -> dict[str, Any] | None:
        if not self.selected_doc_id:
            return None
        try:
            res = await self.client.set_stance(self.selected_doc_id, stance)
        except Exception as exc:
            self._set_status(f"标记立场失败: {exc}")
            return None
        self._set_status(f"已标记 {self.selected_doc_id} 态度为 {stance}")
        await self._render_selected_doc()
        return res

    # --- Workspace 2: Search ---
    async def run_search(self, query: str, *, scope: str = "all") -> list[dict[str, Any]]:
        cleaned = query.strip()
        if not cleaned:
            return []
        try:
            self.search_hits = await self.client.search(cleaned, scope=scope)
        except Exception as exc:
            self._set_status(f"检索失败: {exc}")
            return []
        lv = self.query_one("#search-list", ListView)
        await lv.clear()
        for hit in self.search_hits:
            await lv.append(ListItem(Label(f"[{hit.get('scope')}] {hit.get('title')}")))
        if self.search_hits:
            first = self.search_hits[0]
            self.query_one("#search-detail", Static).update(
                f"# {first.get('title')}\nScope: {first.get('scope')} | ID: {first.get('doc_id')}\n\n{first.get('snippet', '')}"
            )
        else:
            self.query_one("#search-detail", Static).update("无匹配结果。")
        return self.search_hits

    # --- Workspace 3: Proposals & Predictions ---
    async def load_proposals(self) -> list[dict[str, Any]]:
        try:
            self.proposals = await self.client.list_proposals()
            self.due_predictions = await self.client.list_due_predictions()
        except Exception as exc:
            self._set_status(f"加载提案失败: {exc}")
            return []
        lv = self.query_one("#proposals-list", ListView)
        await lv.clear()
        pending = [p for p in self.proposals if p.get("status") == "pending"]
        display_list = pending or self.proposals
        for p in display_list:
            await lv.append(ListItem(Label(f"[{p.get('status')}] {p.get('title')}")))
        if display_list:
            self.selected_proposal_id = str(display_list[0]["id"])
            self._render_proposal(display_list[0])
        return self.proposals

    def _render_proposal(self, prop: dict[str, Any]) -> None:
        text = (
            f"# {prop.get('title')}\n"
            f"ID: {prop.get('id')} | Type: {prop.get('proposal_type')} | Status: {prop.get('status')}\n\n"
            f"Old: {prop.get('old_statement') or '(new viewpoint)'}\n"
            f"Proposed: {prop.get('proposed_statement')}\n"
            f"Counter: {prop.get('strongest_counter')}\n"
            f"Conditions: {prop.get('scope_conditions')}\n"
            f"Due predictions count: {len(self.due_predictions)}"
        )
        self.query_one("#proposal-detail", Static).update(text)

    async def act_on_selected_proposal(
        self,
        action: str,
        *,
        edited_statement: str = "",
        revision_reason: str = "",
    ) -> dict[str, Any] | None:
        if not self.selected_proposal_id:
            return None
        try:
            res = await self.client.act_on_proposal(
                self.selected_proposal_id,
                action,
                edited_statement=edited_statement,
                revision_reason=revision_reason,
            )
        except Exception as exc:
            self._set_status(f"提案操作失败: {exc}")
            return None
        self._set_status(f"提案 {self.selected_proposal_id} 执行 {action} -> {res.get('status')}")
        await self.load_proposals()
        return res

    # --- Workspace 4: Chat & Skills ---
    async def load_chat_and_skills(self) -> None:
        try:
            self.chat_sessions = await self.client.list_chat_sessions()
            self.skills = await self.client.list_skills()
        except Exception as exc:
            self._set_status(f"加载会话/Skills失败: {exc}")
            return
        lv = self.query_one("#sessions-list", ListView)
        await lv.clear()
        for sess in self.chat_sessions:
            await lv.append(ListItem(Label(f"{sess.get('title')} ({sess.get('id')})")))
        if self.chat_sessions and not self.active_session_id:
            self.active_session_id = str(self.chat_sessions[0]["id"])

    async def create_chat_session(self, title: str, *, context_refs: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        try:
            sess = await self.client.create_chat_session(title, context_refs=context_refs)
        except Exception as exc:
            self._set_status(f"创建会话失败: {exc}")
            return {}
        self.active_session_id = str(sess["id"])
        await self.load_chat_and_skills()
        self.query_one("#chat-transcript", Static).update(f"已创建会话: {title} ({self.active_session_id})")
        self._set_status(f"已创建共享会话 {self.active_session_id}（WebGUI 同步可见）")
        return sess

    async def send_chat_message(self, text: str) -> str:
        if not self.active_session_id:
            created = await self.create_chat_session("TUI 对话")
            if not created:
                return ""
        assert self.active_session_id is not None
        chunks: list[str] = []
        stream_err = ""
        try:
            async for ev in self.client.stream_chat_message(self.active_session_id, text):
                if ev.get("type") == "error" or ev.get("error"):
                    stream_err = str(ev.get("error") or ev.get("message") or "Pi chat error")
                delta = ev.get("delta")
                if isinstance(delta, str):
                    chunks.append(delta)
        except Exception as exc:
            stream_err = str(exc)
        if stream_err:
            self._set_status(f"对话失败: {stream_err}")
            return ""
        reply = "".join(chunks)
        try:
            msgs = await self.client.list_chat_messages(self.active_session_id)
            rendered = "\n\n".join(f"{m.get('role')}: {m.get('content')}" for m in msgs)
            self.query_one("#chat-transcript", Static).update(rendered or f"User: {text}\n\nPi: {reply}")
        except Exception:
            self.query_one("#chat-transcript", Static).update(f"User: {text}\n\nPi: {reply}")
        return reply

    async def run_skill_work(
        self,
        *,
        skill_id: str,
        title: str,
        work_type: str = "blog",
        audience: str = "",
        instructions: str = "",
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        stream_err = ""
        try:
            async for ev in self.client.generate_work_stream(
                work_type=work_type,
                skill_name=skill_id,
                topic=title,
                audience=audience,
                instructions=instructions,
                session_id=self.active_session_id,
            ):
                if ev.get("type") == "error" or ev.get("error"):
                    stream_err = str(ev.get("error") or ev.get("message") or "Work generation failed")
                if ev.get("work_id"):
                    result = ev
        except Exception as exc:
            stream_err = str(exc)
        if stream_err or not result.get("work_id"):
            self._set_status(f"Skill {skill_id} 创作失败: {stream_err or 'no work_id returned'}")
            return {"error": stream_err or "no work_id returned"}
        self._set_status(f"Skill {skill_id} 作品已入库: {result['work_id']}")
        return result

    # --- Workspace 5: Jobs & Logs ---
    async def load_logs(
        self,
        *,
        level: str | None = None,
        module: str | None = None,
        job_id: str | None = None,
        source: str | None = None,
    ) -> list[dict[str, Any]]:
        try:
            self.jobs = await self.client.list_jobs(limit=15)
            self.logs = await self.client.query_logs(
                level=level or None,
                module=module or None,
                job_id=job_id or None,
                source=source or None,
                limit=50,
            )
        except Exception as exc:
            self._set_status(f"加载日志失败: {exc}")
            return []
        lines = ["=== Recent Jobs ==="]
        for j in self.jobs[:8]:
            lines.append(f"[{j.get('status')}] {j.get('id')} ({j.get('job_type')}) {j.get('progress_msg', '')}")
        lines.append("\n=== Logs ===")
        for entry in self.logs[:40]:
            lines.append(
                f"{entry.get('ts', '')} [{entry.get('level')}] {entry.get('module')} "
                f"job={entry.get('job_id', '')} {entry.get('msg', '')}"
            )
        self.query_one("#logs-view", Static).update("\n".join(lines))
        return self.logs

    # --- Button & List events ---
    async def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        try:
            if bid == "btn-refresh-feed":
                await self.client.refresh_feed()
                await self.load_feed()
            elif bid == "btn-rate-5":
                await self.rate_selected_doc(5)
            elif bid == "btn-stance-disagree":
                await self.set_selected_stance("disagree")
            elif bid == "btn-search":
                q = self.query_one("#search-input", Input).value
                await self.run_search(q)
            elif bid == "btn-prop-approve":
                await self.act_on_selected_proposal("approve")
            elif bid == "btn-prop-evidence":
                await self.act_on_selected_proposal("needs_evidence")
            elif bid == "btn-prop-defer":
                await self.act_on_selected_proposal("defer")
            elif bid == "btn-prop-reject":
                await self.act_on_selected_proposal("reject")
            elif bid == "btn-new-session":
                await self.create_chat_session("TUI 研究讨论")
            elif bid == "btn-send-chat":
                inp = self.query_one("#chat-input", Input)
                if inp.value.strip():
                    await self.send_chat_message(inp.value.strip())
                    inp.value = ""
            elif bid == "btn-run-skill":
                await self.run_skill_work(skill_id="viewpoint-blog", title="TUI 观点博客", work_type="blog")
            elif bid == "btn-filter-logs":
                lvl = self.query_one("#log-level", Input).value.strip() or None
                jid = self.query_one("#log-job", Input).value.strip() or None
                src = self.query_one("#log-source", Input).value.strip() or None
                await self.load_logs(level=lvl, job_id=jid, source=src)
            elif bid == "btn-active-search":
                res = await self.client.trigger_active_search()
                self._set_status(f"已触发主动搜索任务: {res.get('job_id')}")
                await self.load_logs()
        except Exception as exc:
            self._set_status(f"操作失败: {exc}")

    async def on_list_view_selected(self, event: ListView.Selected) -> None:
        lid = event.list_view.id
        idx = event.list_view.index
        if idx is None:
            return
        try:
            if lid == "feed-list" and 0 <= idx < len(self.feed_items):
                self.selected_doc_id = str(self.feed_items[idx]["doc_id"])
                await self._render_selected_doc()
            elif lid == "search-list" and 0 <= idx < len(self.search_hits):
                hit = self.search_hits[idx]
                self.query_one("#search-detail", Static).update(
                    f"# {hit.get('title')}\nScope: {hit.get('scope')} | ID: {hit.get('doc_id')}\n\n{hit.get('snippet', '')}"
                )
            elif lid == "proposals-list":
                pending = [p for p in self.proposals if p.get("status") == "pending"] or self.proposals
                if 0 <= idx < len(pending):
                    self.selected_proposal_id = str(pending[idx]["id"])
                    self._render_proposal(pending[idx])
            elif lid == "sessions-list" and 0 <= idx < len(self.chat_sessions):
                self.active_session_id = str(self.chat_sessions[idx]["id"])
                msgs = await self.client.list_chat_messages(self.active_session_id)
                rendered = "\n\n".join(f"{m.get('role')}: {m.get('content')}" for m in msgs) or "(empty session)"
                self.query_one("#chat-transcript", Static).update(rendered)
        except Exception as exc:
            self._set_status(f"加载选中项失败: {exc}")
