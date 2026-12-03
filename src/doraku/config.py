from __future__ import annotations

import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field

LlmApiType = Literal["openai_completion", "openai_response", "anthropic_message"]


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def local_today(timezone_name: str = "Asia/Shanghai", *, now: datetime | None = None) -> date:
    """Return the local calendar date for the configured timezone."""
    ref = now or _utc_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(timezone_name or "Asia/Shanghai")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    return ref.astimezone(tz).date()


class ModelEndpointConfig(BaseModel):
    llm_model: str
    llm_type: LlmApiType
    llm_base_url: str
    llm_api_key_env: str
    max_output_tokens: int = 8192
    provider_name: str = ""


def default_batch_model() -> ModelEndpointConfig:
    return ModelEndpointConfig(
        llm_model="deepseek-flash",
        llm_type="openai_completion",
        llm_base_url="https://api.deepseek.com/",
        llm_api_key_env="DEEPSEEK_TOKEN",
        max_output_tokens=393216,
        provider_name="deepseek",
    )


def default_strong_models() -> dict[str, ModelEndpointConfig]:
    return {
        "claude-opus-5-5": ModelEndpointConfig(
            llm_model="claude-opus-5-5",
            llm_type="anthropic_message",
            llm_base_url="https://sudocode.run",
            llm_api_key_env="CLAUDE_TOKEN",
            max_output_tokens=8192,
            provider_name="sudocode-claude",
        ),
        "claude-fable-5-2": ModelEndpointConfig(
            llm_model="claude-fable-5-2",
            llm_type="anthropic_message",
            llm_base_url="https://sudocode.run",
            llm_api_key_env="CLAUDE_TOKEN",
            max_output_tokens=8192,
            provider_name="sudocode-claude",
        ),
        "claude-sonnet-5-5": ModelEndpointConfig(
            llm_model="claude-sonnet-5-5",
            llm_type="anthropic_message",
            llm_base_url="https://sudocode.run",
            llm_api_key_env="CLAUDE_TOKEN",
            max_output_tokens=8192,
            provider_name="sudocode-claude",
        ),
        "gpt-6.2-astra": ModelEndpointConfig(
            llm_model="gpt-6.2-astra",
            llm_type="openai_completion",
            llm_base_url="https://sudocode.run",
            llm_api_key_env="GPT_TOKEN",
            max_output_tokens=8192,
            provider_name="sudocode-gpt",
        ),
        "gpt-6.2-sol": ModelEndpointConfig(
            llm_model="gpt-6.2-sol",
            llm_type="openai_completion",
            llm_base_url="https://sudocode.run",
            llm_api_key_env="GPT_TOKEN",
            max_output_tokens=8192,
            provider_name="sudocode-gpt",
        ),
    }


class DorakuConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 7788
    vault_dir: Path = Field(default_factory=lambda: Path.home() / "doraku-vault")
    runtime_dir: Path = Field(default_factory=lambda: Path.home() / ".local" / "share" / "doraku")
    owner_names: list[str] = Field(default_factory=list)
    personal_docs_dir: str = ""
    timezone: str = "Asia/Shanghai"
    daily_schedule_hour: int = 7
    daily_schedule_minute: int = 30
    log_retention_days: int = 14
    batch_model: ModelEndpointConfig = Field(default_factory=default_batch_model)
    strong_default_model: str = "claude-sonnet-5-5"
    strong_models: dict[str, ModelEndpointConfig] = Field(default_factory=default_strong_models)
    pi_bin: Path | None = None
    pi_config_dir: Path | None = None
    agent_reach_home: Path | None = None
    builtin_skills_dir: Path | None = None

    @property
    def db_path(self) -> Path:
        return self.runtime_dir / "state" / "doraku.db"

    @property
    def logs_dir(self) -> Path:
        return self.runtime_dir / "logs"

    @property
    def state_dir(self) -> Path:
        return self.runtime_dir / "state"

    @property
    def staging_dir(self) -> Path:
        return self.runtime_dir / "staging"

    def resolved_pi_bin(self) -> Path:
        if self.pi_bin is not None:
            return self.pi_bin
        env_val = os.environ.get("DORAKU_PI_BIN")
        if env_val:
            return Path(env_val)
        return _project_root() / "3rd" / "runtime" / "pi" / "node_modules" / ".bin" / "pi"

    def resolved_pi_config_dir(self) -> Path:
        if self.pi_config_dir is not None:
            return self.pi_config_dir
        env_val = os.environ.get("DORAKU_PI_CONFIG_DIR")
        if env_val:
            return Path(env_val)
        return self.runtime_dir / "pi-config"

    def resolved_agent_reach_home(self) -> Path:
        if self.agent_reach_home is not None:
            return self.agent_reach_home
        env_val = os.environ.get("DORAKU_AGENT_REACH_HOME")
        if env_val:
            return Path(env_val)
        return _project_root() / "3rd" / "runtime" / "agent-reach-home"

    def resolved_builtin_skills_dir(self) -> Path:
        if self.builtin_skills_dir is not None:
            return self.builtin_skills_dir
        env_val = os.environ.get("DORAKU_BUILTIN_SKILLS_DIR")
        if env_val:
            return Path(env_val)
        return _project_root() / "builtin_skills"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def load_config(runtime_dir: Path | None = None) -> DorakuConfig:
    env_rt = os.environ.get("DORAKU_RUNTIME_DIR")
    resolved_rt = (
        Path(runtime_dir)
        if runtime_dir is not None
        else (Path(env_rt) if env_rt else Path.home() / ".local" / "share" / "doraku")
    )
    _ensure_private_dir(resolved_rt)

    raw_data: dict = {}
    cfg_file = resolved_rt / "config.yaml"
    if cfg_file.exists():
        loaded = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_data = loaded

    raw_data["runtime_dir"] = str(resolved_rt)
    if "DORAKU_VAULT_DIR" in os.environ:
        raw_data["vault_dir"] = os.environ["DORAKU_VAULT_DIR"]
    if "DORAKU_HOST" in os.environ:
        raw_data["host"] = os.environ["DORAKU_HOST"]
    if "DORAKU_PORT" in os.environ:
        raw_data["port"] = int(os.environ["DORAKU_PORT"])

    return DorakuConfig.model_validate(raw_data)


def save_config(cfg: DorakuConfig) -> None:
    _ensure_private_dir(cfg.runtime_dir)
    cfg_file = cfg.runtime_dir / "config.yaml"
    payload = cfg.model_dump(mode="json")
    rendered = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)

    fd, tmp_name = tempfile.mkstemp(prefix=".config.", suffix=".tmp", dir=str(cfg.runtime_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(rendered)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, cfg_file)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def resolve_secret(env_name: str, runtime_dir: Path) -> str | None:
    val = os.environ.get(env_name)
    if val:
        return val.strip()

    secrets_path = Path(runtime_dir) / "secrets.env"
    if not secrets_path.exists():
        return None

    for raw_line in secrets_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key.strip() != env_name:
            continue
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {"'", '"'}:
            cleaned = cleaned[1:-1]
        return cleaned or None
    return None
