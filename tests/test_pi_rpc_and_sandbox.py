from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from doraku.agent.pi_config import sync_builtin_skills, write_pi_models_json
from doraku.agent.pi_rpc import PiRpcClient, PiRpcEvent, PiSandboxPolicy, PiUnavailableError
from doraku.config import load_config
from doraku.observability.logger import StructuredLogger


def write_fake_pi_script(script_path: Path) -> Path:
    script = f"""#!{sys.executable}
import json, sys

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    cmd = json.loads(line)
    msg = cmd.get("message", "")
    req_id = cmd.get("id")
    if msg == "__CRASH__":
        sys.stderr.write("fatal crash\\n")
        sys.stderr.flush()
        sys.exit(1)
    if msg == "__REAL_PI_PROTOCOL__":
        print(json.dumps({{"id": req_id, "type": "response", "command": "prompt", "success": True, "data": {{"disposition": "started"}}}}), flush=True)
        print(json.dumps({{"type": "message_update", "assistantMessageEvent": {{"type": "text_delta", "delta": "Hello "}}}}), flush=True)
        print(json.dumps({{"type": "message_update", "assistantMessageEvent": {{"type": "text_delta", "delta": "Pi!"}}}}), flush=True)
        print(json.dumps({{"type": "agent_settled"}}), flush=True)
    else:
        print(json.dumps({{"id": req_id, "type": "delta", "delta": "echo:" + msg}}), flush=True)
        print(json.dumps({{"id": req_id, "type": "response", "command": "prompt", "success": True, "data": {{"disposition": "handled", "text": "echo:" + msg}}}}), flush=True)
"""
    script_path.write_text(script, encoding="utf-8")
    os.chmod(script_path, 0o755)
    return script_path


def test_models_json_maps_sudocode_protocols_without_plaintext_secrets(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CLAUDE_TOKEN", "sk-ant-real-secret-do-not-write")
    monkeypatch.setenv("GPT_TOKEN", "sk-gpt-real-secret-do-not-write")
    cfg = load_config(runtime_dir=tmp_path / "rt")
    path = write_pi_models_json(cfg, tmp_path / "pi-config")
    raw = path.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["providers"]["sudocode-claude"]["api"] == "anthropic-messages"
    assert data["providers"]["sudocode-claude"]["apiKey"] == "$CLAUDE_TOKEN"
    assert data["providers"]["sudocode-gpt"]["api"] == "openai-completions"
    assert data["providers"]["sudocode-gpt"]["apiKey"] == "$GPT_TOKEN"
    assert "sk-" not in raw


def test_sandbox_allows_staging_and_blocks_vault_writes(tmp_path: Path):
    policy = PiSandboxPolicy(vault_dir=tmp_path / "vault", staging_dir=tmp_path / "rt/staging/s1")
    policy.assert_write_allowed(tmp_path / "rt/staging/s1/deck.pptx")
    with pytest.raises(PermissionError):
        policy.assert_write_allowed(tmp_path / "vault/wiki/me/worldview.md")
    with pytest.raises(PermissionError):
        policy.assert_write_allowed(tmp_path / "rt/staging/s1/../../vault/wiki/me/focus.md")

    env = policy.build_session_env({"PATH": "/usr/bin"}, tmp_path / "pi-config")
    assert env["PI_CODING_AGENT_DIR"] == str((tmp_path / "pi-config").resolve())
    assert env["DORAKU_STAGING_DIR"] == str((tmp_path / "rt/staging/s1").resolve())


@pytest.mark.asyncio
async def test_pi_rpc_streams_jsonl_events_and_handles_process_crash(tmp_path: Path):
    fake_pi = write_fake_pi_script(tmp_path / "fake_pi.py")
    policy = PiSandboxPolicy(vault_dir=tmp_path / "vault", staging_dir=tmp_path / "rt/staging/s1")
    client = PiRpcClient(
        fake_pi,
        tmp_path / "pi-config",
        policy,
        StructuredLogger(tmp_path / "logs", mirror_stdout=False),
    )
    await client.start("sudocode-claude", "claude-sonnet-5-5")
    try:
        events = [e async for e in client.prompt("hello")]
        assert all(isinstance(e, PiRpcEvent) for e in events)
        assert any(e.type == "delta" for e in events) and events[-1].type == "response"

        real_events = [e async for e in client.prompt("__REAL_PI_PROTOCOL__")]
        deltas = "".join(e.payload.get("delta", "") for e in real_events if e.type == "delta")
        assert deltas == "Hello Pi!"

        with pytest.raises(PiUnavailableError):
            _ = [e async for e in client.prompt("__CRASH__")]
    finally:
        await client.close()


def test_sync_builtin_skills_copies_all_three_skills(tmp_path: Path):
    builtin_dir = Path(__file__).resolve().parents[1] / "builtin_skills"
    vault = tmp_path / "vault"
    synced = sync_builtin_skills(vault, builtin_dir)
    assert set(synced) == {"speech-ppt", "viewpoint-blog", "social-post"}
    ppt_skill = (vault / "skills/speech-ppt/SKILL.md").read_text(encoding="utf-8")
    assert "P01" in ppt_skill and "deck.pptx" in ppt_skill and "used_viewpoints" in ppt_skill
