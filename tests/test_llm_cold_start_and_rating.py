from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from doraku.config import load_config
from doraku.ingest.dedup import ingest_document
from doraku.ingest.personal import parse_interview_blocks
from doraku.llm.cold_start import confirm_cold_start_drafts, run_cold_start_synthesis
from doraku.llm.rating import (
    RatingOutput,
    ScreenBatchOutput,
    rate_document,
    screen_rss_batch,
    set_manual_rating,
    set_stance,
)
from doraku.llm.router import LLMRouter
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file


class FakeLLMRouter:
    def __init__(self, responses: list[BaseModel]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    async def complete_json(
        self,
        prompt: str,
        schema_model: type[BaseModel],
        *,
        model_alias: str = "batch",
        system: str = "",
        max_tokens: int = 8192,
    ) -> BaseModel:
        self.calls.append({"prompt": prompt, "schema": schema_model.__name__, "model_alias": model_alias})
        return self._responses.pop(0)


class CapturingFakeRouter:
    def __init__(self, captured_prompts: list[str], cite_ref: str) -> None:
        self.captured_prompts = captured_prompts
        self.cite_ref = cite_ref

    async def complete_json(
        self,
        prompt: str,
        schema_model: type[BaseModel],
        *,
        model_alias: str = "batch",
        system: str = "",
        max_tokens: int = 8192,
    ) -> BaseModel:
        self.captured_prompts.append(prompt)
        name = schema_model.__name__
        if name == "SelfMapExtract":
            return schema_model.model_validate(
                {
                    "methods": [f"从终局倒推决策 {self.cite_ref}"],
                    "worldview_points": [f"终局视角决定资源配置 {self.cite_ref}"],
                    "focus_topics": ["AI 组织与终局推演"],
                }
            )
        return schema_model.model_validate(
            {
                "methodology_md": f"# 我的方法论\n\n- 从终局倒推决策，依据见 {self.cite_ref}。\n",
                "worldview_md": f"# 我的世界观\n\n- 行业变化需从终局倒推，见 {self.cite_ref}。\n",
                "focus_long_term": ["AI 组织演进"],
                "focus_current": ["AI 研发效率与决策框架"],
                "focus_occasional": ["短剧出海"],
                "focus_paused": [],
            }
        )


@pytest.mark.asyncio
async def test_manual_rating_and_stance_survive_rerun(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    res = ingest_document(
        coord,
        title="反方长文",
        body="实测论证与完整成本对比数据...",
        source_type="news_analysis",
        channel="rss",
        origin_ref="f1",
    )
    fake_router = FakeLLMRouter(
        responses=[
            RatingOutput(score=3, reason="初评"),
            RatingOutput(score=2, reason="重评"),
        ]
    )
    first = await rate_document(coord, fake_router, res.doc_id)
    assert first["auto_score"] == 3 and first["display_score"] == 3

    set_manual_rating(coord, res.doc_id, 5)
    set_stance(coord, res.doc_id, "disagree")

    updated = await rate_document(coord, fake_router, res.doc_id)
    assert updated["auto_score"] == 2
    assert updated["manual_score"] == 5
    assert updated["display_score"] == 5
    assert updated["stance"] == "disagree"

    parsed = parse_markdown_file(tmp_path / "vault" / res.rel_path)
    assert parsed.frontmatter["rating"]["display_score"] == 5
    assert parsed.frontmatter["rating"]["manual_score"] == 5
    assert parsed.frontmatter["rating"]["auto_score"] == 2
    assert parsed.frontmatter["stance"] == "disagree"


@pytest.mark.asyncio
async def test_cold_start_excludes_interviewer_blocks_and_cites_self_quotes(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    body = "张涛：主持人观点。\n\n方汉：从终局倒推决策。"
    blocks = parse_interview_blocks(body, owner_names=["方汉"])
    res = ingest_document(
        coord,
        title="访谈",
        body=body,
        source_type="personal_interview",
        channel="manual_upload",
        origin_ref="iv.md",
        author="方汉",
        is_self=True,
        blocks=blocks,
    )
    captured_prompts: list[str] = []
    router = CapturingFakeRouter(captured_prompts, cite_ref=f"[[{res.doc_id}@v1#p02]]")
    drafts = await run_cold_start_synthesis(coord, router)
    assert captured_prompts
    assert all("主持人观点" not in p for p in captured_prompts)
    meth = parse_markdown_file(drafts["methodology"])
    wv = parse_markdown_file(drafts["worldview"])
    foc = parse_markdown_file(drafts["focus"])
    assert meth.frontmatter["status"] == "draft"
    assert wv.frontmatter["status"] == "draft"
    assert foc.frontmatter["status"] == "active_draft"
    assert len(meth.frontmatter.get("items") or []) >= 1
    assert "[[" not in meth.body
    assert "[[" not in wv.body
    assert "从终局倒推决策" in meth.body

    confirmed = confirm_cold_start_drafts(coord)
    assert parse_markdown_file(confirmed["methodology"]).frontmatter["status"] == "confirmed"
    assert parse_markdown_file(confirmed["focus"]).frontmatter["status"] == "confirmed"


@pytest.mark.asyncio
async def test_screen_rss_batch_respects_batch_size_and_cap(tmp_path: Path):
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    doc_ids: list[str] = []
    for i in range(5):
        r = ingest_document(
            coord,
            title=f"RSS条目标题{i}",
            body=f"摘要内容 {i}",
            source_type="rss",
            channel="rss",
            origin_ref=f"feed_{i}",
        )
        doc_ids.append(r.doc_id)

    router = FakeLLMRouter(
        responses=[
            ScreenBatchOutput(selected_ids=[doc_ids[4]]),
            ScreenBatchOutput(selected_ids=[doc_ids[1], doc_ids[0]]),
        ]
    )
    selected = await screen_rss_batch(db, router, "AI 工程", batch_size=3, max_selected=2)
    assert len(router.calls) == 2
    assert selected == [doc_ids[4], doc_ids[1]]


@pytest.mark.asyncio
async def test_llm_router_supports_openai_and_anthropic_with_json_retry(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_TOKEN", "sk-test-deepseek")
    monkeypatch.setenv("CLAUDE_TOKEN", "sk-test-claude")
    rt = tmp_path / "rt"
    cfg = load_config(runtime_dir=rt)
    logger = StructuredLogger(rt / "logs", mirror_stdout=False)

    attempts = {"openai": 0, "anthropic": 0}

    def transport_handler(req: httpx.Request) -> httpx.Response:
        if "api.deepseek.com" in str(req.url):
            attempts["openai"] += 1
            if attempts["openai"] == 1:
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"content": "not valid json"}}], "usage": {"total_tokens": 12}},
                )
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": json.dumps({"score": 4, "reason": "一手数据充分"})}}],
                    "usage": {"total_tokens": 42},
                },
            )
        attempts["anthropic"] += 1
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": json.dumps({"score": 5, "reason": "深度洞见"})}],
                "usage": {"input_tokens": 20, "output_tokens": 15},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
    router = LLMRouter(cfg, rt, logger, client=client)

    r1 = await router.complete_json("score this", RatingOutput, model_alias="batch")
    assert r1.score == 4 and attempts["openai"] == 2

    r2 = await router.complete_json("score deep", RatingOutput, model_alias="claude-sonnet-5-5")
    assert r2.score == 5 and attempts["anthropic"] == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_llm_router_bumps_max_tokens_when_truncated_by_length(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_TOKEN", "sk-test-deepseek")
    rt = tmp_path / "rt"
    cfg = load_config(runtime_dir=rt)
    assert cfg.batch_model.max_output_tokens == 393216
    seen_max_tokens: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_max_tokens.append(body["max_tokens"])
        if len(seen_max_tokens) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": ""}, "finish_reason": "length"}],
                    "usage": {"total_tokens": body["max_tokens"]},
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"score": 4, "reason": "ok"}'}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 200},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    router = LLMRouter(cfg, rt, StructuredLogger(rt / "logs", mirror_stdout=False), client=client)
    res = await router.complete_json("rate", RatingOutput, model_alias="batch", max_tokens=4096)
    assert res.score == 4
    assert seen_max_tokens == [4096, 8192]
    await client.aclose()


@pytest.mark.asyncio
async def test_llm_router_parses_json_with_nested_markdown_fences_and_extra_data(tmp_path: Path, monkeypatch):
    from doraku.llm.wiki_compiler import TopicCompileOutput

    monkeypatch.setenv("DEEPSEEK_TOKEN", "sk-test-deepseek")
    rt = tmp_path / "rt"
    cfg = load_config(runtime_dir=rt)

    # 1. Raw JSON whose body_md contains inner Markdown fenced code blocks (e.g. AsyncGRPOTrainer)
    raw_with_inner_fence = json.dumps(
        {
            "title": "AsyncGRPOTrainer",
            "body_md": "# AsyncGRPOTrainer\n\n```python\nclass AsyncGRPOTrainer:\n    pass\n```\n\n```\n\n```\n",
        },
        ensure_ascii=False,
    )
    # 2. Outer ```json ... ``` fence wrapping JSON that ALSO has inner ```python ... ``` code blocks
    outer_fenced_with_inner = f"```json\n{raw_with_inner_fence}\n```"
    # 3. Valid JSON followed by extra trailing JSON/text ("Extra data: line 2 column 1")
    extra_data_payload = f"{raw_with_inner_fence}\n{{\"note\": \"extra\"}}\nDone."
    # 4. Non-JSON on attempt 0 triggers DeepSeek json_object response_format on retry
    responses = [raw_with_inner_fence, outer_fenced_with_inner, extra_data_payload, "plain markdown", raw_with_inner_fence]
    seen_response_formats: list[Any] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        seen_response_formats.append(body.get("response_format"))
        content = responses.pop(0)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300},
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    router = LLMRouter(cfg, rt, StructuredLogger(rt / "logs", mirror_stdout=False), client=client)

    out1 = await router.complete_json("compile", TopicCompileOutput, model_alias="batch")
    out2 = await router.complete_json("compile", TopicCompileOutput, model_alias="batch")
    out3 = await router.complete_json("compile", TopicCompileOutput, model_alias="batch")
    out4 = await router.complete_json("compile", TopicCompileOutput, model_alias="batch")
    await client.aclose()

    for out in (out1, out2, out3, out4):
        assert out.title == "AsyncGRPOTrainer"
        assert "class AsyncGRPOTrainer" in out.body_md
    # Attempt 0 for out1/out2/out3 succeeded on first try without retry; out4 retried with json_object
    assert seen_response_formats == [None, None, None, None, {"type": "json_object"}]
