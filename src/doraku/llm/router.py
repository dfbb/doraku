from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import re
import time
from pathlib import Path
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from doraku.config import DorakuConfig, ModelEndpointConfig, resolve_secret
from doraku.observability.logger import StructuredLogger
from doraku.storage.db import Database

T = TypeVar("T", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_LLM_CALL_CONTEXT: ContextVar[tuple[str, str]] = ContextVar("doraku_llm_call_ctx", default=("", ""))

UsageListener = Callable[[dict[str, Any]], None]


@contextmanager
def bind_llm_usage_context(run_id: str, stage: str = "") -> Iterator[None]:
    """Attach pipeline run_id and stage to nested LLMRouter calls in this async task."""
    token = _LLM_CALL_CONTEXT.set((str(run_id or ""), str(stage or "")))
    try:
        yield
    finally:
        _LLM_CALL_CONTEXT.reset(token)


def extract_token_counts(usage: dict[str, Any] | None) -> tuple[int, int, int]:
    """Normalize provider usage dicts (OpenAI / Anthropic / Responses) to (prompt, completion, total)."""
    if not isinstance(usage, dict):
        return 0, 0, 0

    def _int_val(key: str) -> int:
        raw = usage.get(key)
        try:
            return max(0, int(raw or 0))
        except (TypeError, ValueError):
            return 0

    prompt = _int_val("prompt_tokens") or _int_val("input_tokens")
    completion = _int_val("completion_tokens") or _int_val("output_tokens")
    total = _int_val("total_tokens")
    if total < prompt + completion:
        total = prompt + completion
    return prompt, completion, total


def _strip_outer_code_fence(text: str) -> str:
    s = text.strip()
    if not s.startswith("```"):
        return s
    first_nl = s.find("\n")
    if first_nl == -1:
        return s
    inner = s[first_nl + 1 :]
    last_fence = inner.rfind("```")
    if last_fence != -1 and inner[last_fence + 3 :].strip() == "":
        return inner[:last_fence].strip()
    return s


def _extract_json_text(raw: str) -> str:
    text = _strip_outer_code_fence(raw)
    if text.startswith("{") or text.startswith("["):
        return text
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


def _iter_json_candidates(raw: str) -> list[Any]:
    """Extract valid JSON objects from LLM text without breaking on inner Markdown code fences or trailing data."""
    stripped = raw.strip()
    if not stripped:
        return []
    cleaned = _strip_outer_code_fence(stripped)
    sources = [cleaned] if cleaned == stripped else [cleaned, stripped]
    candidates: list[Any] = []
    seen_json: set[str] = set()

    for strict in (True, False):
        decoder = json.JSONDecoder(strict=strict)
        for text in sources:
            # Fast path: whole text or prefix parses directly (handles trailing 'Extra data')
            try:
                obj, _ = decoder.raw_decode(text)
                if isinstance(obj, (dict, list)):
                    key = json.dumps(obj, sort_keys=True, ensure_ascii=False)
                    if key not in seen_json:
                        seen_json.add(key)
                        candidates.append(obj)
            except json.JSONDecodeError:
                pass

            # Scan balanced '{' objects (handles leading prose / code fences / multiple objects)
            pos = 0
            while True:
                idx = text.find("{", pos)
                if idx == -1:
                    break
                try:
                    obj, end = decoder.raw_decode(text, idx)
                    if isinstance(obj, dict):
                        key = json.dumps(obj, sort_keys=True, ensure_ascii=False)
                        if key not in seen_json:
                            seen_json.add(key)
                            candidates.append(obj)
                        pos = end
                        continue
                except json.JSONDecodeError:
                    pass
                pos = idx + 1
        if candidates:
            break
    return candidates


def _build_endpoint_url(base_url: str, suffix: str) -> str:
    clean = base_url.rstrip("/")
    if clean.endswith("/v1"):
        return f"{clean}/{suffix.lstrip('/')}"
    return f"{clean}/v1/{suffix.lstrip('/')}"


class LLMRouter:
    def __init__(
        self,
        cfg: DorakuConfig,
        runtime_dir: Path,
        logger: StructuredLogger,
        *,
        db: Database | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 90.0,
    ) -> None:
        self.cfg = cfg
        self.runtime_dir = Path(runtime_dir)
        self.logger = logger
        self.db = db
        self._client = client
        self.timeout = timeout
        self._usage_listeners: list[UsageListener] = []
        self._active_models_by_run: dict[str, str] = {}
        self.last_active_model: str = cfg.batch_model.llm_model

    def add_usage_listener(self, listener: UsageListener) -> None:
        self._usage_listeners.append(listener)

    def active_model_for_run(self, run_id: str | None = None) -> str:
        if run_id and run_id in self._active_models_by_run:
            return self._active_models_by_run[run_id]
        return self.last_active_model or self.cfg.batch_model.llm_model

    def _record_usage_event(
        self,
        *,
        run_id: str,
        stage: str,
        model: str,
        schema_name: str,
        usage: dict[str, Any],
        duration_ms: int,
    ) -> dict[str, Any]:
        prompt_tokens, completion_tokens, total_tokens = extract_token_counts(usage)
        dur_sec = max(0.001, duration_ms / 1000.0)
        basis_tokens = completion_tokens if completion_tokens > 0 else total_tokens
        tps = round(basis_tokens / dur_sec, 1) if basis_tokens > 0 else 0.0
        now_iso = datetime.now(timezone.utc).isoformat()
        event = {
            "run_id": run_id,
            "stage": stage,
            "model": model,
            "schema_name": schema_name,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
            "duration_ms": duration_ms,
            "tps": tps,
            "created_at": now_iso,
        }
        if self.db is not None:
            try:
                with self.db.connect() as conn:
                    conn.execute(
                        """
                        INSERT INTO llm_usage(
                            run_id, stage, model, schema_name,
                            prompt_tokens, completion_tokens, total_tokens,
                            duration_ms, tps, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            run_id,
                            stage,
                            model,
                            schema_name,
                            prompt_tokens,
                            completion_tokens,
                            total_tokens,
                            duration_ms,
                            tps,
                            now_iso,
                        ),
                    )
            except Exception as exc:
                self.logger.log("WARN", "llm.router", f"failed to persist llm_usage: {exc}")

        for listener in list(self._usage_listeners):
            try:
                listener(event)
            except Exception:
                pass
        return event

    def resolve_endpoint(self, model_alias: str) -> ModelEndpointConfig:
        if model_alias == "batch" or model_alias == self.cfg.batch_model.llm_model:
            return self.cfg.batch_model
        if model_alias == "strong":
            return self.cfg.strong_models[self.cfg.strong_default_model]
        if model_alias in self.cfg.strong_models:
            return self.cfg.strong_models[model_alias]
        raise KeyError(f"Unknown model alias: {model_alias}")

    async def _call_provider(
        self,
        ep: ModelEndpointConfig,
        api_key: str,
        system: str,
        user_prompt: str,
        max_tokens: int,
        *,
        force_json_mode: bool = False,
    ) -> tuple[str, dict[str, Any], str]:
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout)
        effective_max = min(max_tokens, ep.max_output_tokens)
        try:
            if ep.llm_type == "anthropic_message":
                url = _build_endpoint_url(ep.llm_base_url, "messages")
                headers = {
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                }
                payload: dict[str, Any] = {
                    "model": ep.llm_model,
                    "max_tokens": effective_max,
                    "messages": [{"role": "user", "content": user_prompt}],
                }
                if system:
                    payload["system"] = system
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                parts = [
                    str(blk.get("text", ""))
                    for blk in (data.get("content") or [])
                    if isinstance(blk, dict) and blk.get("type") == "text"
                ]
                return "\n".join(parts), dict(data.get("usage") or {}), str(data.get("stop_reason") or "")

            if ep.llm_type == "openai_response":
                url = _build_endpoint_url(ep.llm_base_url, "responses")
                headers = {
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                }
                payload = {
                    "model": ep.llm_model,
                    "max_output_tokens": effective_max,
                    "input": (f"{system}\n\n{user_prompt}" if system else user_prompt),
                }
                resp = await client.post(url, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                text = str(data.get("output_text") or "")
                if not text and isinstance(data.get("output"), list):
                    chunks: list[str] = []
                    for item in data["output"]:
                        for part in item.get("content") or []:
                            if "text" in part:
                                chunks.append(str(part["text"]))
                    text = "\n".join(chunks)
                return text, dict(data.get("usage") or {}), str(data.get("status") or "")

            # Default: openai_completion
            url = _build_endpoint_url(ep.llm_base_url, "chat/completions")
            headers = {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
            messages: list[dict[str, str]] = []
            if system:
                messages.append({"role": "system", "content": system})
            messages.append({"role": "user", "content": user_prompt})
            payload = {
                "model": ep.llm_model,
                "messages": messages,
                "max_tokens": effective_max,
                "temperature": 0.2,
            }
            if force_json_mode and (
                ep.provider_name.lower() == "deepseek" or "deepseek" in ep.llm_base_url.lower()
            ):
                payload["response_format"] = {"type": "json_object"}
            resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            choice = data["choices"][0]
            text = str(choice["message"].get("content") or "")
            finish_reason = str(choice.get("finish_reason") or "")
            return text, dict(data.get("usage") or {}), finish_reason
        finally:
            if owns_client:
                await client.aclose()

    async def complete_json(
        self,
        prompt: str,
        schema_model: type[T],
        *,
        model_alias: str = "batch",
        system: str = "",
        max_tokens: int = 16384,
    ) -> T:
        ep = self.resolve_endpoint(model_alias)
        api_key = resolve_secret(ep.llm_api_key_env, self.runtime_dir)
        if not api_key:
            raise RuntimeError(f"Missing API secret in env/secrets.env: {ep.llm_api_key_env}")

        schema_json = json.dumps(schema_model.model_json_schema(), ensure_ascii=False)
        sys_prompt = (
            (system.strip() + "\n\n" if system.strip() else "")
            + "Return ONLY a valid JSON object matching this JSON Schema. Do not wrap in commentary.\n"
            + f"Schema: {schema_json}"
        )

        run_id, stage = _LLM_CALL_CONTEXT.get()
        self.last_active_model = ep.llm_model
        if run_id:
            self._active_models_by_run[run_id] = ep.llm_model

        cur_prompt = prompt
        cur_max_tokens = max_tokens
        last_err: Exception | None = None
        for attempt in range(3):
            t0 = time.monotonic()
            raw_text, usage, finish_reason = await self._call_provider(
                ep,
                api_key,
                sys_prompt,
                cur_prompt,
                cur_max_tokens,
                force_json_mode=(attempt >= 1),
            )
            duration_ms = max(1, int((time.monotonic() - t0) * 1000))
            usage_event = self._record_usage_event(
                run_id=run_id,
                stage=stage,
                model=ep.llm_model,
                schema_name=schema_model.__name__,
                usage=usage,
                duration_ms=duration_ms,
            )
            self.logger.log(
                "INFO",
                "llm.router",
                f"completed {schema_model.__name__} via {ep.llm_model}",
                duration_ms=duration_ms,
                retry=attempt,
                detail={
                    "model": ep.llm_model,
                    "finish_reason": finish_reason,
                    "usage": usage,
                    "tps": usage_event["tps"],
                },
            )
            try:
                candidates = _iter_json_candidates(raw_text)
                if not candidates:
                    # Trigger a descriptive JSONDecodeError for retry diagnostics
                    json.loads(_extract_json_text(raw_text))
                validation_err: ValidationError | None = None
                for parsed in candidates:
                    try:
                        return schema_model.model_validate(parsed)
                    except ValidationError as verr:
                        validation_err = verr
                if validation_err is not None:
                    raise validation_err
                raise json.JSONDecodeError("No JSON object found", raw_text, 0)
            except (json.JSONDecodeError, ValidationError) as exc:
                last_err = exc
                if finish_reason in {"length", "max_tokens"} or not raw_text.strip():
                    cur_max_tokens = min(cur_max_tokens * 2, ep.max_output_tokens)
                self.logger.log(
                    "WARN",
                    "llm.router",
                    f"JSON schema retry for {schema_model.__name__}",
                    retry=attempt + 1,
                    error_kind=type(exc).__name__,
                    detail={
                        "error": str(exc)[:300],
                        "finish_reason": finish_reason,
                        "next_max_tokens": cur_max_tokens,
                        "raw_len": len(raw_text),
                        "raw_preview": raw_text.strip()[:160],
                    },
                )
                cur_prompt = (
                    f"{prompt}\n\n[Previous response failed JSON/schema validation: {str(exc)[:240]}. "
                    "Respond ONLY with a single raw JSON object starting with '{' and ending with '}'. "
                    "Do NOT wrap the JSON in markdown code fences, and escape newlines inside strings as \\n.]"
                )

        raise RuntimeError(f"LLM failed to produce valid {schema_model.__name__}: {last_err}")
