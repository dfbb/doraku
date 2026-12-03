from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from fastapi import Request

from doraku.agent.chat import ChatService
from doraku.agent.works import WorkService
from doraku.config import DorakuConfig
from doraku.daemon.jobs import JobEventBus, JobRunner
from doraku.daemon.pipeline import PipelineOrchestrator
from doraku.daemon.scheduler import DaemonScheduler
from doraku.ingest.agent_reach_login import AgentReachLoginService
from doraku.ingest.cookies import CookieStore
from doraku.ingest.plugins.rss import RssSourcePlugin
from doraku.ingest.search import ActiveSearchPlugin
from doraku.llm.focus_classifier import FocusReclassifier
from doraku.llm.router import LLMRouter
from doraku.observability.logger import StructuredLogger
from doraku.plugins.registry import PluginRegistry
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database


@dataclass
class DorakuContainer:
    cfg: DorakuConfig
    db: Database
    coord: StorageCoordinator
    logger: StructuredLogger
    event_bus: JobEventBus
    runner: JobRunner
    scheduler: DaemonScheduler
    registry: PluginRegistry
    llm_router: LLMRouter
    rss_plugin: RssSourcePlugin
    cookie_store: CookieStore
    active_search_plugin: ActiveSearchPlugin
    work_service: WorkService
    chat_service: ChatService
    agent_reach_login: AgentReachLoginService
    crawl_lock: asyncio.Lock
    pipeline: PipelineOrchestrator
    session_token: str = ""
    focus_reclassifier: FocusReclassifier | None = None
    extra: dict[str, Any] | None = None


def get_container(request: Request) -> DorakuContainer:
    return request.app.state.container
