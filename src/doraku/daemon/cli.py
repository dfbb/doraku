from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import uvicorn

from doraku.api.app import create_app
from doraku.config import DorakuConfig, load_config
from doraku.daemon.reinit import reinit_workspace
from doraku.daemon.service import (
    install_service,
    run_doctor,
    service_status,
    start_service,
    stop_service,
    uninstall_service,
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _run_reinit_if_requested(cfg: DorakuConfig, *, reinit: bool) -> bool:
    if not reinit:
        return True
    try:
        res = reinit_workspace(cfg)
        print(
            f"Reinitialized blank wiki version (old wiki tagged as {res.get('reinit_tag')}, "
            f"new commit {res.get('new_commit', '')[:8]})."
        )
        return True
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return False


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "widget":
        from doraku.widget.cli import main as widget_main

        extra = raw_argv[1:]
        if extra and extra[0] == "--":
            extra = extra[1:]
        return widget_main(extra)

    parser = argparse.ArgumentParser(prog="doraku", description="Doraku local research & writing daemon CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Run the Doraku HTTP/SSE daemon in the foreground")
    serve_p.add_argument("--host", default=None, help="Bind host (default from config/env)")
    serve_p.add_argument("--port", type=int, default=None, help="Bind port (default from config/env)")
    serve_p.add_argument(
        "--reinit",
        action="store_true",
        help="Reset crawled/compiled state before starting (preserves config, cookies, skills, works, viewpoints)",
    )

    svc_p = sub.add_parser("service", help="Manage Linux background daemon service")
    svc_p.add_argument(
        "action",
        choices=["install", "uninstall", "start", "stop", "status", "doctor"],
        help="Service action",
    )
    svc_p.add_argument(
        "--reinit",
        action="store_true",
        help="Only valid with `service start`: reset crawled/compiled state before starting service",
    )

    cookies_p = sub.add_parser("cookies", help="Manage local Netscape cookie jars in runtime/state/cookies")
    cookies_sub = cookies_p.add_subparsers(dest="cookies_action", required=True)
    cookies_imp = cookies_sub.add_parser("import", help="Import a local Netscape cookies.txt file")
    cookies_imp.add_argument("cookie_file", help="Path to Netscape cookies.txt")
    cookies_imp.add_argument("--platform", default=None, help="Optional single platform filter")
    cookies_sub.add_parser("status", help="Show non-secret cookie status per platform")

    tui_p = sub.add_parser("tui", help="Launch the Doraku Textual terminal workbench")
    tui_p.add_argument("--url", default=None, help="Daemon base URL (default from config)")
    tui_p.add_argument("--token", default=None, help="Bearer token (default from runtime/state/session.token)")

    widget_p = sub.add_parser("widget", help="Launch the Doraku desktop Widget host")
    widget_p.add_argument("widget_args", nargs=argparse.REMAINDER, help="Arguments passed to doraku-widget")

    args = parser.parse_args(argv)
    cfg = load_config()

    if args.command == "widget":
        from doraku.widget.cli import main as widget_main

        extra = list(args.widget_args or [])
        if extra and extra[0] == "--":
            extra = extra[1:]
        return widget_main(extra)

    if args.command == "tui":
        from doraku.tui.app import DorakuTuiApp
        from doraku.tui.client import DorakuHttpClient, resolve_tui_token

        public_host = "127.0.0.1" if cfg.host in {"0.0.0.0", "::", ""} else cfg.host
        base_url = args.url or f"http://{public_host}:{cfg.port}"
        token = resolve_tui_token(cfg.runtime_dir, args.token)
        client = DorakuHttpClient(base_url, token=token)
        DorakuTuiApp(client).run()
        return 0

    if args.command == "cookies":
        from doraku.ingest.cookies import CookieStore

        store = CookieStore(cfg.state_dir)
        if args.cookies_action == "import":
            counts = store.import_netscape_file(Path(args.cookie_file), platform=args.platform)
            print(json.dumps({"imported": counts, "statuses": store.all_statuses()}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(store.all_statuses(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "serve":
        if args.host:
            cfg.host = args.host
        if args.port:
            cfg.port = args.port
        if not _run_reinit_if_requested(cfg, reinit=bool(args.reinit)):
            return 1
        app = create_app(cfg)
        uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="info")
        return 0

    if args.command == "service" and args.reinit and args.action != "start":
        parser.error("--reinit is only supported with 'doraku service start'")

    ctl_script = _repo_root() / "scripts" / "doraku-ctl.sh"
    if args.action == "install":
        res = install_service(cfg, ctl_script=ctl_script)
    elif args.action == "uninstall":
        res = uninstall_service(cfg)
    elif args.action == "start":
        if not _run_reinit_if_requested(cfg, reinit=bool(args.reinit)):
            return 1
        res = start_service(cfg, ctl_script=ctl_script)
    elif args.action == "stop":
        res = stop_service(cfg)
    elif args.action == "status":
        res = service_status(cfg)
    elif args.action == "doctor":
        res = run_doctor(cfg=cfg, repo_root=_repo_root())
    else:
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
