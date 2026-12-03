from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from doraku.ingest.dedup import ingest_document
from doraku.ingest.personal import parse_interview_blocks
from doraku.llm.cold_start import (
    CurrentFocusOutput,
    PersonalCoreOutput,
    SelfMapExtract,
    synthesize_current_focus_draft,
    synthesize_personal_core_drafts,
)
from doraku.llm.wiki_compiler import (
    DocumentExtractOutput,
    TopicCompileOutput,
    compile_documents_incrementally,
)
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file


def _make_coord(tmp_path: Path) -> StorageCoordinator:
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    return coord


@pytest.mark.asyncio
async def test_stage_a_synthesizes_only_methodology_and_worldview_from_self_blocks(tmp_path: Path):
    coord = _make_coord(tmp_path)
    body = "张涛：主持人干扰文本，不应进入提示词。\n\n方汉：从终局倒推研发与组织决策。"
    blocks = parse_interview_blocks(body, owner_names=["方汉"])
    self_res = ingest_document(
        coord,
        title="个人访谈",
        body=body,
        source_type="personal_interview",
        channel="manual_upload",
        origin_ref="iv.md",
        author="方汉",
        is_self=True,
        blocks=blocks,
    )
    ingest_document(
        coord,
        title="外部干扰书签",
        body="外部书签正文干扰内容，不应出现在个人草案提示词中。",
        source_type="zhihu",
        channel="zhihu",
        origin_ref="https://zhuanlan.zhihu.com/p/999",
        is_self=False,
    )

    captured: list[tuple[str, str]] = []
    cite_ref = f"[[{self_res.doc_id}@v1#p02]]"

    class CapturingStageARouter:
        async def complete_json(
            self,
            prompt: str,
            schema_model: type[BaseModel],
            *,
            model_alias: str = "batch",
            system: str = "",
            max_tokens: int = 8192,
        ) -> BaseModel:
            captured.append((schema_model.__name__, prompt))
            if schema_model is SelfMapExtract:
                return SelfMapExtract(
                    methods=[f"从终局倒推决策 {cite_ref}"],
                    worldview_points=[f"终局视角决定资源配置 {cite_ref}"],
                    focus_topics=["组织演进"],
                )
            if schema_model is PersonalCoreOutput:
                return PersonalCoreOutput(
                    methodology_md=f"# 我的方法论\n\n- 从终局倒推研发决策 {cite_ref}\n",
                    worldview_md=f"# 我的世界观\n\n- 组织演进服从终局约束 {cite_ref}\n",
                )
            raise AssertionError(f"Unexpected schema {schema_model}")

    drafts = await synthesize_personal_core_drafts(coord, CapturingStageARouter())  # type: ignore[arg-type]
    assert set(drafts.keys()) == {"methodology", "worldview"}
    assert drafts["methodology"].exists()
    assert drafts["worldview"].exists()
    assert not (coord.vault_dir / "wiki" / "me" / "focus.md").exists()

    assert [name for name, _ in captured] == ["SelfMapExtract", "PersonalCoreOutput"]
    for _, prompt in captured:
        assert "主持人干扰文本" not in prompt
        assert "外部干扰书签" not in prompt
        assert "外部书签正文干扰内容" not in prompt

    meth = parse_markdown_file(drafts["methodology"])
    wv = parse_markdown_file(drafts["worldview"])
    assert meth.frontmatter["status"] == "draft"
    assert wv.frontmatter["status"] == "draft"
    assert len(meth.frontmatter.get("items") or []) >= 1
    assert len(wv.frontmatter.get("items") or []) >= 1
    assert "[[" not in meth.body
    assert "[[" not in wv.body
    assert "从终局倒推研发决策" in meth.body
    assert "组织演进服从终局约束" in wv.body


@pytest.mark.asyncio
async def test_stage_b_synthesizes_focus_from_crawled_media_and_personal_context(tmp_path: Path):
    coord = _make_coord(tmp_path)
    coord.save_wiki_page(
        "wiki/me/methodology.md",
        {"id": "me_methodology", "title": "我的方法论", "status": "draft"},
        "# 我的方法论\n\n- 始终以终局ROI评估AI工程落地。\n",
        validate_refs=False,
    )
    coord.save_wiki_page(
        "wiki/me/worldview.md",
        {"id": "me_worldview", "title": "我的世界观", "status": "draft"},
        "# 我的世界观\n\n- 开源推理框架正在重塑应用层壁垒。\n",
        validate_refs=False,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    with coord.db.connect() as conn:
        conn.execute(
            """
            INSERT INTO sources(id, plugin_id, name, url, enabled, created_at, updated_at)
            VALUES ('src_rss_1', 'rss', 'AI工程周刊', 'https://example.com/feed.xml', 1, ?, ?)
            """,
            (now_iso, now_iso),
        )

    ingest_document(
        coord,
        title="知乎长文：Agent Memory 分层设计",
        body="探讨 episodic 与 semantic memory 在长周期任务中的检索延迟。",
        source_type="zhihu",
        channel="zhihu",
        origin_ref="https://zhuanlan.zhihu.com/p/101",
        collector_note="重点看内存淘汰策略",
        is_self=False,
    )
    ingest_document(
        coord,
        title="微博动态：开源推理引擎吞吐实测",
        body="对比 vLLM 与 SGLang 在多租户并发下的首字延迟。",
        source_type="weibo",
        channel="weibo",
        origin_ref="https://weibo.com/123/abc",
        is_self=False,
    )
    ingest_document(
        coord,
        title="X Post: Local-first SQLite Sync",
        body="Why SQLite WAL and FTS5 fit personal knowledge tools.",
        source_type="x",
        channel="x",
        origin_ref="https://x.com/user/status/42",
        is_self=False,
    )

    captured_prompts: list[str] = []

    class CapturingStageBRouter:
        async def complete_json(
            self,
            prompt: str,
            schema_model: type[BaseModel],
            *,
            model_alias: str = "batch",
            system: str = "",
            max_tokens: int = 8192,
        ) -> BaseModel:
            assert schema_model is CurrentFocusOutput
            captured_prompts.append(prompt)
            return CurrentFocusOutput(
                focus_long_term=["AI 工程化与推理成本控制"],
                focus_current=["Agent Memory 分层检索", "SQLite 本地知识库架构"],
                focus_occasional=["开源推理引擎吞吐对比"],
                focus_paused=["旧版单体框架"],
            )

    focus_path = await synthesize_current_focus_draft(coord, CapturingStageBRouter())  # type: ignore[arg-type]
    assert focus_path == coord.vault_dir / "wiki" / "me" / "focus.md"
    assert focus_path.exists()
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert "知乎长文：Agent Memory 分层设计" in prompt
    assert "微博动态：开源推理引擎吞吐实测" in prompt
    assert "X Post: Local-first SQLite Sync" in prompt
    for ch in ("zhihu", "weibo", "x"):
        assert ch in prompt
    assert "AI工程周刊" in prompt
    assert "终局ROI评估AI工程落地" in prompt

    parsed = parse_markdown_file(focus_path)
    assert parsed.frontmatter["status"] == "active_draft"
    assert parsed.frontmatter["buckets"]["long_term"] == ["AI 工程化与推理成本控制"]
    assert parsed.frontmatter["buckets"]["current_focus"] == ["Agent Memory 分层检索", "SQLite 本地知识库架构"]
    assert parsed.frontmatter["buckets"]["occasional"] == ["开源推理引擎吞吐对比"]
    assert parsed.frontmatter["buckets"]["paused"] == ["旧版单体框架"]
    assert parsed.frontmatter["generated_from"]["external_docs"] == 3
    assert "## long_term" in parsed.body
    assert "## current_focus" in parsed.body
    assert "## occasional" in parsed.body
    assert "## paused" in parsed.body


@pytest.mark.asyncio
async def test_stage_a_and_b_graceful_starter_when_empty(tmp_path: Path):
    coord = _make_coord(tmp_path)

    class ExplodingRouter:
        async def complete_json(self, *args: Any, **kwargs: Any) -> BaseModel:
            raise AssertionError("LLM must not be invoked when personal and media corpora are empty")

    core = await synthesize_personal_core_drafts(coord, ExplodingRouter())  # type: ignore[arg-type]
    assert set(core.keys()) == {"methodology", "worldview"}
    assert core["methodology"].exists()
    assert core["worldview"].exists()
    assert parse_markdown_file(core["methodology"]).frontmatter["status"] == "draft"
    assert parse_markdown_file(core["worldview"]).frontmatter["status"] == "draft"

    focus_path = await synthesize_current_focus_draft(coord, ExplodingRouter())  # type: ignore[arg-type]
    assert focus_path.exists()
    assert parse_markdown_file(focus_path).frontmatter["status"] == "active_draft"


@pytest.mark.asyncio
async def test_stage_b_does_not_call_llm_when_self_blocks_lack_core_drafts_and_media_empty(tmp_path: Path):
    coord = _make_coord(tmp_path)
    ingest_document(
        coord,
        title="本人思考笔记",
        body="从第一性原理推演系统边界。",
        source_type="personal_note",
        channel="manual_upload",
        origin_ref="note.md",
        author="方汉",
        is_self=True,
    )

    class ExplodingRouter:
        async def complete_json(self, *args: Any, **kwargs: Any) -> BaseModel:
            raise AssertionError("LLM must not be invoked when Stage B context is empty")

    focus_path = await synthesize_current_focus_draft(coord, ExplodingRouter())  # type: ignore[arg-type]
    assert focus_path.exists()
    parsed = parse_markdown_file(focus_path)
    assert parsed.frontmatter["status"] == "active_draft"
    assert parsed.frontmatter.get("starter") is True


@pytest.mark.asyncio
async def test_parallel_wiki_compiler_runs_extraction_and_topics_concurrently(tmp_path: Path):
    coord = _make_coord(tmp_path)
    doc_ids: list[str] = []
    for i in range(4):
        res = ingest_document(
            coord,
            title=f"外部技术文档 {i}",
            body=f"第 {i} 篇实测数据说明并行流水线的吞吐收益。",
            source_type="rss",
            channel="rss",
            origin_ref=f"https://example.com/doc-{i}",
            is_self=False,
        )
        doc_ids.append(res.doc_id)

    doc_topic_map = {
        doc_ids[0]: "topic_alpha",
        doc_ids[1]: "topic_alpha",
        doc_ids[2]: "topic_beta",
        doc_ids[3]: "topic_gamma",
    }

    class SlowParallelRouter:
        def __init__(self) -> None:
            self.extract_in_flight = 0
            self.extract_max_in_flight = 0
            self.compile_in_flight = 0
            self.compile_max_in_flight = 0
            self.extract_calls = 0
            self.compile_calls = 0

        def resolve_endpoint(self, model_alias: str) -> Any:
            class _Ep:
                llm_model = "fake-parallel-batch"

            return _Ep()

        async def complete_json(
            self,
            prompt: str,
            schema_model: type[BaseModel],
            *,
            model_alias: str = "batch",
            system: str = "",
            max_tokens: int = 8192,
        ) -> BaseModel:
            if schema_model is DocumentExtractOutput:
                self.extract_calls += 1
                self.extract_in_flight += 1
                self.extract_max_in_flight = max(self.extract_max_in_flight, self.extract_in_flight)
                try:
                    await asyncio.sleep(0.05)
                    matched_doc = next(d for d in doc_ids if d in prompt)
                    topic = doc_topic_map[matched_doc]
                    return DocumentExtractOutput(
                        topics=[topic],
                        key_facts=[f"事实来自 [[{matched_doc}@v1#p01]]"],
                        summary=f"摘要 {matched_doc}",
                    )
                finally:
                    self.extract_in_flight -= 1

            if schema_model is TopicCompileOutput:
                self.compile_calls += 1
                self.compile_in_flight += 1
                self.compile_max_in_flight = max(self.compile_max_in_flight, self.compile_in_flight)
                try:
                    await asyncio.sleep(0.05)
                    slug = next(s for s in ("topic_alpha", "topic_beta", "topic_gamma") if s in prompt)
                    cite_doc = next(d for d, t in doc_topic_map.items() if t == slug)
                    return TopicCompileOutput(
                        title=f"专题 {slug}",
                        body_md=f"# 专题 {slug}\n\n关键依据 [[{cite_doc}@v1#p01]]。\n",
                    )
                finally:
                    self.compile_in_flight -= 1

            raise AssertionError(f"Unexpected schema {schema_model}")

    router = SlowParallelRouter()
    r1 = await compile_documents_incrementally(coord, router, doc_ids, max_concurrency=4)
    assert r1["extracted"] == 4
    assert r1["reused"] == 0
    assert len(r1["updated_topics"]) == 3
    assert router.extract_max_in_flight >= 2
    assert router.compile_max_in_flight >= 2
    for rel in r1["updated_topics"]:
        assert (coord.vault_dir / rel).exists()

    calls_before = (router.extract_calls, router.compile_calls)
    r2 = await compile_documents_incrementally(coord, router, doc_ids, max_concurrency=4)
    assert r2["extracted"] == 0
    assert r2["reused"] == 4
    assert r2["updated_topics"] == []
    assert (router.extract_calls, router.compile_calls) == calls_before


@pytest.mark.asyncio
async def test_stage_a_reports_chunk_and_reduce_progress(tmp_path: Path):
    coord = _make_coord(tmp_path)
    # Create enough distinct self blocks to produce >= 2 map chunks (snippet ~200 chars, chunk threshold = 6000 chars)
    for idx in range(3):
        paras = [f"第{idx}-{p}段：我们持续坚持长期主义、控制杠杆、小步快跑与系统化复盘实验数据。" * 4 for p in range(20)]
        ingest_document(
            coord,
            title=f"方法论访谈 {idx}",
            body="\n\n".join(paras),
            source_type="personal_speech",
            channel="personal_speech",
            origin_ref=f"speech/talk_{idx}.md",
            is_self=True,
        )

    events: list[tuple[int, int, str]] = []

    class ProgressRouter:
        async def complete_json(self, prompt: str, schema_model: Any, **kwargs: Any) -> Any:
            if schema_model is SelfMapExtract:
                return SelfMapExtract(methods=["方法论A"], worldview_points=["世界观B"], focus_topics=[])
            if schema_model is PersonalCoreOutput:
                return PersonalCoreOutput(
                    methodology_md="# 我的方法论\n\n核心原则。\n",
                    worldview_md="# 我的世界观\n\n核心判断。\n",
                )
            raise AssertionError(f"Unexpected schema {schema_model}")

    await synthesize_personal_core_drafts(
        coord,
        ProgressRouter(),  # type: ignore[arg-type]
        on_progress=lambda d, t, p: events.append((d, t, p)),
    )
    assert len(events) >= 4
    first_done, total_steps, _ = events[0]
    assert first_done == 0
    assert total_steps >= 3  # >= 2 map chunks + 1 reduce step
    assert events[-1][0] == total_steps
    assert events[-1][1] == total_steps
    # Progress done is monotonically non-decreasing
    done_seq = [e[0] for e in events]
    assert done_seq == sorted(done_seq)


@pytest.mark.asyncio
async def test_stage_a_repairs_unresolved_block_anchor_and_drops_bogus_doc_citation(tmp_path: Path):
    coord = _make_coord(tmp_path)
    body = "张涛：开场提问。\n\n方汉：第一条长期原则。\n\n张涛：追问。\n\n方汉：第二条复盘方法。"
    blocks = parse_interview_blocks(body, owner_names=["方汉"])
    res = ingest_document(
        coord,
        title="访谈记录",
        body=body,
        source_type="personal_interview",
        channel="personal_interview",
        origin_ref="caifang/interview.md",
        is_self=True,
        blocks=blocks,
    )
    self_block_ids = [b.block_id for b in blocks if b.speaker_role == "self"]
    assert len(self_block_ids) >= 2
    last_self_block = self_block_ids[-1]

    safe_meth, _ = coord.sanitize_citations(f"# 我的方法论\n\n核心方法论依据 [[{res.doc_id}@v1#p91]]。\n")
    safe_wv, _ = coord.sanitize_citations("# 我的世界观\n\n判断依据（[[doc_nonexistent@v1#p01]]）。\n")
    assert f"[[{res.doc_id}@v1#{last_self_block}]]" in safe_meth
    assert "#p91" not in safe_meth
    assert "doc_nonexistent" not in safe_wv
    assert coord.validate_citations(safe_meth) == [f"{res.doc_id}@v1#{last_self_block}"]
    assert coord.validate_citations(safe_wv) == []

    class HallucinatingAnchorRouter:
        async def complete_json(self, prompt: str, schema_model: Any, **kwargs: Any) -> Any:
            if schema_model is SelfMapExtract:
                return SelfMapExtract(methods=["长期原则"], worldview_points=["技术演进"], focus_topics=[])
            if schema_model is PersonalCoreOutput:
                return PersonalCoreOutput(
                    methodology_md=f"# 我的方法论\n\n- 核心方法论依据 [[{res.doc_id}@v1#p91]]。\n",
                    worldview_md="# 我的世界观\n\n- 判断依据（[[doc_nonexistent@v1#p01]]）。\n",
                )
            raise AssertionError(f"Unexpected schema {schema_model}")

    drafts = await synthesize_personal_core_drafts(coord, HallucinatingAnchorRouter())  # type: ignore[arg-type]
    meth_body = parse_markdown_file(drafts["methodology"]).body
    wv_body = parse_markdown_file(drafts["worldview"]).body
    assert "[[" not in meth_body
    assert "[[" not in wv_body
    assert "核心方法论依据" in meth_body
    assert "判断依据" in wv_body
