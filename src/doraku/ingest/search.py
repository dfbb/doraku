from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import httpx

from doraku.ingest.dedup import ingest_document
from doraku.ingest.plugins.base import (
    AgentReachAdapter,
    FetchedContent,
    HealthReport,
    ItemRef,
    ListResult,
    SyncOutcome,
)
from doraku.llm.rating import rate_document
from doraku.llm.search_queries import SearchQueryPlan, generate_active_search_queries
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator

_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


def _parse_arxiv_atom(xml_text: str, query: str) -> list[ItemRef]:
    root = ET.fromstring(xml_text)
    items: list[ItemRef] = []
    for entry in root.findall("atom:entry", _ATOM_NS):
        raw_id = (entry.findtext("atom:id", default="", namespaces=_ATOM_NS) or "").strip()
        title = " ".join((entry.findtext("atom:title", default="", namespaces=_ATOM_NS) or "").split())
        summary = " ".join((entry.findtext("atom:summary", default="", namespaces=_ATOM_NS) or "").split())
        published = (entry.findtext("atom:published", default="", namespaces=_ATOM_NS) or "").strip()
        pub_date = published[:10] if len(published) >= 10 else None
        authors = [
            " ".join((a.findtext("atom:name", default="", namespaces=_ATOM_NS) or "").split())
            for a in entry.findall("atom:author", _ATOM_NS)
        ]
        authors = [a for a in authors if a]
        pdf_url = ""
        for link in entry.findall("atom:link", _ATOM_NS):
            if link.attrib.get("title") == "pdf" or link.attrib.get("type") == "application/pdf":
                pdf_url = link.attrib.get("href", "")
                break
        if not raw_id and not title:
            continue
        items.append(
            ItemRef(
                external_id=f"arxiv:{raw_id.rsplit('/', 1)[-1] or title[:40]}",
                title=title or raw_id,
                url=raw_id,
                source_id="search_arxiv",
                published_at=pub_date,
                summary=summary[:500],
                author=", ".join(authors),
                metadata={
                    "platform": "arxiv",
                    "abstract": summary,
                    "pdf_url": pdf_url,
                    "query": query,
                },
            )
        )
    return items


class ActiveSearchPlugin:
    plugin_id = "active_search"
    display_name = "Active Search (GitHub / arXiv / X)"
    stage = "M2"

    def __init__(
        self,
        agent_reach: AgentReachAdapter,
        logger: StructuredLogger,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.agent_reach = agent_reach
        self.logger = logger
        self.http_transport = http_transport
        self.timeout = timeout

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self.timeout,
            "follow_redirects": True,
            "headers": {"User-Agent": "Doraku/0.2 (+https://local)"},
        }
        if self.http_transport is not None:
            kwargs["transport"] = self.http_transport
        return httpx.AsyncClient(**kwargs)

    async def check_health(self) -> HealthReport:
        ar_ok = self.agent_reach.binary_path.exists()
        return HealthReport(
            plugin_id=self.plugin_id,
            status="ready" if ar_ok else "degraded",
            message=(
                "Active search ready (GitHub via Agent-Reach, arXiv Atom API, X via Agent-Reach when logged in)."
                if ar_ok
                else "Agent-Reach binary missing; arXiv Atom API still available."
            ),
            details={"stage": self.stage, "agent_reach_available": ar_ok},
        )

    async def search_github(self, query: str, *, limit: int = 5) -> ListResult:
        try:
            res = await self.agent_reach.run("github", "search", [query, "--limit", str(limit)], timeout=45.0)
            if res.get("ok") is False:
                err_msg = str((res.get("error") or {}).get("message") or "github search failed")
                return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, errors=[{"platform": "github", "error": err_msg}])
            raw_items = res.get("items") or []
            items: list[ItemRef] = []
            for entry in raw_items[:limit]:
                url = str(entry.get("url") or "").strip()
                title = str(entry.get("title") or url).strip()
                if not url:
                    continue
                items.append(
                    ItemRef(
                        external_id=f"github:{title}",
                        title=title,
                        url=url,
                        source_id="search_github",
                        published_at=str(entry.get("published_at") or "")[:10] or None,
                        summary=str(entry.get("text") or "")[:400],
                        author=str(entry.get("author") or ""),
                        metadata={
                            "platform": "github",
                            "description": str(entry.get("text") or ""),
                            "raw": entry.get("raw") or {},
                            "query": query,
                        },
                    )
                )
            return ListResult(outcome=SyncOutcome.SUCCESS if items else SyncOutcome.ZERO_NEW, items=items)
        except Exception as exc:
            self.logger.log("WARN", "ingest.search.github", f"github search failed: {exc}", plugin_id="active_search")
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, errors=[{"platform": "github", "error": str(exc)[:200]}])

    async def search_arxiv(self, query: str, *, limit: int = 5) -> ListResult:
        try:
            async with self._client() as client:
                resp = await client.get(
                    "https://export.arxiv.org/api/query",
                    params={
                        "search_query": f"all:{query}",
                        "start": 0,
                        "max_results": limit,
                        "sortBy": "submittedDate",
                        "sortOrder": "descending",
                    },
                )
                if resp.status_code in {429, 503}:
                    return ListResult(outcome=SyncOutcome.RATE_LIMITED, errors=[{"platform": "arxiv", "error": f"HTTP {resp.status_code}"}])
                resp.raise_for_status()
                items = _parse_arxiv_atom(resp.text, query)
            return ListResult(outcome=SyncOutcome.SUCCESS if items else SyncOutcome.ZERO_NEW, items=items)
        except Exception as exc:
            self.logger.log("WARN", "ingest.search.arxiv", f"arxiv search failed: {exc}", plugin_id="active_search")
            return ListResult(outcome=SyncOutcome.CONTENT_FETCH_FAILED, errors=[{"platform": "arxiv", "error": str(exc)[:200]}])

    async def search_x(self, query: str, *, limit: int = 5) -> ListResult:
        try:
            res = await self.agent_reach.run("twitter", "search", [query, "--limit", str(limit)], timeout=45.0)
            if res.get("ok") is False:
                err_obj = res.get("error") or {}
                code = str(err_obj.get("code") or "").lower()
                msg = str(err_obj.get("message") or "twitter search failed")
                outcome = (
                    SyncOutcome.AUTH_EXPIRED
                    if any(k in (code + " " + msg.lower()) for k in ("auth", "login", "cookie", "session"))
                    else SyncOutcome.DEPENDENCY_MISSING
                    if "install" in msg.lower() or "missing" in msg.lower()
                    else SyncOutcome.CONTENT_FETCH_FAILED
                )
                return ListResult(outcome=outcome, errors=[{"platform": "x", "error": msg[:200]}])
            raw_items = res.get("items") or []
            items: list[ItemRef] = []
            for entry in raw_items[:limit]:
                url = str(entry.get("url") or "").strip()
                text = str(entry.get("text") or "").strip()
                title = str(entry.get("title") or (text.splitlines()[0][:80] if text else url)).strip()
                if not url and not text:
                    continue
                items.append(
                    ItemRef(
                        external_id=f"search_x:{url or title[:40]}",
                        title=title,
                        url=url,
                        source_id="search_x",
                        published_at=str(entry.get("published_at") or "")[:10] or None,
                        summary=text[:400],
                        author=str(entry.get("author") or ""),
                        metadata={"platform": "x", "text": text, "query": query},
                    )
                )
            return ListResult(outcome=SyncOutcome.SUCCESS if items else SyncOutcome.ZERO_NEW, items=items)
        except Exception as exc:
            low = str(exc).lower()
            outcome = (
                SyncOutcome.AUTH_EXPIRED
                if any(k in low for k in ("login", "auth", "cookie", "not logged in"))
                else SyncOutcome.DEPENDENCY_MISSING
                if "not found" in low or "missing" in low
                else SyncOutcome.CONTENT_FETCH_FAILED
            )
            self.logger.log("WARN", "ingest.search.x", f"x search degraded ({outcome.value})", plugin_id="active_search")
            return ListResult(outcome=outcome, errors=[{"platform": "x", "error": str(exc)[:200]}])

    async def execute_plan(self, plan: SearchQueryPlan, *, limit: int = 5) -> ListResult:
        if plan.platform == "github":
            return await self.search_github(plan.query, limit=limit)
        if plan.platform == "arxiv":
            return await self.search_arxiv(plan.query, limit=limit)
        return await self.search_x(plan.query, limit=limit)

    async def list_new_items(self, cursor: str | None) -> ListResult:
        return ListResult(outcome=SyncOutcome.ZERO_NEW, items=[], next_cursor=cursor)

    async def fetch_item_content(self, item: ItemRef) -> FetchedContent:
        platform = str(item.metadata.get("platform") or "")
        if platform == "arxiv":
            abstract = str(item.metadata.get("abstract") or item.summary or "").strip()
            pdf_url = str(item.metadata.get("pdf_url") or "").strip()
            lines = [f"# {item.title}"]
            if item.author:
                lines.append(f"**Authors:** {item.author}")
            if pdf_url:
                lines.append(f"**PDF:** {pdf_url}")
            lines.append("\n## Abstract\n\n" + (abstract or item.title))
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body="\n\n".join(lines).strip() + "\n",
                canonical_url=item.url,
                author=item.author,
                published_at=item.published_at,
                metadata=dict(item.metadata),
            )
        if platform == "github":
            body = str(item.metadata.get("description") or item.summary or "").strip()
            try:
                read_res = await self.agent_reach.run("github", "read", [item.url], timeout=45.0)
                if read_res.get("ok") and read_res.get("items"):
                    readme = str(read_res["items"][0].get("text") or "").strip()
                    if readme:
                        body = readme
            except Exception:
                pass
            return FetchedContent(
                outcome=SyncOutcome.SUCCESS,
                title=item.title,
                body=f"# {item.title}\n\n{body or item.title}\n",
                canonical_url=item.url,
                author=item.author,
                published_at=item.published_at,
                metadata=dict(item.metadata),
            )
        body = str(item.metadata.get("text") or item.summary or item.title).strip()
        return FetchedContent(
            outcome=SyncOutcome.SUCCESS,
            title=item.title,
            body=f"# {item.title}\n\n{body}\n",
            canonical_url=item.url,
            author=item.author,
            published_at=item.published_at,
            metadata=dict(item.metadata),
        )


async def run_active_search(
    coord: StorageCoordinator,
    llm_router: Any,
    plugin: ActiveSearchPlugin,
    *,
    platforms: list[str] | None = None,
    custom_queries: list[SearchQueryPlan] | None = None,
    limit_per_query: int = 5,
    rate_new: bool = True,
) -> dict[str, Any]:
    plans = (
        list(custom_queries)
        if custom_queries is not None
        else await generate_active_search_queries(coord, llm_router, platforms=platforms)
    )
    platform_status: dict[str, str] = {}
    errors: list[dict[str, Any]] = []
    ingested_ids: list[str] = []
    dedup_count = 0

    for plan in plans:
        res = await plugin.execute_plan(plan, limit=limit_per_query)
        prev = platform_status.get(plan.platform)
        if res.outcome in {SyncOutcome.SUCCESS, SyncOutcome.ZERO_NEW}:
            if prev != "success":
                platform_status[plan.platform] = "success"
        else:
            if prev != "success":
                platform_status[plan.platform] = res.outcome.value
            errors.extend(res.errors)
            continue

        for item in res.items:
            fetched = await plugin.fetch_item_content(item)
            if fetched.outcome != SyncOutcome.SUCCESS:
                continue
            source_type = "paper" if plan.platform == "arxiv" else ("bookmark" if plan.platform == "x" else "web")
            note = f"[{plan.intent}] {plan.query}" + (f" ({plan.target_ref})" if plan.target_ref else "")
            ing = ingest_document(
                coord,
                title=fetched.title or item.title,
                body=fetched.body or item.summary or item.title,
                source_type=source_type,
                channel=f"search_{plan.platform}",
                origin_ref=item.url or item.external_id,
                author=fetched.author or item.author,
                published_at=fetched.published_at or item.published_at,
                canonical_url=fetched.canonical_url or item.url,
                collector_note=note,
            )
            if ing.deduplicated:
                dedup_count += 1
            else:
                ingested_ids.append(ing.doc_id)
                if rate_new and llm_router is not None:
                    try:
                        await rate_document(coord, llm_router, ing.doc_id)
                    except Exception:
                        pass

    return {
        "queries_executed": len(plans),
        "ingested": len(ingested_ids),
        "deduplicated": dedup_count,
        "doc_ids": ingested_ids,
        "platform_status": platform_status,
        "errors": errors,
    }
