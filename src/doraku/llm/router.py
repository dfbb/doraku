from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from doraku.config import DorakuConfig, ModelEndpointConfig, resolve_secret
from doraku.observability.logger import StructuredLogger

T = TypeVar("T", bound=BaseModel)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def _extract_json_text(raw: str) -> str:
    text = raw.strip()
    m = _CODE_FENCE_RE.search(text)
    if m:
        text = m.group(1).strip()
    if text.startswith("{") or text.startswith("["):
        return text
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        return text[start : end + 1]
    return text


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
        client: httpx.AsyncClient | None = None,
        timeout: float = 90.0,
    ) -> None:
        self.cfg = cfg
        self.runtime_dir = Path(runtime_dir)
        self.logger = logger
        self._client = client
        self.timeout = timeout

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

        cur_prompt = prompt
        cur_max_tokens = max_tokens
        last_err: Exception | None = None
        for attempt in range(3):
            t0 = time.monotonic()
            raw_text, usage, finish_reason = await self._call_provider(
                ep, api_key, sys_prompt, cur_prompt, cur_max_tokens
            )
            duration_ms = int((time.monotonic() - t0) * 1000)
            self.logger.log(
                "INFO",
                "llm.router",
                f"completed {schema_model.__name__} via {ep.llm_model}",
                duration_ms=duration_ms,
                retry=attempt,
                detail={"model": ep.llm_model, "finish_reason": finish_reason, "usage": usage},
            )
            try:
                candidate = _extract_json_text(raw_text)
                parsed = json.loads(candidate)
                return schema_model.model_validate(parsed)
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
                    },
                )
                cur_prompt = (
                    f"{prompt}\n\n[Previous response failed JSON/schema validation: {str(exc)[:240]}. "
                    "Respond ONLY with concise valid JSON matching the schema.]"
                )

        raise RuntimeError(f"LLM failed to produce valid {schema_model.__name__}: {last_err}")
