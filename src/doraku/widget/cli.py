from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from doraku.widget.client import WidgetApiClient, resolve_widget_token
from doraku.widget.host import WidgetHostController
from doraku.widget.store import SnapshotStore


def _default_state_dir() -> Path:
    return Path.home() / ".local" / "share" / "doraku-widget"


def _default_plugins_dir() -> Path:
    return Path.home() / ".config" / "doraku-widget" / "plugins"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="doraku-widget",
        description="Doraku lightweight cross-platform desktop Widget host (stdlib-only)",
    )
    parser.add_argument("--url", default="http://127.0.0.1:7788", help="Doraku daemon base URL")
    parser.add_argument("--token", default=None, help="Explicit Bearer session token")
    parser.add_argument("--token-file", default=None, help="Path to session.token file")
    parser.add_argument("--state-dir", default=None, help="Widget config & snapshot cache directory")
    parser.add_argument("--plugins-dir", default=None, help="Directory containing third-party *.py widget plugins")
    parser.add_argument("--no-entry-points", action="store_true", help="Disable importlib.metadata entry point discovery")
    parser.add_argument("--enable", action="append", default=[], help="Enable a widget plugin by ID")
    parser.add_argument("--disable", action="append", default=[], help="Disable a widget plugin by ID")
    parser.add_argument("--max-items", action="append", default=[], help="Set card item limit as <plugin_id>=<N>")
    parser.add_argument("--once", action="store_true", help="Refresh once and print cards without opening GUI")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output (with --once/--headless)")
    parser.add_argument("--headless", action="store_true", help="Force headless output mode (no Tkinter window)")
    parser.add_argument("--refresh-sec", type=int, default=30, help="GUI refresh interval in seconds")
    args = parser.parse_args(argv)

    token_file = Path(args.token_file) if args.token_file else None
    token = args.token.strip() if args.token else ""
    state_dir = Path(args.state_dir) if args.state_dir else _default_state_dir()
    plugins_dir = Path(args.plugins_dir) if args.plugins_dir else _default_plugins_dir()

    client = WidgetApiClient(args.url, token=token, token_file=token_file)
    store = SnapshotStore(state_dir)
    controller = WidgetHostController(
        client,
        store,
        plugins_dir=plugins_dir,
        include_entry_points=not args.no_entry_points,
    )

    for pid in args.enable:
        controller.set_plugin_enabled(pid, True)
    for pid in args.disable:
        controller.set_plugin_enabled(pid, False)
    for spec in args.max_items:
        if "=" not in spec:
            raise SystemExit(f"Invalid --max-items format (expected id=N): {spec}")
        pid, raw_n = spec.split("=", 1)
        controller.set_max_items(pid.strip(), int(raw_n.strip()))

    if args.once or args.headless:
        summary = controller.refresh_all()
        cards = [snap.to_dict() for snap in controller.get_visible_snapshots()]
        payload = {
            "online": summary["online"],
            "last_synced_at": summary["last_synced_at"],
            "cards": cards,
            "plugins": controller.list_plugins(),
            "errors": summary["errors"],
            "discovery_errors": controller.discovery_errors,
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            status = "ONLINE" if payload["online"] else "OFFLINE (cached)"
            print(f"Doraku Widget [{status}] last_synced={payload['last_synced_at'] or 'never'}")
            for c in cards:
                print(f"\n== {c['title']} ({c['badge_count']}) ==")
                for item in c["items"]:
                    badge = f"[{item['badge']}] " if item.get("badge") else ""
                    print(f"  - {badge}{item['title']} -> {item['deep_link']}")
        return 0

    from doraku.widget.tk_ui import DorakuWidgetWindow

    win = DorakuWidgetWindow(controller, refresh_interval_ms=max(5, args.refresh_sec) * 1000)
    return win.run()


if __name__ == "__main__":
    sys.exit(main())
