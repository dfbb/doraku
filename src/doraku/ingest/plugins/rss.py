from __future__ import annotations

import asyncio
import calendar
import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import feedparser
import httpx
import trafilatura
from bs4 import BeautifulSoup

from doraku.ingest.dedup import canonicalize_url
from doraku.ingest.plugins.base import (
    FetchedContent,
    HealthReport,
    ItemRef,
    ListResult,
    SyncOutcome,
)
from doraku.observability.logger import StructuredLogger
from doraku.storage.db import Database
from doraku.storage.markdown import new_id

_AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac")


@dataclass(slots=True)
class OpmlFeed:
    title: str
    xml_url: str
    html_url: str = ""
    group: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_opml(xml_text: str) -> list[OpmlFeed]:
    root = ET.fromstring(xml_text.strip())
    body = root.find("body")
    if body is None:
        return []

    feeds: list[OpmlFeed] = []

    def walk(node: ET.Element, group: str) -> None:
        for outline in node.findall("outline"):
            xml_url = (outline.attrib.get("xmlUrl") or outline.attrib.get("xmlurl") or "").strip()
            title = (outline.attrib.get("title") or outline.attrib.get("text") or "").strip()
            html_url = (outline.attrib.get("htmlUrl") or outline.attrib.get("htmlurl") or "").strip()
            if xml_url:
                feeds.append(OpmlFeed(title=title or xml_url, xml_url=xml_url, html_url=html_url, group=group))
            else:
                walk(outline, title or group)

    walk(body, "")
    return feeds


def import_opml(db: Database, xml_text: str) -> dict[str, int]:
    feeds = parse_opml(xml_text)
    now = _utc_now_iso()
    added = 0
    deduplicated = 0

    with db.connect() as conn:
        existing_urls = {
            canonicalize_url(str(row["url"]))
            for row in conn.execute("SELECT url FROM sources WHERE plugin_id = 'rss'").fetchall()
        }
        seen_in_batch: set[str] = set()
        for feed in feeds:
            norm = canonicalize_url(feed.xml_url)
            if not norm:
                continue
            if norm in existing_urls or norm in seen_in_batch:
                deduplicated += 1
                continue
            seen_in_batch.add(norm)
            src_id = new_id("src_")
            conn.execute(
                """
                INSERT INTO sources(
                    id, plugin_id, name, url, config_json, enabled,
                    health_status, last_error, created_at, updated_at
                ) VALUES (?, 'rss', ?, ?, ?, 1, 'unknown', '', ?, ?)
                """,
                (
                    src_id,
                    feed.title,
                    norm,
                    json.dumps({"group": feed.group, "html_url": feed.html_url}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            added += 1

    return {"added": added, "deduplicated": deduplicated, "total": len(feeds)}


def upsert_rss_entries(db: Database, items: list[ItemRef]) -> dict[str, int]:
    """Index RSS headlines and metadata into rss_entries ONLY (never ingesting full articles)."""
    if not items:
        return {"inserted": 0, "updated": 0, "total": 0}

    now = _utc_now_iso()
    inserted = 0
    updated = 0

    with db.connect() as conn:
        source_names = {
            str(r["id"]): str(r["name"] or "")
            for r in conn.execute("SELECT id, name FROM sources WHERE plugin_id = 'rss'").fetchall()
        }
        existing_canons = {
            str(r["canonical_url"])
            for r in conn.execute("SELECT canonical_url FROM rss_entries").fetchall()
        }

        for item in items:
            src_id = str(item.source_id or "").strip()
            src_name = str(item.metadata.get("feed_name") or source_names.get(src_id) or "").strip()
            raw_url = str(item.url or "").strip()
            title = str(item.title or raw_url or "Untitled").strip()
            ext_id = str(item.external_id or raw_url or title).strip()
            canon = canonicalize_url(raw_url) if raw_url else ""
            if not canon:
                canon = f"urn:doraku:rss:{src_id}:{ext_id}"

            if canon in existing_canons:
                updated += 1
            else:
                existing_canons.add(canon)
                inserted += 1

            conn.execute(
                """
                INSERT INTO rss_entries(
                    id, source_id, source_name, external_id, title, url, canonical_url,
                    author, published_at, summary, ingested_doc_id, status, discovered_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'listed', ?, ?)
                ON CONFLICT(canonical_url) DO UPDATE SET
                    source_id = CASE WHEN excluded.source_id != '' THEN excluded.source_id ELSE rss_entries.source_id END,
                    source_name = CASE WHEN excluded.source_name != '' THEN excluded.source_name ELSE rss_entries.source_name END,
                    external_id = excluded.external_id,
                    title = excluded.title,
                    url = excluded.url,
                    author = excluded.author,
                    published_at = COALESCE(excluded.published_at, rss_entries.published_at),
                    summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE rss_entries.summary END,
                    updated_at = excluded.updated_at
                """,
                (
                    new_id("rss_"),
                    src_id,
                    src_name,
                    ext_id,
                    title,
                    raw_url or canon,
                    canon,
                    str(item.author or ""),
                    item.published_at,
                    str(item.summary or ""),
                    now,
                    now,
                ),
            )

    return {"inserted": inserted, "updated": updated, "total": len(items)}


def _is_audio_url(url: str) -> bool:
    return url.lower().split("?", 1)[0].split("#", 1)[0].endswith(_AUDIO_EXTS)


def _extract_audio_url(entry: Any) -> str | None:
    for enc in entry.get("enclosures") or []:
        href = str(enc.get("href") or enc.get("url") or "")
        mime = str(enc.get("type") or "").lower()
        if mime.startswith("audio/") or _is_audio_url(href):
            return href
    for link in entry.get("links") or []:
        if link.get("rel") == "enclosure":
            href = str(link.get("href") or "")
            mime = str(link.get("type") or "").lower()
            if mime.startswith("audio/") or _is_audio_url(href):
                return href
    return None


def _entry_published_dt(entry: Any) -> datetime | None:
    parsed_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_struct:
        try:
            ts = calendar.timegm(parsed_struct)
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None
    return None


def _html_to_text(raw: str) -> str:
    if not raw:
        return ""
    if "<" in raw and ">" in raw:
        return BeautifulSoup(raw, "html.parser").get_text("\n\n", strip=True)
    return raw.strip()


class RssSourcePlugin:
    plugin_id = "rss"
    display_name = "OPML / RSS Subscriptions"
    stage = "M1"

    def __init__(
        self,
        db: Database,
        logger: StructuredLogger,
        *,
        max_per_host: int = 2,
        lookback_days: int = 7,
        max_per_feed: int = 10,
        retry_attempts: int = 3,
        retry_backoff_base: float = 0.5,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.db = db
        self.logger = logger
        self.max_per_host = max(1, max_per_host)
        self.lookback_days = lookback_days
        self.max_per_feed = max_per_feed
        self.retry_attempts = max(1, retry_attempts)
        self.retry_backoff_base = max(0.0, retry_backoff_base)
        self._client = client
        self._host_sems: dict[str, asyncio.Semaphore] = {}

    async def _get_with_backoff(self, client: httpx.AsyncClient, url: str) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self.retry_attempts):
            try:
                resp = await client.get(url, headers={"User-Agent": "Doraku-RSS/0.1"})
                if resp.status_code in {429, 503} and attempt + 1 < self.retry_attempts:
                    await asyncio.sleep(self.retry_backoff_base * (2**attempt))
                    continue
                if resp.status_code >= 400:
                    raise httpx.HTTPStatusError(
                        f"HTTP {resp.status_code}",
                        request=resp.request,
                        response=resp,
                    )
                return resp
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt + 1 < self.retry_attempts:
                    await asyncio.sleep(self.retry_backoff_base * (2**attempt))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    def commit_source_cursor(self, source_id: str, cursor_value: str) -> None:
        if not source_id or not cursor_value:
            return
        now = _utc_now_iso()
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO source_cursors(source_id, cursor_value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    cursor_value = excluded.cursor_value,
                    updated_at = excluded.updated_at
                """,
                (source_id, cursor_value, now),
            )

    def _semaphore_for(self, url: str) -> asyncio.Semaphore:
        host = (urlsplit(url).netloc or "default").lower()
        sem = self._host_sems.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.max_per_host)
            self._host_sems[host] = sem
        return sem

    async def check_health(self) -> HealthReport:
        with self.db.connect() as conn:
            total = conn.execute("SELECT COUNT(*) FROM sources WHERE plugin_id = 'rss' AND enabled = 1").fetchone()[0]
            degraded = conn.execute(
                "SELECT COUNT(*) FROM sources WHERE plugin_id = 'rss' AND enabled = 1 AND health_status = 'degraded'"
            ).fetchone()[0]
        status = "healthy" if total > 0 and degraded < total else ("empty" if total == 0 else "degraded")
        return HealthReport(
            plugin_id=self.plugin_id,
            status=status,
            message=f"{total} enabled RSS feeds ({degraded} degraded)",
            details={"enabled_feeds": total, "degraded_feeds": degraded},
        )

    async def _poll_single_feed(
        self,
        client: httpx.AsyncClient,
        source_row: dict[str, Any],
        cutoff: datetime,
        *,
        respect_cursor: bool = False,
        all_entries: bool = False,
    ) -> tuple[list[ItemRef], dict[str, Any] | None]:
        url = str(source_row["url"])
        source_id = str(source_row["id"])
        now = _utc_now_iso()

        saved_cursor = ""
        if respect_cursor and not all_entries:
            with self.db.connect() as conn:
                cur_row = conn.execute(
                    "SELECT cursor_value FROM source_cursors WHERE source_id = ?",
                    (source_id,),
                ).fetchone()
                if cur_row:
                    saved_cursor = str(cur_row["cursor_value"] or "")

        async with self._semaphore_for(url):
            try:
                resp = await self._get_with_backoff(client, url)
                xml_body = resp.text
            except Exception as exc:
                err_msg = str(exc)
                with self.db.connect() as conn:
                    conn.execute(
                        "UPDATE sources SET health_status = 'degraded', last_error = ?, updated_at = ? WHERE id = ?",
                        (err_msg[:300], now, source_id),
                    )
                self.logger.log(
                    "WARN",
                    "ingest.rss",
                    f"feed fetch failed: {source_row['name']}",
                    plugin_id="rss",
                    error_kind="feed_http_error",
                    detail={"source_id": source_id, "error": err_msg[:200]},
                )
                return [], {"source_id": source_id, "url": url, "error": err_msg}

        parsed = feedparser.parse(xml_body)
        entries = list(parsed.entries or [])
        if parsed.bozo and not entries:
            err_msg = f"malformed feed XML: {parsed.bozo_exception}"
            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE sources SET health_status = 'degraded', last_error = ?, updated_at = ? WHERE id = ?",
                    (err_msg[:300], now, source_id),
                )
            return [], {"source_id": source_id, "url": url, "error": err_msg}

        items: list[ItemRef] = []
        for entry in entries:
            if not all_entries and len(items) >= self.max_per_feed:
                break
            link = str(entry.get("link") or "").strip()
            title = str(entry.get("title") or link or "Untitled").strip()
            ext_id = str(entry.get("id") or entry.get("guid") or link or title)
            if not all_entries and saved_cursor and ext_id == saved_cursor:
                break
            pub_dt = _entry_published_dt(entry)
            if not all_entries and pub_dt is not None and pub_dt < cutoff:
                continue

            raw_summary = ""
            if entry.get("content"):
                raw_summary = str(entry["content"][0].get("value") or "")
            if not raw_summary:
                raw_summary = str(entry.get("summary") or entry.get("description") or "")
            clean_summary = _html_to_text(raw_summary)

            audio_url = _extract_audio_url(entry) or (link if _is_audio_url(link) else None)
            meta: dict[str, Any] = {"feed_name": str(source_row["name"])}
            if audio_url:
                meta["audio_url"] = audio_url
                meta["is_podcast"] = True

            items.append(
                ItemRef(
                    external_id=ext_id,
                    title=title,
                    url=link,
                    source_id=source_id,
                    published_at=pub_dt.isoformat() if pub_dt else None,
                    summary=clean_summary,
                    author=str(entry.get("author") or ""),
                    metadata=meta,
                )
            )

        with self.db.connect() as conn:
            conn.execute(
                "UPDATE sources SET health_status = 'healthy', last_error = '', last_synced_at = ?, updated_at = ? WHERE id = ?",
                (now, now, source_id),
            )
        return items, None

    async def list_new_items(
        self,
        cursor: str | None,
        *,
        source_ids: list[str] | None = None,
        all_entries: bool = False,
    ) -> ListResult:
        with self.db.connect() as conn:
            if source_ids:
                placeholders = ",".join("?" for _ in source_ids)
                sources = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT * FROM sources WHERE plugin_id = 'rss' AND enabled = 1 AND id IN ({placeholders}) ORDER BY id",
                        tuple(source_ids),
                    ).fetchall()
                ]
            else:
                sources = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM sources WHERE plugin_id = 'rss' AND enabled = 1 ORDER BY id"
                    ).fetchall()
                ]
        if not sources:
            return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=cursor, errors=[])

        cutoff = datetime.now(timezone.utc) - timedelta(days=self.lookback_days)
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(follow_redirects=True, timeout=15.0)
        try:
            tasks = [
                self._poll_single_feed(
                    client,
                    src,
                    cutoff,
                    respect_cursor=(cursor is not None) and not all_entries,
                    all_entries=all_entries,
                )
                for src in sources
            ]
            results = await asyncio.gather(*tasks)
        finally:
            if owns_client:
                await client.aclose()

        all_items: list[ItemRef] = []
        all_errors: list[dict[str, Any]] = []
        succeeded_feeds = 0
        for feed_items, err in results:
            if err is not None:
                all_errors.append(err)
            else:
                succeeded_feeds += 1
                all_items.extend(feed_items)

        if all_errors and succeeded_feeds == 0:
            outcome = SyncOutcome.UNAVAILABLE
        elif all_errors:
            outcome = SyncOutcome.PARTIAL_SUCCESS
        elif not all_items:
            outcome = SyncOutcome.ZERO_NEW
        else:
            outcome = SyncOutcome.SUCCESS

        return ListResult(
            outcome=outcome,
            items=all_items,
            next_cursor=_utc_now_iso() if succeeded_feeds > 0 else cursor,
            errors=all_errors,
        )

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        # Podcasts or direct audio links: keep show notes + audio URL metadata; NEVER download audio binary.
        if item.metadata.get("is_podcast") or _is_audio_url(item.url):
            audio_url = str(item.metadata.get("audio_url") or item.url)
            body_parts = [item.summary.strip()] if item.summary.strip() else []
            if audio_url:
                body_parts.append(f"Audio URL: {audio_url}")
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body="\n\n".join(body_parts) or item.title,
                canonical_url=canonicalize_url(item.url),
                author=item.author,
                published_at=item.published_at,
                metadata={**dict(item.metadata), "is_podcast": True, "audio_url": audio_url},
            )

        if len(item.summary.strip()) >= 500 or not item.url:
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=item.summary.strip() or item.title,
                canonical_url=canonicalize_url(item.url),
                author=item.author,
                published_at=item.published_at,
                metadata=dict(item.metadata),
            )

        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(follow_redirects=True, timeout=15.0)
        try:
            async with self._semaphore_for(item.url):
                resp = await self._get_with_backoff(client, item.url)
                html = resp.text
        except Exception as exc:
            if item.summary.strip():
                return FetchedContent(
                    outcome=SyncOutcome.PARTIAL_SUCCESS,
                    title=item.title,
                    body=item.summary.strip(),
                    canonical_url=canonicalize_url(item.url),
                    author=item.author,
                    published_at=item.published_at,
                    error=str(exc),
                    metadata=dict(item.metadata),
                )
            return FetchedContent(
                outcome=SyncOutcome.CONTENT_FETCH_FAILED,
                title=item.title,
                canonical_url=canonicalize_url(item.url),
                error=str(exc),
                metadata=dict(item.metadata),
            )
        finally:
            if owns_client:
                await client.aclose()

        extracted = trafilatura.extract(html, output_format="markdown", include_links=True) or ""
        body = extracted.strip() or _html_to_text(html) or item.summary.strip()
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=body,
            canonical_url=canonicalize_url(item.url),
            author=item.author,
            published_at=item.published_at,
            metadata=dict(item.metadata),
        )
