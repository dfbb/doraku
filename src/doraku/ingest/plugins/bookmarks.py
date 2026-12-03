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
from urllib.parse import quote, unquote

import httpx
import trafilatura
from bs4 import BeautifulSoup

from doraku.daemon.jobs import JobContext, JobPhase
from doraku.ingest.cookies import CookieStore
from doraku.ingest.dedup import canonicalize_url, ingest_document
from doraku.ingest.files import _parse_subtitles
from doraku.ingest.media import (
    clean_html_to_markdown,
    format_markdown,
    localize_markdown_images,
    render_zhihu_pin_content,
    unwrap_redirect_url,
)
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
from doraku.storage.markdown import new_id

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
    return clean_html_to_markdown(raw_html)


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
                        raw_content = content.get("content")
                        markdown_body = ""
                        html_body = ""
                        if ctype == "pin" or isinstance(raw_content, list):
                            pin_title, markdown_body = render_zhihu_pin_content(
                                raw_content,
                                content_html=str(content.get("content_html") or content.get("excerpt") or ""),
                            )
                            title = str(
                                content.get("title")
                                or question.get("title")
                                or pin_title
                                or content.get("excerpt_title")
                                or f"Zhihu {ctype} {obj_id}"
                            ).strip()
                            summary_text = markdown_body[:400]
                        else:
                            title = str(content.get("title") or question.get("title") or f"Zhihu {ctype} {obj_id}").strip()
                            html_body = str(raw_content or content.get("excerpt") or "")
                            summary_text = _clean_html(html_body)[:400]
                        url = str(content.get("url") or "")
                        if url.startswith("https://api.zhihu.com/") or not url:
                            if ctype == "answer" and question.get("id"):
                                url = f"https://www.zhihu.com/question/{question['id']}/answer/{obj_id}"
                            elif ctype == "article":
                                url = f"https://zhuanlan.zhihu.com/p/{obj_id}"
                            elif ctype == "pin":
                                url = f"https://www.zhihu.com/pin/{obj_id}"
                            else:
                                url = f"https://www.zhihu.com/answer/{obj_id}"
                        url = unwrap_redirect_url(url)
                        author = str((content.get("author") or {}).get("name") or "")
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
                                summary=summary_text,
                                author=author,
                                metadata={
                                    "content_type": ctype,
                                    "object_id": obj_id,
                                    "collection_id": cid,
                                    "collection_title": ctitle,
                                    "html_body": html_body,
                                    "markdown_body": markdown_body,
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
        pre_md = str(item.metadata.get("markdown_body") or "").strip()
        body_md = pre_md or _clean_html(str(item.metadata.get("html_body") or "")) or item.summary or item.title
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
                        comments_payload = _safe_json_dict(resp) or {}
                        for c in comments_payload.get("data") or []:
                            who = str(((c.get("author") or {}).get("member") or {}).get("name") or "anonymous")
                            ctext = _clean_html(str(c.get("content") or ""))
                            if ctext:
                                comments_md.append(f"- **{who}**: {ctext}")
            except Exception:
                pass
        full_body = f"# {item.title}\n\n{body_md}\n"
        if comments_md:
            full_body += "\n## 精选评论\n\n" + "\n".join(comments_md) + "\n"
        full_body = format_markdown(full_body) + "\n"
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=full_body,
            canonical_url=unwrap_redirect_url(item.url),
            author=item.author,
            published_at=item.published_at,
            metadata={"collector_note": item.metadata.get("collector_note", "")},
        )


def _expand_tco_urls(text: str, entities: dict[str, Any] | None) -> str:
    if not text or not isinstance(entities, dict):
        return text
    out = text
    for u in entities.get("urls") or []:
        if not isinstance(u, dict):
            continue
        short = str(u.get("url") or "")
        expanded = str(u.get("expanded_url") or "")
        if short and expanded:
            out = out.replace(short, expanded)
    return out


def _extract_x_user_handle(tweet_result: dict[str, Any]) -> str:
    ur = (((tweet_result.get("core") or {}).get("user_results") or {}).get("result") or {})
    if not isinstance(ur, dict):
        return "i"
    handle = str((ur.get("core") or {}).get("screen_name") or (ur.get("legacy") or {}).get("screen_name") or "").strip()
    return handle or "i"


def _extract_x_tweet_body(tweet_result: dict[str, Any]) -> tuple[str, str]:
    """Return (title, full_body) supporting X Articles, long note_tweets, and regular tweets."""
    legacy = tweet_result.get("legacy") or {}
    art = (((tweet_result.get("article") or {}).get("article_results") or {}).get("result") or {})
    if isinstance(art, dict) and (art.get("plain_text") or art.get("title")):
        art_title = str(art.get("title") or "").strip()
        art_body = str(art.get("plain_text") or art.get("preview_text") or "").strip()
        if art_body:
            return art_title or art_body.splitlines()[0][:80], art_body
    note_text = str(
        (((tweet_result.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {}).get("text") or ""
    ).strip()
    if note_text:
        return note_text.splitlines()[0][:80], note_text
    raw_text = str(legacy.get("full_text") or "").strip()
    expanded = _expand_tco_urls(raw_text, legacy.get("entities"))
    return (expanded.splitlines()[0][:80] if expanded else ""), expanded


def _extract_x_graphql_op_from_js(js_text: str, op_name: str) -> tuple[str, list[str]] | None:
    m = re.search(
        rf'queryId:"([A-Za-z0-9_-]+)",operationName:"{re.escape(op_name)}"'
        r'(?:,operationType:"query",metadata:\{featureSwitches:\[(.*?)\])?',
        js_text,
    )
    if not m:
        return None
    features = re.findall(r'"([^"]+)"', m.group(2) or "")
    return m.group(1), features


def _parse_x_timeline_entries(
    instructions: list[dict[str, Any]],
    *,
    prev_id: str | None,
    collector_note_prefix: str,
) -> tuple[list[ItemRef], str | None]:
    out: list[ItemRef] = []
    first_id: str | None = None
    for instr in instructions:
        if not isinstance(instr, dict):
            continue
        for entry in instr.get("entries") or []:
            if not isinstance(entry, dict):
                continue
            result = (
                (((entry.get("content") or {}).get("itemContent") or {}).get("tweet_results") or {}).get("result") or {}
            )
            if not isinstance(result, dict):
                continue
            if result.get("__typename") == "TweetWithVisibilityResults":
                result = result.get("tweet") or {}
            rest_id = str(result.get("rest_id") or "")
            if not rest_id:
                continue
            title, full_text = _extract_x_tweet_body(result)
            if not full_text:
                continue
            ext_id = f"x:tweet:{rest_id}"
            if prev_id and ext_id == prev_id:
                return out, first_id
            if first_id is None:
                first_id = ext_id
            handle = _extract_x_user_handle(result)
            legacy = result.get("legacy") or {}
            quoted_res = ((result.get("quoted_status_result") or {}).get("result") or {})
            if isinstance(quoted_res, dict) and quoted_res.get("__typename") == "TweetWithVisibilityResults":
                quoted_res = quoted_res.get("tweet") or {}
            quoted_text = ""
            if isinstance(quoted_res, dict) and quoted_res.get("rest_id"):
                q_handle = _extract_x_user_handle(quoted_res)
                _, q_body = _extract_x_tweet_body(quoted_res)
                if q_body:
                    quoted_text = f"@{q_handle}: {q_body}"
            out.append(
                ItemRef(
                    external_id=ext_id,
                    title=title or f"X post {rest_id}",
                    url=f"https://x.com/{handle}/status/{rest_id}",
                    source_id="x",
                    published_at=str(legacy.get("created_at") or "") or None,
                    summary=full_text[:300],
                    author=f"@{handle}",
                    metadata={
                        "full_text": full_text,
                        "quoted_text": quoted_text,
                        "tweet_id": rest_id,
                        "collector_note": f"{collector_note_prefix} from @{handle}",
                    },
                )
            )
    return out, first_id


class XBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "x"
    display_name = "X (Twitter) Bookmarks & Likes"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._discovered_ops: dict[str, tuple[str, list[str]]] = {}

    async def _discover_graphql_ops(self, cookie_hdr: str, *, need_bookmarks: bool, need_likes: bool) -> dict[str, tuple[str, list[str]]]:
        """Discover live X GraphQL queryIds and featureSwitches from X web client JS bundles."""
        found = dict(self._discovered_ops)
        if (not need_bookmarks or "Bookmarks" in found) and (not need_likes or "Likes" in found):
            return found
        # Note: X returns 401 on HTML pages when an Authorization Bearer header is attached.
        html_headers = {
            "Accept": "text/html,application/xhtml+xml",
            "Cookie": cookie_hdr,
        }
        try:
            async with self._client(html_headers) as html_client:
                home_resp = await html_client.get("https://x.com/home")
                if home_resp.status_code != 200 or not home_resp.text:
                    return found
                home_html = home_resp.text
            async with self._client({"Accept": "*/*"}) as js_client:
                main_match = re.search(
                    r"https://abs\.twimg\.com/responsive-web/client-web/main\.[A-Za-z0-9_-]+\.js",
                    home_html,
                )
                if main_match:
                    mj_resp = await js_client.get(main_match.group(0))
                    if mj_resp.status_code == 200:
                        for op in ("Likes", "Bookmarks"):
                            parsed = _extract_x_graphql_op_from_js(mj_resp.text, op)
                            if parsed:
                                found[op] = parsed
                if need_bookmarks and "Bookmarks" not in found:
                    chunk_defs = re.findall(
                        r'(\d+):"((?:shared~|bundle\.|api\.)[^"]*Bookmark[^"]*)"',
                        home_html,
                    )
                    for cid, cname in chunk_defs[:8]:
                        mh = re.search(rf'(?:^|[,{{]){cid}:"([a-f0-9]{{8,20}})"', home_html)
                        if not mh:
                            continue
                        chunk_url = f"https://abs.twimg.com/responsive-web/client-web/{cname}.{mh.group(1)}a.js"
                        cj_resp = await js_client.get(chunk_url)
                        if cj_resp.status_code != 200:
                            continue
                        parsed = _extract_x_graphql_op_from_js(cj_resp.text, "Bookmarks")
                        if parsed:
                            found["Bookmarks"] = parsed
                            break
        except Exception:
            pass
        self._discovered_ops.update(found)
        return found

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
        cfg = self._plugin_config()
        include_bookmarks = bool(cfg.get("include_bookmarks", True))
        include_likes = bool(cfg.get("include_likes", True))
        twid_raw = unquote(str(cmap.get("twid") or ""))
        m_uid = re.search(r"(\d+)", twid_raw)
        user_id = str(cfg.get("user_id") or (m_uid.group(1) if m_uid else "")).strip()

        cookie_hdr = self.cookie_store.cookie_header_for("x")
        ct0 = cmap.get("ct0", "")
        headers = self._auth_headers(
            {
                "Authorization": f"Bearer {_X_WEB_BEARER}",
                "x-csrf-token": ct0,
                "x-twitter-auth-type": "OAuth2Session",
                "x-twitter-active-user": "yes",
                "Accept": "application/json",
                "Referer": "https://x.com/",
            }
        )
        bucket_cursors = _decode_bucket_cursors(prev_cursor)
        next_cursors = dict(bucket_cursors)
        legacy_cursor = bucket_cursors.get("__legacy__")
        items: list[ItemRef] = []
        seen_ids: dict[str, ItemRef] = {}
        errors: list[dict[str, Any]] = []
        succeeded_buckets = 0
        did_discover = False

        def _build_features(fkeys: list[str] | None) -> dict[str, bool]:
            if fkeys:
                return {k: True for k in fkeys}
            return {"responsive_web_graphql_exclude_directive_enabled": True}

        async def _call_op(
            client: httpx.AsyncClient,
            op_name: str,
            qid: str,
            variables: dict[str, Any],
            fkeys: list[str] | None,
        ) -> httpx.Response:
            params = {
                "variables": json.dumps(variables),
                "features": json.dumps(_build_features(fkeys)),
                "fieldToggles": json.dumps({"withArticlePlainText": True}),
            }
            return await client.get(f"https://x.com/i/api/graphql/{quote(qid)}/{op_name}", params=params)

        def _merge_bucket(bucket_items: list[ItemRef]) -> None:
            for it in bucket_items:
                if it.external_id in seen_ids:
                    existing = seen_ids[it.external_id]
                    note = str(existing.metadata.get("collector_note") or "")
                    if "bookmark" in note.lower() and "like" in str(it.metadata.get("collector_note") or "").lower():
                        existing.metadata["collector_note"] = note.replace("X bookmark", "X bookmark & like")
                    continue
                seen_ids[it.external_id] = it
                items.append(it)

        try:
            async with self._client(headers) as client:
                if include_bookmarks:
                    cached_bm = self._discovered_ops.get("Bookmarks")
                    cfg_bm_qid = str(cfg.get("graphql_bookmarks_query_id") or "").strip()
                    bm_qid = cfg_bm_qid or (cached_bm[0] if cached_bm else _X_DEFAULT_BOOKMARKS_QUERY_ID)
                    bm_fkeys = cached_bm[1] if (cached_bm and not cfg_bm_qid) else None
                    bm_vars = {"count": 20, "includePromotedContent": False}
                    resp = await _call_op(client, "Bookmarks", bm_qid, bm_vars, bm_fkeys)
                    if resp.status_code == 404:
                        ops = await self._discover_graphql_ops(
                            cookie_hdr,
                            need_bookmarks=True,
                            need_likes=bool(include_likes and user_id),
                        )
                        did_discover = True
                        if "Bookmarks" in ops and ops["Bookmarks"][0] != bm_qid:
                            bm_qid, bm_fkeys = ops["Bookmarks"]
                            resp = await _call_op(client, "Bookmarks", bm_qid, bm_vars, bm_fkeys)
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
                        errors.append({"plugin_id": "x", "bucket": "bookmarks", "error": err_msg})
                    elif resp.status_code >= 400:
                        errors.append({"plugin_id": "x", "bucket": "bookmarks", "error": f"HTTP {resp.status_code}"})
                    else:
                        payload = _safe_json_dict(resp)
                        if payload is None:
                            errors.append({"plugin_id": "x", "bucket": "bookmarks", "error": "X bookmarks endpoint returned non-JSON"})
                        else:
                            succeeded_buckets += 1
                            instrs = (
                                ((payload.get("data") or {}).get("bookmark_timeline_v2") or {})
                                .get("timeline", {})
                                .get("instructions", [])
                            )
                            bm_items, bm_first = _parse_x_timeline_entries(
                                instrs,
                                prev_id=bucket_cursors.get("bookmarks") or legacy_cursor,
                                collector_note_prefix="X bookmark",
                            )
                            _merge_bucket(bm_items)
                            if bm_first:
                                next_cursors["bookmarks"] = bm_first

                if include_likes and user_id:
                    cfg_likes_qid = str(cfg.get("graphql_likes_query_id") or "").strip()
                    cached_likes = self._discovered_ops.get("Likes")
                    if not cfg_likes_qid and not cached_likes and not did_discover:
                        ops = await self._discover_graphql_ops(cookie_hdr, need_bookmarks=False, need_likes=True)
                        cached_likes = ops.get("Likes")
                    elif not cfg_likes_qid and not cached_likes:
                        cached_likes = self._discovered_ops.get("Likes")
                    likes_qid = cfg_likes_qid or (cached_likes[0] if cached_likes else "")
                    likes_fkeys = cached_likes[1] if (cached_likes and not cfg_likes_qid) else None
                    if not likes_qid:
                        err_msg = (
                            "Unable to discover X GraphQL Likes queryId; set "
                            "graphql_likes_query_id in plugin config"
                        )
                        self.logger.log("WARN", "ingest.bookmarks.x", err_msg, plugin_id="x")
                        errors.append({"plugin_id": "x", "bucket": "likes", "error": err_msg})
                    else:
                        likes_vars = {
                            "userId": user_id,
                            "count": 20,
                            "includePromotedContent": False,
                            "withClientEventToken": False,
                            "withBirdwatchNotes": False,
                            "withVoice": True,
                        }
                        l_resp = await _call_op(client, "Likes", likes_qid, likes_vars, likes_fkeys)
                        if l_resp.status_code == 404 and not did_discover:
                            self._discovered_ops.pop("Likes", None)
                            ops = await self._discover_graphql_ops(cookie_hdr, need_bookmarks=False, need_likes=True)
                            if "Likes" in ops and ops["Likes"][0] != likes_qid:
                                likes_qid, likes_fkeys = ops["Likes"]
                                l_resp = await _call_op(client, "Likes", likes_qid, likes_vars, likes_fkeys)
                        if l_resp.status_code in {401, 403}:
                            self.logger.log("WARN", "ingest.bookmarks.x", "X auth expired during likes sync", plugin_id="x", error_kind="auth_expired", detail={"http_status": l_resp.status_code})
                            return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": f"HTTP {l_resp.status_code}"}])
                        if l_resp.status_code in {429, 503}:
                            return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": f"HTTP {l_resp.status_code}"}])
                        if l_resp.status_code >= 400:
                            errors.append({"plugin_id": "x", "bucket": "likes", "error": f"X Likes HTTP {l_resp.status_code}"})
                        else:
                            l_payload = _safe_json_dict(l_resp)
                            if l_payload is None:
                                errors.append({"plugin_id": "x", "bucket": "likes", "error": "X likes endpoint returned non-JSON"})
                            else:
                                succeeded_buckets += 1
                                ures = ((l_payload.get("data") or {}).get("user") or {}).get("result") or {}
                                tl = (ures.get("timeline_v2") or ures.get("timeline") or {}).get("timeline") or {}
                                l_items, l_first = _parse_x_timeline_entries(
                                    tl.get("instructions") or [],
                                    prev_id=bucket_cursors.get("likes") or legacy_cursor,
                                    collector_note_prefix="X like",
                                )
                                _merge_bucket(l_items)
                                if l_first:
                                    next_cursors["likes"] = l_first
        except Exception as exc:
            self.logger.log("WARN", "ingest.bookmarks.x", f"X bookmark request error: {type(exc).__name__}", plugin_id="x")
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "x", "error": str(exc)[:200]}])

        if errors and succeeded_buckets == 0:
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, items=[], next_cursor=prev_cursor, errors=errors)
        if not items:
            if errors:
                return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, items=[], next_cursor=prev_cursor, errors=errors)
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        encoded_next = _encode_bucket_cursors(next_cursors) or items[0].external_id
        outcome = SyncOutcome.PARTIAL_SUCCESS if errors else SyncOutcome.SUCCESS
        return ListResult(outcome=outcome, items=items, next_cursor=encoded_next, errors=errors)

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
        md = f"# {item.title}\n\n{body}\n"
        quoted = str(item.metadata.get("quoted_text") or "").strip()
        if quoted:
            md += f"\n> **Quoted:**\n> {quoted}\n"
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=md,
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata={"collector_note": item.metadata.get("collector_note", "")},
        )


def _parse_weibo_entries(
    raw_entries: Any,
    *,
    prev_id: str | None,
    collector_note: str,
) -> tuple[list[ItemRef], str | None]:
    out: list[ItemRef] = []
    first_id: str | None = None
    if not isinstance(raw_entries, list):
        return out, first_id
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        idstr = str(entry.get("idstr") or entry.get("id") or "")
        mblogid = str(entry.get("mblogid") or idstr)
        if not idstr:
            continue
        ext_id = f"weibo:{idstr}"
        if prev_id and ext_id == prev_id:
            break
        if first_id is None:
            first_id = ext_id
        text_raw = str(entry.get("text_raw") or _clean_html(str(entry.get("text") or ""))).strip()
        user = entry.get("user") or {}
        if not isinstance(user, dict):
            user = {}
        author = str(user.get("screen_name") or "")
        uid = str(user.get("idstr") or user.get("id") or "u")
        retweet = entry.get("retweeted_status") or {}
        if not isinstance(retweet, dict):
            retweet = {}
        retweet_text = str(retweet.get("text_raw") or _clean_html(str(retweet.get("text") or ""))).strip()
        title = text_raw.splitlines()[0][:70] if text_raw else f"Weibo {mblogid}"
        out.append(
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
                    "collector_note": collector_note,
                },
            )
        )
    return out, first_id


class WeiboBookmarkPlugin(BookmarkSourcePlugin):
    plugin_id = "weibo"
    display_name = "Weibo Favorites & Likes"

    async def _resolve_uid(self, client: httpx.AsyncClient, cfg: dict[str, Any]) -> str:
        configured = str(cfg.get("uid") or "").strip()
        if configured:
            return configured
        try:
            r_cfg = await client.get("https://m.weibo.cn/api/config")
            if r_cfg.status_code == 200:
                payload = _safe_json_dict(r_cfg) or {}
                data = payload.get("data")
                if isinstance(data, dict):
                    uid = str(data.get("uid") or "").strip()
                    if uid.isdigit():
                        return uid
        except Exception:
            pass
        return ""

    async def list_new_items(self, cursor: str | None) -> ListResult:
        st = self.cookie_store.platform_status("weibo")
        prev_cursor = self._resolve_cursor(cursor)
        if not st["has_auth"]:
            return ListResult(
                outcome=SyncOutcome.AUTH_EXPIRED,
                next_cursor=prev_cursor,
                errors=[{"plugin_id": "weibo", "error": "Missing or expired Weibo SUB cookie"}],
            )
        cfg = self._plugin_config()
        include_favorites = bool(cfg.get("include_favorites", True))
        include_likes = bool(cfg.get("include_likes", True))
        cmap = self.cookie_store.cookie_map_for("weibo")
        extra = {"Accept": "application/json", "Referer": "https://weibo.com/"}
        if "XSRF-TOKEN" in cmap:
            extra["X-XSRF-TOKEN"] = cmap["XSRF-TOKEN"]
        headers = self._auth_headers(extra)

        bucket_cursors = _decode_bucket_cursors(prev_cursor)
        next_cursors = dict(bucket_cursors)
        legacy_cursor = bucket_cursors.get("__legacy__")
        items: list[ItemRef] = []
        seen_ids: dict[str, ItemRef] = {}
        errors: list[dict[str, Any]] = []
        succeeded_buckets = 0

        def _merge(bucket_items: list[ItemRef]) -> None:
            for it in bucket_items:
                if it.external_id in seen_ids:
                    existing = seen_ids[it.external_id]
                    if existing.metadata.get("collector_note") == "Weibo favorite" and it.metadata.get("collector_note") == "Weibo like":
                        existing.metadata["collector_note"] = "Weibo favorite & like"
                    continue
                seen_ids[it.external_id] = it
                items.append(it)

        try:
            async with self._client(headers) as client:
                if include_favorites:
                    resp = await client.get("https://weibo.com/ajax/favorites/all_fav", params={"page": 1, "with_total": "true"})
                    if resp.status_code in {401, 403}:
                        return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"HTTP {resp.status_code}"}])
                    if resp.status_code in {429, 503}:
                        return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"HTTP {resp.status_code}"}])
                    if resp.status_code != 200:
                        errors.append({"plugin_id": "weibo", "bucket": "favorites", "error": f"Weibo favorites HTTP {resp.status_code}"})
                    else:
                        data = _safe_json_dict(resp)
                        if data is None:
                            errors.append({"plugin_id": "weibo", "bucket": "favorites", "error": "Weibo favorites returned non-JSON"})
                        elif data.get("ok") != 1:
                            return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": "Weibo session expired or login redirect"}])
                        else:
                            succeeded_buckets += 1
                            raw_data = data.get("data")
                            if isinstance(raw_data, dict):
                                entries = raw_data.get("status") or raw_data.get("list") or raw_data.get("statuses") or []
                            elif isinstance(raw_data, list):
                                entries = raw_data
                            else:
                                entries = []
                            fav_items, fav_first = _parse_weibo_entries(
                                entries,
                                prev_id=bucket_cursors.get("favorites") or legacy_cursor,
                                collector_note="Weibo favorite",
                            )
                            _merge(fav_items)
                            if fav_first:
                                next_cursors["favorites"] = fav_first

                if include_likes:
                    uid = await self._resolve_uid(client, cfg)
                    if uid:
                        l_resp = await client.get("https://weibo.com/ajax/statuses/likelist", params={"uid": uid, "page": 1})
                        if l_resp.status_code in {401, 403}:
                            return ListResult(outcome=SyncOutcome.AUTH_EXPIRED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"HTTP {l_resp.status_code}"}])
                        if l_resp.status_code in {429, 503}:
                            return ListResult(outcome=SyncOutcome.RATE_LIMITED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": f"HTTP {l_resp.status_code}"}])
                        if l_resp.status_code != 200:
                            errors.append({"plugin_id": "weibo", "bucket": "likes", "error": f"Weibo likelist HTTP {l_resp.status_code}"})
                        else:
                            l_data = _safe_json_dict(l_resp)
                            if l_data is None:
                                errors.append({"plugin_id": "weibo", "bucket": "likes", "error": "Weibo likelist returned non-JSON"})
                            elif l_data.get("ok") != 1:
                                errors.append({"plugin_id": "weibo", "bucket": "likes", "error": "Weibo likelist ok != 1"})
                            else:
                                succeeded_buckets += 1
                                raw_likes = l_data.get("data")
                                if isinstance(raw_likes, dict):
                                    like_entries = raw_likes.get("list") or raw_likes.get("status") or raw_likes.get("statuses") or []
                                elif isinstance(raw_likes, list):
                                    like_entries = raw_likes
                                else:
                                    like_entries = []
                                like_items, like_first = _parse_weibo_entries(
                                    like_entries,
                                    prev_id=bucket_cursors.get("likes") or legacy_cursor,
                                    collector_note="Weibo like",
                                )
                                _merge(like_items)
                                if like_first:
                                    next_cursors["likes"] = like_first
        except Exception as exc:
            self.logger.log(
                "WARN",
                "ingest.bookmarks.weibo",
                f"Weibo list failed: {type(exc).__name__}",
                plugin_id="weibo",
                detail={"error": str(exc)[:200]},
            )
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, next_cursor=prev_cursor, errors=[{"plugin_id": "weibo", "error": str(exc)[:200]}])

        if errors and succeeded_buckets == 0:
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, items=[], next_cursor=prev_cursor, errors=errors)
        if not items:
            if errors:
                return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, items=[], next_cursor=prev_cursor, errors=errors)
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=prev_cursor)
        encoded_next = _encode_bucket_cursors(next_cursors) or items[0].external_id
        outcome = SyncOutcome.PARTIAL_SUCCESS if errors else SyncOutcome.SUCCESS
        return ListResult(outcome=outcome, items=items, next_cursor=encoded_next, errors=errors)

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
                    payload = _safe_json_dict(resp) or {}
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


async def localize_and_ingest_bookmark_item(
    coord: StorageCoordinator,
    db: Database,
    plugin: SourcePlugin,
    item: ItemRef,
    fetched: FetchedContent,
) -> IngestResult:
    """Normalize Markdown, localize remote images, and ingest one fetched bookmark item."""
    origin_ref = item.url or item.external_id
    note = str(fetched.metadata.get("collector_note") or item.metadata.get("collector_note") or "")
    canonical = unwrap_redirect_url(fetched.canonical_url or item.url)
    raw_body = format_markdown(fetched.body or item.summary or item.title) + "\n"
    norm_url = canonicalize_url(canonical)
    target_doc_id = new_id("doc_")
    if norm_url:
        with db.connect() as conn:
            existing_row = conn.execute(
                "SELECT id FROM documents WHERE canonical_url = ? LIMIT 1",
                (norm_url,),
            ).fetchone()
            if existing_row is not None:
                target_doc_id = str(existing_row["id"])
    attachments: list[str] = []
    if "![" in raw_body:
        default_referer = {
            "zhihu": "https://www.zhihu.com/",
            "weibo": "https://weibo.com/",
            "x": "https://x.com/",
        }.get(plugin.plugin_id, "")
        if isinstance(plugin, BookmarkSourcePlugin):
            async with plugin._client() as img_client:
                raw_body, attachments = await localize_markdown_images(
                    raw_body,
                    vault_dir=coord.vault_dir,
                    doc_id=target_doc_id,
                    client=img_client,
                    referer=default_referer,
                )
        else:
            async with httpx.AsyncClient(headers={"User-Agent": _USER_AGENT}, timeout=15.0, follow_redirects=True) as img_client:
                raw_body, attachments = await localize_markdown_images(
                    raw_body,
                    vault_dir=coord.vault_dir,
                    doc_id=target_doc_id,
                    client=img_client,
                    referer=default_referer,
                )
        raw_body = raw_body.rstrip("\n") + "\n"
    return ingest_document(
        coord,
        title=fetched.title or item.title,
        body=raw_body,
        source_type=plugin.plugin_id,
        channel=plugin.plugin_id,
        origin_ref=origin_ref,
        author=fetched.author or item.author,
        published_at=fetched.published_at or item.published_at,
        canonical_url=canonical,
        attachments=attachments,
        collector_note=note,
        doc_id_override=target_doc_id,
    )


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
    if list_res.outcome in {
        SyncOutcome.AUTH_EXPIRED,
        SyncOutcome.RATE_LIMITED,
        SyncOutcome.DEPENDENCY_MISSING,
        SyncOutcome.CONTENT_FETCH_FAILED,
        SyncOutcome.UNAVAILABLE,
    }:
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
        res = await localize_and_ingest_bookmark_item(coord, db, plugin, item, fetched)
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
