from __future__ import annotations

import queue
import threading
from typing import Any

from doraku.widget.host import WidgetHostController

SSE_REFRESH_EVENTS: frozenset[str] = frozenset(
    {"job_succeeded", "job_failed", "predictions_due", "job_completed", "updated"}
)

# Architectural Cool Stone & Prussian Cobalt Ink palette (aligned with Doraku WebGUI)
_BG_CANVAS = "#F7F7F5"
_BG_CARD = "#FFFFFF"
_BORDER = "#DFDFE2"
_INK_PRIMARY = "#1C1F23"
_INK_MUTED = "#5F6672"
_ACCENT_COBALT = "#1D3E63"
_STATUS_OK = "#1C6B4B"
_STATUS_WARN = "#9A5B13"


class DorakuWidgetWindow:
    """Lightweight floating Tkinter desktop widget host consuming WidgetHostController."""

    def __init__(
        self,
        controller: WidgetHostController,
        *,
        refresh_interval_ms: int = 30_000,
    ) -> None:
        self.controller = controller
        self.refresh_interval_ms = max(5_000, int(refresh_interval_ms))
        self._stop_event = threading.Event()
        self._refresh_queue: queue.Queue[str] = queue.Queue()
        self._refresh_in_flight = False
        self._show_settings = False
        self._root: Any = None
        self._status_label: Any = None
        self._cards_frame: Any = None
        self._settings_frame: Any = None
        self._pin_var: Any = None

    def _start_sse_watcher(self) -> None:
        def _watch() -> None:
            while not self._stop_event.is_set():
                try:
                    for ev in self.controller.client.iter_sse_events(
                        "/api/v1/jobs/stream",
                        stop_event=self._stop_event,
                        sse_timeout=45.0,
                    ):
                        if self._stop_event.is_set():
                            break
                        ev_name = str(ev.get("event") or ev.get("type") or "")
                        if ev_name in SSE_REFRESH_EVENTS:
                            self.request_refresh_async()
                except Exception:
                    pass
                self._stop_event.wait(3.0)

        t = threading.Thread(target=_watch, daemon=True, name="doraku-widget-sse")
        t.start()

    def request_refresh_async(self) -> None:
        if self._refresh_in_flight or self._stop_event.is_set():
            return
        self._refresh_in_flight = True

        def _worker() -> None:
            try:
                self.controller.refresh_all()
            finally:
                self._refresh_in_flight = False
                self._refresh_queue.put("rendered")

        threading.Thread(target=_worker, daemon=True, name="doraku-widget-refresh").start()

    def _poll_refresh_queue(self) -> None:
        if self._root is None or self._stop_event.is_set():
            return
        drained = False
        while True:
            try:
                self._refresh_queue.get_nowait()
                drained = True
            except queue.Empty:
                break
        if drained:
            self._render_cards()
        self._root.after(200, self._poll_refresh_queue)

    def _render_cards(self) -> None:
        import tkinter as tk

        if self._cards_frame is None:
            return
        for child in self._cards_frame.winfo_children():
            child.destroy()

        status_text = (
            f"● 在线 · 刷新于 {self.controller.last_synced_at[:19].replace('T', ' ')}"
            if self.controller.online
            else f"○ 离线快照 · 上次刷新 {self.controller.last_synced_at[:19].replace('T', ' ') or '尚未同步'}"
        )
        if self._status_label is not None:
            self._status_label.configure(
                text=status_text,
                fg=_STATUS_OK if self.controller.online else _STATUS_WARN,
            )

        snaps = self.controller.get_visible_snapshots()
        if not snaps:
            tk.Label(
                self._cards_frame,
                text="暂无启用卡片或等待首次同步。",
                bg=_BG_CANVAS,
                fg=_INK_MUTED,
                font=("Helvetica", 11),
                pady=16,
            ).pack(fill="x")
            return

        for snap in snaps:
            card = tk.Frame(
                self._cards_frame,
                bg=_BG_CARD,
                highlightbackground=_BORDER,
                highlightthickness=1,
                padx=12,
                pady=10,
            )
            card.pack(fill="x", pady=(0, 10))

            hdr = tk.Frame(card, bg=_BG_CARD)
            hdr.pack(fill="x", pady=(0, 6))
            title_lbl = tk.Label(
                hdr,
                text=snap.title,
                bg=_BG_CARD,
                fg=_ACCENT_COBALT,
                font=("Helvetica", 12, "bold"),
                cursor="hand2",
            )
            title_lbl.pack(side="left")
            if snap.deep_link:
                title_lbl.bind("<Button-1>", lambda _e, u=snap.deep_link: self._safe_open(u))

            badge_text = f"{snap.badge_count}" + (" · 离线缓存" if snap.stale else "")
            tk.Label(
                hdr,
                text=badge_text,
                bg=_BG_CARD,
                fg=_STATUS_WARN if snap.stale else _INK_MUTED,
                font=("Helvetica", 10),
            ).pack(side="right")

            if not snap.items:
                tk.Label(
                    card,
                    text="当前无条目。",
                    bg=_BG_CARD,
                    fg=_INK_MUTED,
                    font=("Helvetica", 10),
                    anchor="w",
                ).pack(fill="x")
                continue

            for item in snap.items:
                row = tk.Frame(card, bg=_BG_CARD, pady=4, cursor="hand2")
                row.pack(fill="x")
                prefix = f"[{item.badge}] " if item.badge else ""
                row_title = tk.Label(
                    row,
                    text=f"{prefix}{item.title}",
                    bg=_BG_CARD,
                    fg=_INK_PRIMARY,
                    font=("Helvetica", 11, "bold"),
                    anchor="w",
                    justify="left",
                    wraplength=330,
                )
                row_title.pack(fill="x")
                if item.subtitle:
                    row_sub = tk.Label(
                        row,
                        text=item.subtitle,
                        bg=_BG_CARD,
                        fg=_INK_MUTED,
                        font=("Helvetica", 10),
                        anchor="w",
                        justify="left",
                        wraplength=330,
                    )
                    row_sub.pack(fill="x")
                    row_sub.bind("<Button-1>", lambda _e, u=item.deep_link: self._safe_open(u))
                row.bind("<Button-1>", lambda _e, u=item.deep_link: self._safe_open(u))
                row_title.bind("<Button-1>", lambda _e, u=item.deep_link: self._safe_open(u))

    def _render_settings(self) -> None:
        import tkinter as tk

        if self._settings_frame is None:
            return
        for child in self._settings_frame.winfo_children():
            child.destroy()
        if not self._show_settings:
            self._settings_frame.pack_forget()
            return
        self._settings_frame.pack(fill="x", padx=12, pady=(0, 8))

        tk.Label(
            self._settings_frame,
            text="卡片启用与条数设置",
            bg=_BG_CARD,
            fg=_ACCENT_COBALT,
            font=("Helvetica", 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 4))

        for plug in self.controller.list_plugins():
            pid = str(plug["plugin_id"])
            row = tk.Frame(self._settings_frame, bg=_BG_CARD)
            row.pack(fill="x", pady=2)
            enabled_var = tk.BooleanVar(value=bool(plug["enabled"]))

            def _toggle(p_id: str = pid, var: Any = enabled_var) -> None:
                self.controller.set_plugin_enabled(p_id, bool(var.get()))
                self.refresh_and_render()

            tk.Checkbutton(
                row,
                text=f"{plug['name']} (v{plug['version']})",
                variable=enabled_var,
                command=_toggle,
                bg=_BG_CARD,
                fg=_INK_PRIMARY,
                activebackground=_BG_CARD,
            ).pack(side="left")

            limit_var = tk.StringVar(value=str(plug["max_items"]))

            def _update_limit(p_id: str = pid, var: Any = limit_var) -> None:
                try:
                    self.controller.set_max_items(p_id, int(var.get()))
                    self.refresh_and_render()
                except ValueError:
                    pass

            spin = tk.Spinbox(row, from_=1, to=20, width=3, textvariable=limit_var, command=_update_limit)
            spin.pack(side="right")

    def _safe_open(self, url: str) -> None:
        if not url:
            return
        try:
            self.controller.open_deep_link(url)
        except Exception:
            pass

    def refresh_and_render(self) -> None:
        self.request_refresh_async()

    def _schedule_tick(self) -> None:
        if self._root is None or self._stop_event.is_set():
            return
        self.request_refresh_async()
        self._root.after(self.refresh_interval_ms, self._schedule_tick)

    def run(self) -> int:
        import tkinter as tk

        root = tk.Tk()
        self._root = root
        root.title("Doraku Widget")
        root.geometry("390x560")
        root.configure(bg=_BG_CANVAS)
        root.attributes("-topmost", self.controller.config.always_on_top)

        topbar = tk.Frame(root, bg=_BG_CANVAS, padx=12, pady=8)
        topbar.pack(fill="x")
        tk.Label(
            topbar,
            text="Doraku",
            bg=_BG_CANVAS,
            fg=_ACCENT_COBALT,
            font=("Helvetica", 14, "bold"),
        ).pack(side="left")

        btn_bar = tk.Frame(topbar, bg=_BG_CANVAS)
        btn_bar.pack(side="right")

        self._pin_var = tk.BooleanVar(value=self.controller.config.always_on_top)

        def _toggle_pin() -> None:
            val = bool(self._pin_var.get())
            self.controller.set_always_on_top(val)
            root.attributes("-topmost", val)

        tk.Checkbutton(
            btn_bar,
            text="置顶",
            variable=self._pin_var,
            command=_toggle_pin,
            bg=_BG_CANVAS,
            fg=_INK_MUTED,
        ).pack(side="left", padx=(0, 4))

        def _toggle_settings() -> None:
            self._show_settings = not self._show_settings
            self._render_settings()

        tk.Button(btn_bar, text="设置", command=_toggle_settings, relief="flat").pack(side="left", padx=2)
        tk.Button(btn_bar, text="刷新", command=self.refresh_and_render, relief="flat").pack(side="left", padx=2)

        self._status_label = tk.Label(
            root,
            text="连接守护进程中...",
            bg=_BG_CANVAS,
            fg=_INK_MUTED,
            font=("Helvetica", 10),
            anchor="w",
            padx=12,
        )
        self._status_label.pack(fill="x", pady=(0, 6))

        self._settings_frame = tk.Frame(
            root,
            bg=_BG_CARD,
            highlightbackground=_BORDER,
            highlightthickness=1,
            padx=10,
            pady=8,
        )

        canvas = tk.Canvas(root, bg=_BG_CANVAS, highlightthickness=0)
        scrollbar = tk.Scrollbar(root, orient="vertical", command=canvas.yview)
        self._cards_frame = tk.Frame(canvas, bg=_BG_CANVAS, padx=12, pady=4)
        self._cards_frame.bind(
            "<Configure>",
            lambda _e: canvas.configure(scrollregion=canvas.bbox("all")),
        )
        canvas.create_window((0, 0), window=self._cards_frame, anchor="nw", width=366)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        def _on_close() -> None:
            self._stop_event.set()
            root.destroy()

        root.protocol("WM_DELETE_WINDOW", _on_close)
        self._render_cards()
        self.request_refresh_async()
        self._start_sse_watcher()
        root.after(200, self._poll_refresh_queue)
        root.after(self.refresh_interval_ms, self._schedule_tick)
        root.mainloop()
        self._stop_event.set()
        return 0
