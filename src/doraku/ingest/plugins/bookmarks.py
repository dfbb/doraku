from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import trafilatura
from bs4 import BeautifulSoup
from markdownify import markdownify as html_to_md

from doraku.daemon.jobs import JobContext, JobPhase
from doraku.ingest.cookies import CookieStore
from doraku.ingest.dedup import ingest_document
from doraku.ingest.files import _parse_subtitles
from doraku.ingest.plugins.base import (
    AgentReachAdapter,
    FetchedContent,
    HealthReport,
    ItemRef,
    ListResult,
    SourcePlugin,
    SyncOutcome,
)
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_X_WEB_BEARER = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
    "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
_X_DEFAULT_BOOKMARKS_QUERY_ID = "tmd4ifV8HfekwPukPzw2qg"


def _decode_bucket_cursors(cursor: str | None) -> dict[str, str]:
    if not cursor or not cursor.strip():
        return {}
    raw = cursor.strip()
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items() if str(v).strip()}
        except json.JSONDecodeError:
            pass
    return {"__legacy__": raw}


def _encode_bucket_cursors(cursors: dict[str, str]) -> str:
    cleaned = {str(k): str(v) for k, v in cursors.items() if k != "__legacy__" and str(v).strip()}
    if not cleaned:
        return ""
    return json.dumps(cleaned, ensure_ascii=False, sort_keys=True)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _epoch_to_date(ts: Any) -> str | None:
    try:
        val = int(ts)
        if val <= 0:
            return None
        return datetime.fromtimestamp(val, tz=timezone.utc).date().isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _safe_json_dict(resp: httpx.Response) -> dict[str, Any] | None:
    try:
        parsed = resp.json()
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _clean_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    md = html_to_md(raw_html, heading_style="ATX").strip()
    if md:
        return md
    return BeautifulSoup(raw_html, "html.parser").get_text("\n", strip=True)


def _ensure_source_row(db: Database, source_id: str, plugin_id: str, display_name: str) -> None:
    now = _utc_now_iso()
    with db.connect() as conn:
        ps = conn.execute("SELECT enabled FROM plugins_state WHERE plugin_id = ?", (plugin_id,)).fetchone()
        enabled_val = int(ps["enabled"]) if ps is not None else 1
        conn.execute(
            """
            INSERT INTO sources(id, plugin_id, name, url, config_json, enabled, health_status, created_at, updated_at)
            VALUES (?, ?, ?, '', '{}', ?, 'unknown', ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (source_id, plugin_id, display_name, enabled_val, now, now),
        )


def read_source_cursor(db: Database, source_id: str) -> str | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT cursor_value FROM source_cursors WHERE source_id = ?",
            (source_id,),
        ).fetchone()
    if row and str(row["cursor_value"] or "").strip():
        return str(row["cursor_value"]).strip()
    return None


def commit_bookmark_cursor(
    db: Database,
    source_id: str,
    plugin_id: str,
    display_name: str,
    cursor_value: str,
    *,
    health_status: str = "healthy",
    last_error: str = "",
) -> None:
    now = _utc_now_iso()
    _ensure_source_row(db, source_id, plugin_id, display_name)
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO source_cursors(source_id, cursor_value, etag, last_modified, updated_at)
            VALUES (?, ?, '', '', ?)
            ON CONFLICT(source_id) DO UPDATE SET
                cursor_value = excluded.cursor_value,
                updated_at = excluded.updated_at
            """,
            (source_id, cursor_value, now),
        )
        conn.execute(
            """
            UPDATE sources
            SET health_status = ?, last_error = ?, last_synced_at = ?, updated_at = ?
            WHERE id = ?
            """,
            (health_status, last_error, now, now, source_id),
        )


def _mark_source_health(
    db: Database,
    source_id: str,
    plugin_id: str,
    display_name: str,
    health_status: str,
    last_error: str = "",
) -> None:
    now = _utc_now_iso()
    _ensure_source_row(db, source_id, plugin_id, display_name)
    with db.connect() as conn:
        conn.execute(
            "UPDATE sources SET health_status = ?, last_error = ?, updated_at = ? WHERE id = ?",
            (health_status, last_error, now, source_id),
        )


class BookmarkSourcePlugin:
    """Shared base for M2 private bookmark plugins (Zhihu/X/Weibo/YouTube/HN)."""

    plugin_id: str = ""
    display_name: str = ""
    stage: str = "M2"

    def __init__(
        self,
        db: Database,
        cookie_store: CookieStore,
        registry: PluginRegistry,
        logger: StructuredLogger,
        *,
        agent_reach: AgentReachAdapter | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.db = db
        self.cookie_store = cookie_store
        self.registry = registry
        self.logger = logger
        self.agent_reach = agent_reach
        self.http_transport = http_transport
        self.timeout = timeout

    def _client(self, headers: dict[str, str] | None = None) -> httpx.AsyncClient:
        base_headers = {"User-Agent": _USER_AGENT}
        if headers:
            base_headers.update(headers)
        kwargs: dict[str, Any] = {
            "headers": base_headers,
            "timeout": self.timeout,
            "follow_redirects": True,
        }
        if self.http_transport is not None:
            kwargs["transport"] = self.http_transport
        return httpx.AsyncClient(**kwargs)

    def _plugin_config(self) -> dict[str, Any]:
        return self.registry.get_config(self.plugin_id)

    def _resolve_cursor(self, cursor: str | None) -> str | None:
        if cursor == "existing":
            return read_source_cursor(self.db, self.plugin_id)
        return cursor

    def _auth_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        cookie_hdr = self.cookie_store.cookie_header_for(self.plugin_id)
        if cookie_hdr:
            headers["Cookie"] = cookie_hdr
        if extra:
            headers.update(extra)
        return headers

    async def check_health(self) -> HealthReport:
        st = self.cookie_store.platform_status(self.plugin_id)
        if st["has_auth"]:
            status = "ready"
            msg = f"{self.display_name} credentials ready ({st['valid_count']} valid cookies)."
        elif st["expired_count"] > 0 and st["valid_count"] == 0:
            status = "auth_expired"
            msg = f"{self.display_name} cookies expired; please re-import fresh cookies."
        else:
            status = "auth_required"
            msg = f"{self.display_name} requires cookie login import before syncing."
        return HealthReport(
            plugin_id=self.plugin_id,
            status=status,
            message=msg,
            details={"stage": self.stage, **st},
        )


class ZhihuBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "zhihu"
    display_name = "Zhihu Bookmarks & Likes"

    async def list_new_items(self, cursor: str | None) -> ListResult:
        st = self.cookie_store.platform_status("zhihu")
        if not st["has_auth"]:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=self._resolve_cursor(cursor),
                errors=[{"plugin_id": "zhihu", "error": "Missing or expired Zhihu z_c0 cookie"}],
            )
        prev_cursor = self._resolve_cursor(cursor)
        cfg = self._plugin_config()
        allowed_cids = {str(c) for c in (cfg.get("collection_ids") or []) if str(c).strip()}
        headers = self._auth_headers({"Accept": "application/json", "Referer": "https://www.zhihu.com/"})

        items: list[ItemRef] = []
        try:
            async with self._client(headers) as client:
                me_resp = await client.get("https://www.zhihu.com/api/v4/me")
                if me_resp.status_code in {401, 403}:
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"HTTP {me_resp.status_code}"}])
                if me_resp.status_code in {429, 503}:
                    return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"HTTP {me_resp.status_code}"}])
                if me_resp.status_code != 200:
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"Zhihu /me HTTP {me_resp.status_code}"}])
                me_data = _safe_json_dict(me_resp)
                if me_data is None:
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"Zhihu /me returned non-JSON (HTTP {me_resp.status_code})"}])
                url_token = str(me_data.get("url_token") or "").strip()
                if not url_token:
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": "Zhihu session missing url_token"}])

                # Real Zhihu serves /api/v4/people/{ut}/collections and /api/v4/members/{ut}/favlists
                # (while /members/{ut}/collections returns 404 HTML on current Zhihu).
                coll_candidates = (
                    f"https://www.zhihu.com/api/v4/people/{quote(url_token)}/collections",
                    f"https://www.zhihu.com/api/v4/members/{quote(url_token)}/favlists",
                    f"https://www.zhihu.com/api/v4/members/{quote(url_token)}/collections",
                )
                coll_payload: dict[str, Any] | None = None
                last_coll_status = 0
                for coll_url in coll_candidates:
                    coll_resp = await client.get(coll_url, params={"limit": 20, "offset": 0})
                    last_coll_status = coll_resp.status_code
                    if coll_resp.status_code in {401, 403}:
                        return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"HTTP {coll_resp.status_code}"}])
                    if coll_resp.status_code in {429, 503}:
                        return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"HTTP {coll_resp.status_code}"}])
                    if coll_resp.status_code == 200:
                        parsed_coll = _safe_json_dict(coll_resp)
                        if parsed_coll is not None and isinstance(parsed_coll.get("data"), list):
                            coll_payload = parsed_coll
                            break
                if coll_payload is None:
                    err_msg = f"Zhihu collections endpoint unavailable (HTTP {last_coll_status})"
                    self.logger.log("WARN", "ingest.bookmarks.zhihu", err_msg, plugin_id="zhihu", detail={"http_status": last_coll_status})
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": err_msg}])

                collections = coll_payload.get("data") or []
                bucket_cursors = _decode_bucket_cursors(prev_cursor)
                next_cursors = dict(bucket_cursors)
                legacy_cursor = bucket_cursors.get("__legacy__")
                coll_errors: list[dict[str, Any]] = []
                for coll in collections:
                    if not isinstance(coll, dict):
                        continue
                    cid = str(coll.get("id") or "")
                    ctitle = str(coll.get("title") or cid)
                    if allowed_cids and cid not in allowed_cids:
                        continue
                    items_resp = await client.get(
                        f"https://www.zhihu.com/api/v4/collections/{quote(cid)}/items",
                        params={"limit": 20, "offset": 0},
                    )
                    if items_resp.status_code in {401, 403}:
                        return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": f"HTTP {items_resp.status_code}"}])
                    if items_resp.status_code != 200:
                        coll_errors.append({"plugin_id": "zhihu", "collection_id": cid, "error": f"HTTP {items_resp.status_code}"})
                        continue
                    items_payload = _safe_json_dict(items_resp)
                    if items_payload is None:
                        coll_errors.append({"plugin_id": "zhihu", "collection_id": cid, "error": "Non-JSON response from collection items"})
                        continue
                    bucket_prev = bucket_cursors.get(cid) or legacy_cursor
                    bucket_first: str | None = None
                    for entry in items_payload.get("data") or []:
                        if not isinstance(entry, dict):
                            continue
                        content = entry.get("content") or {}
                        if not isinstance(content, dict):
                            continue
                        ctype = str(content.get("type") or "answer")
                        obj_id = str(content.get("id") or "")
                        if not obj_id:
                            continue
                        ext_id = f"zhihu:{ctype}:{obj_id}"
                        if bucket_prev and ext_id == bucket_prev:
                            break
                        if bucket_first is None:
                            bucket_first = ext_id
                        question = content.get("question") or {}
                        title = str(content.get("title") or question.get("title") or f"Zhihu {ctype} {obj_id}")
                        url = str(content.get("url") or "")
                        if url.startswith("https://api.zhihu.com/") or not url:
                            if ctype == "answer" and question.get("id"):
                                url = f"https://www.zhihu.com/question/{question['id']}/answer/{obj_id}"
                            elif ctype == "article":
                                url = f"https://zhuanlan.zhihu.com/p/{obj_id}"
                            else:
                                url = f"https://www.zhihu.com/answer/{obj_id}"
                        author = str((content.get("author") or {}).get("name") or "")
                        html_body = str(content.get("content") or content.get("excerpt") or "")
                        items.append(
                            ItemRef(
                                external_id=ext_id,
                                title=title,
                                url=url,
                                source_id="zhihu",
                                published_at=_epoch_to_date(
                                    content.get("updated_time")
                                    or content.get("updated")
                                    or content.get("created")
                                    or entry.get("created")
                                ),
                                summary=_clean_html(html_body)[:400],
                                author=author,
                                metadata={
                                    "content_type": ctype,
                                    "object_id": obj_id,
                                    "collection_id": cid,
                                    "collection_title": ctitle,
                                    "html_body": html_body,
                                    "collector_note": f"Zhihu collection: {ctitle}",
                                },
                            )
                        )
                    if bucket_first:
                        next_cursors[cid] = bucket_first
        except Exception as exc:
            self.logger.log(
                "WARN",
                "ingest.bookmarks.zhihu",
                f"list failed: {type(exc).__name__}",
                plugin_id="zhihu",
                detail={"error": str(exc)[:200]},
            )
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "zhihu", "error": str(exc)[:200]}])

        if coll_errors and not items:
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, items=[], next_cursor=prev_cursor, errors=coll_errors)
        if not items:
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        encoded_next = _encode_bucket_cursors(next_cursors) or items[0].external_id
        outcome = SyncOutcome.PARTIAL_SUCCESS if coll_errors else SyncOutcome.SUCCESS
        return ListResult(outcome=outcome, items=items, next_cursor=encoded_next, errors=coll_errors)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        body_md = _clean_html(str(item.metadata.get("html_body") or "")) or item.summary or item.title
        comments_md: list[str] = []
        ctype = str(item.metadata.get("content_type") or "answer")
        obj_id = str(item.metadata.get("object_id") or "")
        headers = self._auth_headers({"Accept": "application/json", "Referer": "https://www.zhihu.com/"})
        if obj_id and ctype in {"answer", "article"}:
            endpoint_kind = "answers" if ctype == "answer" else "articles"
            try:
                async with self._client(headers) as client:
                    resp = await client.get(
                        f"https://www.zhihu.com/api/v4/{endpoint_kind}/{quote(obj_id)}/root_comments",
                        params={"limit": 5, "offset": 0, "order": "normal"},
                    )
                    if resp.status_code == 200:
                        for c in (resp.json() or {}).get("data") or []:
                            who = str(((c.get("author") or {}).get("member") or {}).get("name") or "anonymous")
                            ctext = _clean_html(str(c.get("content") or ""))
                            if ctext:
                                comments_md.append(f"- **{who}**: {ctext}")
            except Exception:
                pass
        full_body = f"# {item.title}\n\n{body_md}\n"
        if comments_md:
            full_body += "\n## Top Comments\n\n" + "\n".join(comments_md) + "\n"
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=full_body,
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata={"collector_note": item.metadata.get("collector_note", "")},
        )


class XBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "x"
    display_name = "X (Twitter) Bookmarks & Likes"

    async def list_new_items(self, cursor: str | None) -> ListResult:
        st = self.cookie_store.platform_status("x")
        cmap = self.cookie_store.cookie_map_for("x")
        prev_cursor = self._resolve_cursor(cursor)
        if not st["has_auth"] or "auth_token" not in cmap:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=prev_cursor,
                errors=[{"plugin_id": "x", "error": "Missing or expired X auth_token/ct0 cookie"}],
            )
        ct0 = cmap.get("ct0", "")
        headers = self._auth_headers(
            {
                "Authorization": f"Bearer {_X_WEB_BEARER}",
                "x-csrf-token": ct0,
                "x-twitter-auth-type": "OAuth2Session",
                "x-twitter-active-user": "yes",
                "Accept": "application/json",
            }
        )
        params = {
            "variables": json.dumps({"count": 20, "includePromotedContent": False}),
            "features": json.dumps({"responsive_web_graphql_exclude_directive_enabled": True}),
        }
        query_id = str(self._plugin_config().get("graphql_bookmarks_query_id") or _X_DEFAULT_BOOKMARKS_QUERY_ID).strip()
        items: list[ItemRef] = []
        try:
            async with self._client(headers) as client:
                resp = await client.get(f"https://x.com/i/api/graphql/{quote(query_id)}/Bookmarks", params=params)
                if resp.status_code in {401, 403}:
                    self.logger.log("WARN", "ingest.bookmarks.x", "X auth expired during bookmark sync", plugin_id="x", error_kind="auth_expired", detail={"http_status": resp.status_code})
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": f"HTTP {resp.status_code}"}])
                if resp.status_code in {429, 503}:
                    return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": f"HTTP {resp.status_code}"}])
                if resp.status_code == 404:
                    err_msg = (
                        "HTTP 404: X GraphQL Bookmarks queryId expired; update "
                        "graphql_bookmarks_query_id in plugin config or run agent-reach login twitter"
                    )
                    self.logger.log("WARN", "ingest.bookmarks.x", err_msg, plugin_id="x", detail={"http_status": 404})
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": err_msg}])
                if resp.status_code >= 400:
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": f"HTTP {resp.status_code}"}])
                payload = _safe_json_dict(resp)
                if payload is None:
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": "X bookmarks endpoint returned non-JSON"}])
        except Exception as exc:
            self.logger.log("WARN", "ingest.bookmarks.x", f"X bookmark request error: {type(exc).__name__}", plugin_id="x")
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": str(exc)[:200]}])

        instructions = (
            ((payload.get("data") or {}).get("bookmark_timeline_v2") or {})
            .get("timeline", {})
            .get("instructions", [])
        )
        for instr in instructions:
            for entry in instr.get("entries") or []:
                result = (
                    ((entry.get("content") or {}).get("itemContent") or {})
                    .get("tweet_results", {})
                    .get("result", {})
                )
                if result.get("__typename") == "TweetWithVisibilityResults":
                    result = result.get("tweet") or {}
                rest_id = str(result.get("rest_id") or "")
                legacy = result.get("legacy") or {}
                full_text = str(legacy.get("full_text") or "").strip()
                if not rest_id or not full_text:
                    continue
                ext_id = f"x:tweet:{rest_id}"
                if prev_cursor and ext_id == prev_cursor:
                    break
                handle = str(
                    (((result.get("core") or {}).get("user_results") or {}).get("result") or {})
                    .get("legacy", {})
                    .get("screen_name")
                    or "i"
                )
                tweet_url = f"https://x.com/{handle}/status/{rest_id}"
                title = full_text.splitlines()[0][:80]
                items.append(
                    ItemRef(
                        external_id=ext_id,
                        title=title,
                        url=tweet_url,
                        source_id="x",
                        published_at=str(legacy.get("created_at") or "") or None,
                        summary=full_text[:300],
                        author=f"@{handle}",
                        metadata={
                            "full_text": full_text,
                            "tweet_id": rest_id,
                            "collector_note": f"X bookmark from @{handle}",
                        },
                    )
                )

        if not items:
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        return ListResult(outcome=SyncOutcome.SUCCESS, items=items, next_cursor=items[0].external_id)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        body = str(item.metadata.get("full_text") or item.summary or item.title)
        if self.agent_reach is not None and len(body) < 80:
            try:
                ar = await self.agent_reach.run("twitter", "thread", [item.url], timeout=30.0)
                if ar.get("ok") and ar.get("items"):
                    ar_text = "\n\n".join(str(x.get("text") or "") for x in ar["items"] if x.get("text")).strip()
                    if ar_text:
                        body = ar_text
            except Exception:
                pass
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=f"# {item.title}\n\n{body}\n",
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata={"collector_note": item.metadata.get("collector_note", "")},
        )


class WeiboBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "weibo"
    display_name = "Weibo Favorites & Likes"

    async def list_new_items(self, cursor: str | None) -> ListResult:
        st = self.cookie_store.platform_status("weibo")
        prev_cursor = self._resolve_cursor(cursor)
        if not st["has_auth"]:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=prev_cursor,
                errors=[{"plugin_id": "weibo", "error": "Missing or expired Weibo SUB cookie"}],
            )
        cmap = self.cookie_store.cookie_map_for("weibo")
        extra = {"Accept": "application/json", "Referer": "https://weibo.com/"}
        if "XSRF-TOKEN" in cmap:
            extra["X-XSRF-TOKEN"] = cmap["XSRF-TOKEN"]
        headers = self._auth_headers(extra)

        items: list[ItemRef] = []
        try:
            async with self._client(headers) as client:
                resp = await client.get("https://weibo.com/ajax/favorites/all_fav", params={"page": 1, "with_total": "true"})
                if resp.status_code in {401, 403}:
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"HTTP {resp.status_code}"}])
                if resp.status_code in {429, 503}:
                    return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"HTTP {resp.status_code}"}])
                if resp.status_code != 200:
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"Weibo favorites HTTP {resp.status_code}"}])
                data = _safe_json_dict(resp)
                if data is None:
                    return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": "Weibo favorites returned non-JSON"}])
                if data.get("ok") != 1:
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": "Weibo session expired or login redirect"}])
                raw_data = data.get("data")
                if isinstance(raw_data, dict):
                    entries = raw_data.get("status") or raw_data.get("list") or raw_data.get("statuses") or []
                elif isinstance(raw_data, list):
                    entries = raw_data
                else:
                    entries = []
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    idstr = str(entry.get("idstr") or entry.get("id") or "")
                    mblogid = str(entry.get("mblogid") or idstr)
                    if not idstr:
                        continue
                    ext_id = f"weibo:{idstr}"
                    if prev_cursor and ext_id == prev_cursor:
                        break
                    text_raw = str(entry.get("text_raw") or _clean_html(str(entry.get("text") or ""))).strip()
                    author = str((entry.get("user") or {}).get("screen_name") or "")
                    uid = str((entry.get("user") or {}).get("idstr") or (entry.get("user") or {}).get("id") or "u")
                    retweet = entry.get("retweeted_status") or {}
                    retweet_text = str(retweet.get("text_raw") or _clean_html(str(retweet.get("text") or ""))).strip()
                    title = text_raw.splitlines()[0][:70] if text_raw else f"Weibo {mblogid}"
                    items.append(
                        ItemRef(
                            external_id=ext_id,
                            title=title,
                            url=f"https://weibo.com/{uid}/{mblogid}",
                            source_id="weibo",
                            published_at=str(entry.get("created_at") or "") or None,
                            summary=text_raw[:300],
                            author=author,
                            metadata={
                                "mblogid": mblogid,
                                "is_long_text": bool(entry.get("isLongText")),
                                "text_raw": text_raw,
                                "retweet_text": retweet_text,
                                "collector_note": "Weibo favorite",
                            },
                        )
                    )
        except Exception as exc:
            self.logger.log(
                "WARN",
                "ingest.bookmarks.weibo",
                f"Weibo list failed: {type(exc).__name__}",
                plugin_id="weibo",
                detail={"error": str(exc)[:200]},
            )
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": str(exc)[:200]}])

        if not items:
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        return ListResult(outcome=SyncOutcome.SUCCESS, items=items, next_cursor=items[0].external_id)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        body = str(item.metadata.get("text_raw") or item.summary or item.title)
        mblogid = str(item.metadata.get("mblogid") or "")
        if item.metadata.get("is_long_text") and mblogid:
            headers = self._auth_headers({"Accept": "application/json", "Referer": "https://weibo.com/"})
            try:
                async with self._client(headers) as client:
                    resp = await client.get("https://weibo.com/ajax/statuses/longtext", params={"id": mblogid})
                    if resp.status_code in {401, 403}:
                        return FetchedContent(
                            outcome=SyncOutcome.AUTH_EXPIRED,
                            title=item.title,
                            canonical_url=item.url,
                            error=f"Weibo longtext HTTP {resp.status_code}",
                        )
                    if resp.status_code != 200:
                        return FetchedContent(
                            outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                            title=item.title,
                            canonical_url=item.url,
                            error=f"Weibo longtext HTTP {resp.status_code}",
                        )
                    payload = resp.json() or {}
                    if payload.get("ok") != 1:
                        return FetchedContent(
                            outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                            title=item.title,
                            canonical_url=item.url,
                            error="Weibo longtext payload ok != 1",
                        )
                    long_txt = str((payload.get("data") or {}).get("longTextContent") or "").strip()
                    if long_txt:
                        body = long_txt
            except Exception as exc:
                return FetchedContent(
                    outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                    title=item.title,
                    canonical_url=item.url,
                    error=f"Weibo longtext failed: {type(exc).__name__}",
                )
        retweet = str(item.metadata.get("retweet_text") or "").strip()
        md = f"# {item.title}\n\n{body}\n"
        if retweet:
            md += f"\n> **Reposted:**\n> {retweet}\n"
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=md,
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata={"collector_note": item.metadata.get("collector_note", "")},
        )


async def _default_ytdlp_runner(args: list[str]) -> tuple[int, str, str]:
    ytdlp_bin = shutil.which("yt-dlp") or str(Path(sys.executable).parent / "yt-dlp")
    if not Path(ytdlp_bin).exists() and shutil.which("yt-dlp") is None:
        return 127, "", "yt-dlp binary not found"
    proc = await asyncio.create_subprocess_exec(
        ytdlp_bin,
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=60.0)
    return int(proc.returncode or 0), stdout.decode("utf-8", errors="replace"), stderr.decode("utf-8", errors="replace")


class YouTubeBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "youtube"
    display_name = "YouTube Playlists & Likes"

    def __init__(
        self,
        db: Database,
        cookie_store: CookieStore,
        registry: PluginRegistry,
        logger: StructuredLogger,
        *,
        agent_reach: AgentReachAdapter | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        ytdlp_runner: Callable[[list[str]], Awaitable[tuple[int, str, str]]] | None = None,
    ) -> None:
        super().__init__(
            db,
            cookie_store,
            registry,
            logger,
            agent_reach=agent_reach,
            http_transport=http_transport,
        )
        self._ytdlp_runner = ytdlp_runner or _default_ytdlp_runner

    async def check_health(self) -> HealthReport:
        st = self.cookie_store.platform_status("youtube")
        cfg = self._plugin_config()
        playlists = [str(p).strip() for p in (cfg.get("playlist_ids") or []) if str(p).strip()]
        has_ytdlp = shutil.which("yt-dlp") is not None or (Path(sys.executable).parent / "yt-dlp").exists()
        if not has_ytdlp and self._ytdlp_runner is _default_ytdlp_runner:
            return HealthReport(
                plugin_id="youtube",
                status="dependency_missing",
                message="yt-dlp is not available in 3rd/runtime/venv.",
                details={"stage": self.stage, **st},
            )
        if st["has_auth"] or any(p not in {"LL", "WL"} for p in playlists):
            return HealthReport(
                plugin_id="youtube",
                status="ready",
                message=f"YouTube ready ({st['valid_count']} valid cookies, {len(playlists) or 1} playlist(s)).",
                details={"stage": self.stage, "playlist_ids": playlists or ["LL"], **st},
            )
        return await super().check_health()

    async def list_new_items(self, cursor: str | None) -> ListResult:
        prev_cursor = self._resolve_cursor(cursor)
        cfg = self._plugin_config()
        playlists = [str(p).strip() for p in (cfg.get("playlist_ids") or ["LL"]) if str(p).strip()]
        cookie_file = self.cookie_store.export_netscape_for_platform("youtube")
        st = self.cookie_store.platform_status("youtube")
        if any(p in {"LL", "WL"} for p in playlists) and not st["has_auth"]:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=prev_cursor,
                errors=[{"plugin_id": "youtube", "error": "YouTube private playlist (LL/WL) requires valid cookies"}],
            )

        items: list[ItemRef] = []
        bucket_cursors = _decode_bucket_cursors(prev_cursor)
        next_cursors = dict(bucket_cursors)
        legacy_cursor = bucket_cursors.get("__legacy__")
        for pid in playlists:
            playlist_url = pid if pid.startswith("http") else f"https://www.youtube.com/playlist?list={pid}"
            args = ["--flat-playlist", "--dump-json", "--playlist-end", "25"]
            if cookie_file is not None:
                args.extend(["--cookies", str(cookie_file)])
            args.append(playlist_url)
            rc, out, err = await self._ytdlp_runner(args)
            if rc == 127:
                return ListResult(outcome=SyncOutcome.DEPENDENCY_MISSING, next_cursor=prev_cursor, errors=[{"plugin_id": "youtube", "error": err}])
            if rc != 0:
                lower = err.lower()
                if "sign in" in lower or "login" in lower or "403" in lower or "401" in lower:
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "youtube", "error": err[:200]}])
                return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "youtube", "error": err[:200]}])
            bucket_prev = bucket_cursors.get(pid) or legacy_cursor
            bucket_first: str | None = None
            for line in out.splitlines():
                if not line.strip():
                    continue
                try:
                    info = json.loads(line)
                except json.JSONDecodeError:
                    continue
                vid = str(info.get("id") or "").strip()
                if not vid:
                    continue
                ext_id = f"youtube:{vid}"
                if bucket_prev and ext_id == bucket_prev:
                    break
                if bucket_first is None:
                    bucket_first = ext_id
                upload_date = str(info.get("upload_date") or "")
                pub = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:8]}" if len(upload_date) == 8 else None
                items.append(
                    ItemRef(
                        external_id=ext_id,
                        title=str(info.get("title") or vid),
                        url=f"https://www.youtube.com/watch?v={vid}",
                        source_id="youtube",
                        published_at=pub,
                        summary=str(info.get("description") or "")[:400],
                        author=str(info.get("channel") or info.get("uploader") or ""),
                        metadata={
                            "video_id": vid,
                            "playlist_id": pid,
                            "description": str(info.get("description") or ""),
                            "collector_note": f"YouTube playlist: {pid}",
                        },
                    )
                )
            if bucket_first:
                next_cursors[pid] = bucket_first

        if not items:
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        encoded_next = _encode_bucket_cursors(next_cursors) or items[0].external_id
        return ListResult(outcome=SyncOutcome.SUCCESS, items=items, next_cursor=encoded_next)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        transcript = ""
        cookie_file = self.cookie_store.export_netscape_for_platform("youtube")
        # 1. Prefer direct yt-dlp VTT extraction with 0600 cookie file so [HH:MM:SS] timestamps and private videos work.
        with tempfile.TemporaryDirectory(prefix="doraku-yt-subs-") as td:
            try:
                os.chmod(td, 0o700)
            except OSError:
                pass
            args = [
                "--skip-download",
                "--no-simulate",
                "--write-subs",
                "--write-auto-subs",
                "--sub-langs",
                "zh-Hans,zh,en,en-orig",
                "--sub-format",
                "vtt",
                "-o",
                str(Path(td) / "%(id)s.%(ext)s"),
            ]
            if cookie_file is not None:
                args.extend(["--cookies", str(cookie_file)])
            args.append(item.url)
            try:
                rc, _, _ = await self._ytdlp_runner(args)
                if rc == 0:
                    vtt_files = sorted(Path(td).glob("*.vtt"))
                    if vtt_files:
                        raw_vtt = vtt_files[0].read_text(encoding="utf-8", errors="replace")
                        parsed_body, _ = _parse_subtitles(raw_vtt)
                        transcript = parsed_body.strip()
            except Exception:
                transcript = ""

        # 2. Fallback to Agent-Reach subtitle channel when yt-dlp produced no VTT
        if not transcript and self.agent_reach is not None:
            try:
                res = await self.agent_reach.run("youtube", "subtitle", [item.url], timeout=45.0)
                if res.get("ok") and res.get("items"):
                    transcript = str(res["items"][0].get("text") or "").strip()
            except Exception:
                transcript = ""
        desc = str(item.metadata.get("description") or item.summary or "").strip()
        parts = [f"# {item.title}"]
        if transcript:
            parts.append("## Subtitles / Transcript\n\n" + transcript)
        elif desc:
            parts.append("## Description\n\n" + desc)
        else:
            parts.append("Video archived without available subtitles.")
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body="\n\n".join(parts).strip() + "\n",
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata={"collector_note": item.metadata.get("collector_note", "")},
        )


class HackerNewsBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "hackernews"
    display_name = "Hacker News Favorites & Upvotes"

    async def check_health(self) -> HealthReport:
        st = self.cookie_store.platform_status("hackernews")
        username = str(self._plugin_config().get("username") or "").strip()
        if username or st["has_auth"]:
            mode = f"username={username}" if username else "cookie"
            return HealthReport(
                plugin_id="hackernews",
                status="ready",
                message=f"Hacker News ready ({mode}).",
                details={"stage": self.stage, "username": username, **st},
            )
        return HealthReport(
            plugin_id="hackernews",
            status="auth_required",
            message="Configure a Hacker News username or import news.ycombinator.com cookies.",
            details={"stage": self.stage, "username": "", **st},
        )

    async def list_new_items(self, cursor: str | None) -> ListResult:
        prev_cursor = self._resolve_cursor(cursor)
        username = str(self._plugin_config().get("username") or "").strip()
        st = self.cookie_store.platform_status("hackernews")
        if not username and not st["has_auth"]:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=prev_cursor,
                errors=[{"plugin_id": "hackernews", "error": "HN username or login cookie required"}],
            )
        if not username:
            cmap = self.cookie_store.cookie_map_for("hackernews")
            raw_user = cmap.get("user", "")
            username = raw_user.split("&", 1)[0].strip()
        if not username:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=prev_cursor,
                errors=[{"plugin_id": "hackernews", "error": "Unable to determine HN username"}],
            )

        headers = self._auth_headers()
        items: list[ItemRef] = []
        try:
            async with self._client(headers) as client:
                fav_resp = await client.get(
                    "https://news.ycombinator.com/favorites",
                    params={"id": username},
                )
                if fav_resp.status_code in {401, 403}:
                    return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "hackernews", "error": f"HTTP {fav_resp.status_code}"}])
                if fav_resp.status_code in {429, 503}:
                    return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "hackernews", "error": f"HTTP {fav_resp.status_code}"}])
                soup = BeautifulSoup(fav_resp.text, "html.parser")
                item_ids = [
                    str(tr.get("id")).strip()
                    for tr in soup.select("tr.athing")
                    if tr.get("id") and str(tr.get("id")).strip().isdigit()
                ][:20]
                for hn_id in item_ids:
                    ext_id = f"hn:{hn_id}"
                    if prev_cursor and ext_id == prev_cursor:
                        break
                    api_resp = await client.get(f"https://hacker-news.firebaseio.com/v0/item/{hn_id}.json")
                    if api_resp.status_code != 200:
                        continue
                    data = api_resp.json() or {}
                    title = str(data.get("title") or f"HN Item {hn_id}")
                    story_url = str(data.get("url") or f"https://news.ycombinator.com/item?id={hn_id}")
                    items.append(
                        ItemRef(
                            external_id=ext_id,
                            title=title,
                            url=story_url,
                            source_id="hackernews",
                            published_at=_epoch_to_date(data.get("time")),
                            summary=_clean_html(str(data.get("text") or ""))[:400],
                            author=str(data.get("by") or ""),
                            metadata={
                                "hn_id": hn_id,
                                "hn_discussion_url": f"https://news.ycombinator.com/item?id={hn_id}",
                                "kids": list(data.get("kids") or [])[:5],
                                "self_text": str(data.get("text") or ""),
                                "collector_note": f"HN favorite by {username}",
                            },
                        )
                    )
        except Exception as exc:
            self.logger.log("WARN", "ingest.bookmarks.hn", f"HN list failed: {type(exc).__name__}", plugin_id="hackernews")
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "hackernews", "error": str(exc)[:200]}])

        if not items:
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        return ListResult(outcome=SyncOutcome.SUCCESS, items=items, next_cursor=items[0].external_id)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        article_md = _clean_html(str(item.metadata.get("self_text") or ""))
        comments_md: list[str] = []
        external_fetch_failed = False
        has_external_url = bool(item.url and "news.ycombinator.com/item" not in item.url)
        async with self._client() as client:
            if has_external_url:
                try:
                    resp = await client.get(item.url)
                    if resp.status_code == 200:
                        extracted = trafilatura.extract(resp.text, output_format="markdown") or ""
                        if len(extracted.strip()) >= 40:
                            article_md = extracted.strip()
                        else:
                            soup = BeautifulSoup(resp.text, "html.parser")
                            node = soup.find("article") or soup.find("main") or soup.body
                            if node:
                                article_md = node.get_text("\n\n", strip=True)
                    else:
                        external_fetch_failed = True
                except Exception:
                    external_fetch_failed = True
            for kid in (item.metadata.get("kids") or [])[:5]:
                try:
                    c_resp = await client.get(f"https://hacker-news.firebaseio.com/v0/item/{kid}.json")
                    if c_resp.status_code == 200:
                        cdata = c_resp.json() or {}
                        if cdata.get("deleted") or cdata.get("dead"):
                            continue
                        ctext = _clean_html(str(cdata.get("text") or ""))
                        if ctext:
                            comments_md.append(f"- **{cdata.get('by', 'anon')}**: {ctext}")
                except Exception:
                    continue

        if has_external_url and external_fetch_failed and not article_md:
            return FetchedContent(
                outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                title=item.title,
                canonical_url=item.url,
                error="Failed to fetch linked HN article body",
            )

        sections = [f"# {item.title}"]
        if article_md:
            sections.append(article_md)
        if comments_md:
            sections.append("## Selected HN Discussion\n\n" + "\n".join(comments_md))
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body="\n\n".join(sections).strip() + "\n",
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata={
                "collector_note": item.metadata.get("collector_note", ""),
                "hn_discussion_url": item.metadata.get("hn_discussion_url", ""),
            },
        )


def create_bookmark_plugins(
    db: Database,
    cookie_store: CookieStore,
    registry: PluginRegistry,
    logger: StructuredLogger,
    *,
    agent_reach: AgentReachAdapter | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
) -> list[SourcePlugin]:
    return [
        ZhihuBookmarkPlugin(db, cookie_store, registry, logger, agent_reach=agent_reach, http_transport=http_transport),
        XBookmarkPlugin(db, cookie_store, registry, logger, agent_reach=agent_reach, http_transport=http_transport),
        WeiboBookmarkPlugin(db, cookie_store, registry, logger, agent_reach=agent_reach, http_transport=http_transport),
        YouTubeBookmarkPlugin(db, cookie_store, registry, logger, agent_reach=agent_reach, http_transport=http_transport),
        HackerNewsBookmarkPlugin(db, cookie_store, registry, logger, agent_reach=agent_reach, http_transport=http_transport),
    ]


async def sync_bookmark_source(
    coord: StorageCoordinator,
    db: Database,
    plugin: SourcePlugin,
    *,
    ctx: JobContext | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    prev_cursor = read_source_cursor(db, plugin.plugin_id)
    list_res = await plugin.list_new_items(prev_cursor)
    if list_res.outcome in {SyncOutcome.AUTH_EXPIRED, SyncOutcome.RATE_LIMITED, SyncOutcome.DEPENDENCY_MISSING}:
        err_msg = list_res.errors[0].get("error", list_res.outcome.value) if list_res.errors else list_res.outcome.value
        _mark_source_health(db, plugin.plugin_id, plugin.plugin_id, plugin.display_name, "degraded", err_msg)
        return {
            "plugin_id": plugin.plugin_id,
            "outcome": list_res.outcome.value,
            "ingested": 0,
            "failed": 0,
            "errors": list_res.errors,
        }
    if list_res.outcome == SyncOutcome.ZERO_NEW or not list_res.items:
        _mark_source_health(db, plugin.plugin_id, plugin.plugin_id, plugin.display_name, "healthy", "")
        return {
            "plugin_id": plugin.plugin_id,
            "outcome": SyncOutcome.ZERO_NEW.value,
            "ingested": 0,
            "failed": 0,
            "errors": [],
        }

    truncated = len(list_res.items) > limit
    items = list_res.items[:limit]
    total = len(items)
    ingested_ids: list[str] = []
    failed_count = 0

    for idx, item in enumerate(items, start=1):
        item_key = item.external_id
        if ctx is not None and ctx.is_phase_done(item_key, JobPhase.CONVERTED):
            continue
        origin_ref = item.url or item.external_id
        # Skip duplicate upstream fetch/discovery append on retry if this exact (channel, origin_ref) is already archived.
        with db.connect() as conn:
            already = conn.execute(
                "SELECT doc_id FROM discoveries WHERE channel = ? AND origin_ref = ? LIMIT 1",
                (plugin.plugin_id, origin_ref),
            ).fetchone()
        if already is not None:
            if ctx is not None:
                ctx.mark_phase_done(item_key, JobPhase.CONVERTED, {"doc_id": str(already["doc_id"]), "skipped": True})
            continue

        fetched = await plugin.fetch_item_content(item)
        if fetched.outcome in {SyncOutcome.CONTENT_FETCH_FAILED, SyncOutcome.AUTH_EXPIRED, SyncOutcome.UNAVAILABLE}:
            failed_count += 1
            if ctx is not None:
                ctx.mark_item_retry_pending(item_key, JobPhase.FETCHED, fetched.error or fetched.outcome.value)
            continue
        if ctx is not None:
            ctx.mark_phase_done(item_key, JobPhase.FETCHED, {"url": fetched.canonical_url or item.url})
        note = str(fetched.metadata.get("collector_note") or item.metadata.get("collector_note") or "")
        res = ingest_document(
            coord,
            title=fetched.title or item.title,
            body=fetched.body or item.summary or item.title,
            source_type="bookmark",
            channel=plugin.plugin_id,
            origin_ref=origin_ref,
            author=fetched.author or item.author,
            published_at=fetched.published_at or item.published_at,
            canonical_url=fetched.canonical_url or item.url,
            collector_note=note,
        )
        ingested_ids.append(res.doc_id)
        if ctx is not None:
            ctx.mark_phase_done(item_key, JobPhase.CONVERTED, {"doc_id": res.doc_id})
            ctx.update_progress(idx, total, f"{plugin.plugin_id}: synced {idx}/{total}")

    can_commit_cursor = (
        failed_count == 0
        and not truncated
        and list_res.outcome != SyncOutcome.PARTIAL_SUCCESS
        and bool(list_res.next_cursor)
    )
    if can_commit_cursor and list_res.next_cursor:
        commit_bookmark_cursor(
            db,
            plugin.plugin_id,
            plugin.plugin_id,
            plugin.display_name,
            list_res.next_cursor,
            health_status="healthy",
        )
        outcome = SyncOutcome.SUCCESS
    else:
        reason = (
            f"{failed_count} items pending retry"
            if failed_count > 0
            else ("batch truncated at limit; cursor deferred" if truncated else "partial listing; cursor deferred")
        )
        _mark_source_health(
            db,
            plugin.plugin_id,
            plugin.plugin_id,
            plugin.display_name,
            "degraded" if failed_count > 0 else "healthy",
            reason,
        )
        outcome = SyncOutcome.PARTIAL_SUCCESS if ingested_ids else SyncOutcome.CONTENT_FETCH_FAILED

    return {
        "plugin_id": plugin.plugin_id,
        "outcome": outcome.value,
        "ingested": len(ingested_ids),
        "doc_ids": ingested_ids,
        "failed": failed_count,
        "errors": list_res.errors,
    }
