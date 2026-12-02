from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from doraku.config import DorakuConfig

_API_TYPE_MAP = {
    "anthropic_message": "anthropic-messages",
    "openai_completion": "openai-completions",
    "openai_response": "openai-responses",
}


def _normalize_pi_base_url(base_url: str, pi_api: str) -> str:
    clean = base_url.rstrip("/")
    if pi_api in {"openai-completions", "openai-responses"} and not clean.endswith("/v1"):
        return f"{clean}/v1"
    return clean


def write_pi_models_json(cfg: DorakuConfig, pi_config_dir: Path) -> Path:
    """Write Pi Agent models.json mapping Doraku endpoints using ONLY $ENV_VAR secret references."""
    cfg_dir = Path(pi_config_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(cfg_dir, 0o700)
    except OSError:
        pass

    providers: dict[str, dict[str, Any]] = {}

    all_endpoints = [cfg.batch_model, *cfg.strong_models.values()]
    for ep in all_endpoints:
        pi_api = _API_TYPE_MAP[ep.llm_type]
        prov_name = ep.provider_name or f"doraku-{pi_api}"
        if prov_name not in providers:
            providers[prov_name] = {
                "baseUrl": _normalize_pi_base_url(ep.llm_base_url, pi_api),
                "api": pi_api,
                "apiKey": f"${ep.llm_api_key_env}",
                "models": [],
            }
        models_list = providers[prov_name]["models"]
        if not any(m["id"] == ep.llm_model for m in models_list):
            models_list.append(
                {
                    "id": ep.llm_model,
                    "maxTokens": ep.max_output_tokens,
                }
            )

    payload = {
        "$schema": "https://pi.dev/schemas/models.schema.json",
        "providers": providers,
    }
    models_path = cfg_dir / "models.json"
    models_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(models_path, 0o600)
    except OSError:
        pass
    return models_path


def sync_builtin_skills(vault_dir: Path, builtin_dir: Path) -> list[str]:
    """Copy built-in creation skills into vault/skills/<name>/ without overwriting user edits."""
    src_root = Path(builtin_dir)
    dst_root = Path(vault_dir) / "skills"
    dst_root.mkdir(parents=True, exist_ok=True)
    synced: list[str] = []
    if not src_root.exists():
        return synced

    for child in sorted(src_root.iterdir()):
        skill_md = child / "SKILL.md"
        if not child.is_dir() or not skill_md.exists():
            continue
        target_dir = dst_root / child.name
        target_dir.mkdir(parents=True, exist_ok=True)
        target_md = target_dir / "SKILL.md"
        if not target_md.exists():
            shutil.copy2(skill_md, target_md)
        synced.append(child.name)
    return synced
