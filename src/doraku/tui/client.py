from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx


def resolve_tui_token(runtime_dir: Path, explicit_token: str | None = None) -> str:
    if explicit_token and explicit_token.strip():
        return explicit_token.strip()
    token_file = Path(runtime_dir) / "state" / "session.token"
    if token_file.exists():
        return token_file.read_text(encoding="utf-8", errors="replace").strip()
    return ""


class DorakuHttpClient:
    """Pure HTTP/SSE client for the Doraku Textual TUI (zero direct SQLite/Vault bypass)."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:7788",
        token: str = "",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token.strip()
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": timeout,
        }
        if transport is not None:
            kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**kwargs)

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _req_json(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = self._headers()
        extra = kwargs.pop("headers", None)
        if extra:
            headers.update(extra)
        resp = await self._client.request(method, path, headers=headers, **kwargs)
        resp.raise_for_status()
        return resp.json()

    async def _post_sse(self, path: str, payload: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        headers = self._headers()
        headers["Accept"] = "text/event-stream"
        async with self._client.stream("POST", path, headers=headers, json=payload) as resp:
            resp.raise_for_status()
            async for raw_line in resp.aiter_lines():
                line = raw_line.strip()
                if not line.startswith("data: "):
                    continue
                try:
                    ev = json.loads(line[6:])
                    if isinstance(ev, dict):
                        yield ev
                except json.JSONDecodeError:
                    continue

    # --- Reading & Documents ---
    async def get_today_feed(self) -> dict[str, Any]:
        return await self._req_json("GET", "/api/v1/feed/today")

    async def refresh_feed(self) -> dict[str, Any]:
        return await self._req_json("POST", "/api/v1/feed/refresh")

    async def get_document(self, doc_id: str) -> dict[str, Any]:
        return await self._req_json("GET", f"/api/v1/documents/{doc_id}")

    async def set_rating(self, doc_id: str, score: int) -> dict[str, Any]:
        return await self._req_json("PATCH", f"/api/v1/documents/{doc_id}/rating", json={"score": score})

    async def set_stance(self, doc_id: str, stance: str) -> dict[str, Any]:
        return await self._req_json("PATCH", f"/api/v1/documents/{doc_id}/stance", json={"stance": stance})

    # --- Search & Wiki ---
    async def search(self, query: str, *, scope: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"q": query, "limit": limit}
        if scope and scope != "all":
            params["scope"] = scope
        return await self._req_json("GET", "/api/v1/search", params=params)

    async def get_wiki_page(self, path: str) -> dict[str, Any]:
        return await self._req_json("GET", "/api/v1/wiki/page", params={"path": path})

    # --- Proposals & Predictions ---
    async def list_proposals(self, status: str | None = None) -> list[dict[str, Any]]:
        params = {"status": status} if status else None
        return await self._req_json("GET", "/api/v1/proposals", params=params)

    async def act_on_proposal(
        self,
        proposal_id: str,
        action: str,
        *,
        edited_statement: str = "",
        edited_conditions: str = "",
        revision_reason: str = "",
    ) -> dict[str, Any]:
        return await self._req_json(
            "POST",
            f"/api/v1/proposals/{proposal_id}/action",
            json={
                "action": action,
                "edited_statement": edited_statement,
                "edited_conditions": edited_conditions,
                "revision_reason": revision_reason,
            },
        )

    async def list_due_predictions(self) -> list[dict[str, Any]]:
        return await self._req_json("GET", "/api/v1/predictions/due")

    async def review_prediction(
        self,
        pred_id: str,
        outcome: str,
        actual_result: str,
        *,
        analysis: str = "",
        missing_data: str = "",
    ) -> dict[str, Any]:
        return await self._req_json(
            "POST",
            f"/api/v1/predictions/{pred_id}/review",
            json={
                "outcome": outcome,
                "actual_result": actual_result,
                "analysis": analysis or actual_result,
                "missing_data": missing_data,
            },
        )

    # --- Chat & Skills/Works ---
    async def list_chat_sessions(self) -> list[dict[str, Any]]:
        return await self._req_json("GET", "/api/v1/chat/sessions")

    async def create_chat_session(
        self,
        title: str,
        *,
        context_refs: list[dict[str, Any]] | None = None,
        model: str | None = None,
    ) -> dict[str, Any]:
        return await self._req_json(
            "POST",
            "/api/v1/chat/sessions",
            json={"title": title, "context_refs": context_refs or [], "model": model},
        )

    async def list_chat_messages(self, session_id: str) -> list[dict[str, Any]]:
        return await self._req_json("GET", f"/api/v1/chat/sessions/{session_id}/messages")

    async def stream_chat_message(
        self,
        session_id: str,
        text: str,
        *,
        model: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        async for ev in self._post_sse(
            f"/api/v1/chat/sessions/{session_id}/messages",
            {"text": text, "model": model},
        ):
            yield ev

    async def list_skills(self) -> list[dict[str, Any]]:
        return await self._req_json("GET", "/api/v1/skills")

    async def generate_work_stream(
        self,
        *,
        work_type: str,
        skill_name: str,
        topic: str,
        audience: str = "",
        instructions: str = "",
        session_id: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        async for ev in self._post_sse(
            "/api/v1/works/generate",
            {
                "work_type": work_type,
                "skill_name": skill_name,
                "topic": topic,
                "audience": audience,
                "instructions": instructions,
                "session_id": session_id,
            },
        ):
            yield ev

    # --- Jobs, Sources & Logs ---
    async def list_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        return await self._req_json("GET", "/api/v1/jobs", params={"limit": limit})

    async def sync_source(self, source_id: str) -> dict[str, Any]:
        return await self._req_json("POST", f"/api/v1/sources/{source_id}/sync")

    async def trigger_active_search(self, platforms: list[str] | None = None) -> dict[str, Any]:
        return await self._req_json("POST", "/api/v1/search/active", json={"platforms": platforms})

    async def query_logs(
        self,
        *,
        level: str | None = None,
        module: str | None = None,
        job_id: str | None = None,
        source: str | None = None,
        since: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if level:
            params["level"] = level
        if module:
            params["module"] = module
        if job_id:
            params["job_id"] = job_id
        if source:
            params["source"] = source
        if since:
            params["since"] = since
        return await self._req_json("GET", "/api/v1/logs", params=params)
