#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from doraku.config import load_config
from doraku.storage.migration_v2 import run_migration_cli


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate an existing Doraku v1 vault & database to Wiki v2 format with Git tags.",
    )
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--vault-dir", default=None, help="Override vault directory")
    parser.add_argument("--runtime-dir", default=None, help="Override runtime directory")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without modifying files, git, or DB")
    parser.add_argument("--skip-llm", action="store_true", help="Skip LLM core regeneration and focus tagging")
    args = parser.parse_args(argv)

    cfg = load_config(Path(args.config) if args.config else None)
    if args.vault_dir:
        cfg.vault_dir = Path(args.vault_dir).expanduser().resolve()
    if args.runtime_dir:
        cfg.runtime_dir = Path(args.runtime_dir).expanduser().resolve()

    res = asyncio.run(run_migration_cli(cfg, dry_run=bool(args.dry_run), skip_llm=bool(args.skip_llm)))
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
