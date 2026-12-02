from __future__ import annotations

import os
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from pptx import Presentation

from doraku.agent.pi_config import sync_builtin_skills, write_pi_models_json
from doraku.agent.pi_rpc import PiRpcClient, PiSandboxPolicy
from doraku.agent.works import WorkService
from doraku.config import DorakuConfig, resolve_secret
from doraku.daemon.jobs import JobContext, JobEventBus, JobPhase, JobRunner
from doraku.ingest.dedup import ingest_document
from doraku.ingest.personal import import_personal_file
from doraku.ingest.plugins.rss import import_opml
from doraku.llm.cold_start import confirm_cold_start_drafts, run_cold_start_synthesis
from doraku.llm.proposals import (
    apply_proposal_action,
    edit_viewpoint_directly,
    list_due_predictions,
    review_prediction,
)
from doraku.llm.rating import rate_document, set_manual_rating, set_stance
from doraku.llm.recommend import build_today_recommendations
from doraku.llm.router import LLMRouter
from doraku.llm.wiki_compiler import compile_documents_incrementally
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.live
@pytest.mark.asyncio
async def test_m1_live_end_to_end_acceptance(tmp_path: Path):
    if not os.environ.get("DEEPSEEK_TOKEN"):
        pytest.skip("DEEPSEEK_TOKEN is required for live M1 acceptance test")
    if not (os.environ.get("CLAUDE_TOKEN") or os.environ.get("GPT_TOKEN")):
        pytest.skip("CLAUDE_TOKEN or GPT_TOKEN is required for live Pi Agent acceptance test")

    vault_dir = tmp_path / "doraku 验收库" / "我的 知识库"
    runtime_dir = tmp_path / "doraku 运行态"
    cfg = DorakuConfig(
        vault_dir=vault_dir,
        runtime_dir=runtime_dir,
        owner_names=["方汉"],
    )
    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(vault_dir, runtime_dir, db)
    coord.ensure_vault_layout()
    logger = StructuredLogger(cfg.logs_dir, mirror_stdout=False)
    sync_builtin_skills(vault_dir, cfg.resolved_builtin_skills_dir())
    write_pi_models_json(cfg, cfg.resolved_pi_config_dir())

    # 1. Import real personal corpus across years + PPT guideline as Skill + OPML
    personal_files = [
        REPO_ROOT / "test/personal/caifang/202408-昆仑万维fast-fail后布局AI音乐和短剧出海.md",
        REPO_ROOT / "test/personal/caifang/20260417-凤凰网对话方汉采访速记.md",
        REPO_ROOT / "test/personal/speech/20251212-华夏机构投资者年会方汉谈AI泡沫无泡沫才是危机.md",
    ]
    for pf in personal_files:
        assert pf.exists(), f"Missing real test corpus file: {pf}"
        res = import_personal_file(coord, pf, owner_names=["方汉"])
        assert res.doc_id.startswith("doc_")

    ppt_guide = REPO_ROOT / "test/personal/think/PPT写作风格指导方针与结构规范.md"
    assert ppt_guide.exists()
    skill_doc = import_personal_file(coord, ppt_guide, owner_names=["方汉"], import_as_skill=True)
    assert skill_doc.doc_id.startswith("doc_")
    assert list((vault_dir / "skills").glob("*PPT*/SKILL.md"))

    opml_path = REPO_ROOT / "test/rss.opml"
    assert opml_path.exists()
    opml_res = import_opml(db, opml_path.read_text(encoding="utf-8"))
    assert opml_res["added"] > 50

    # Real LLM cold-start 3 drafts synthesis
    llm_router = LLMRouter(cfg, runtime_dir, logger)
    drafts = await run_cold_start_synthesis(coord, llm_router)
    for key in ("methodology", "worldview", "focus"):
        assert drafts[key].exists()
    meth_parsed = parse_markdown_file(drafts["methodology"])
    assert meth_parsed.frontmatter["status"] == "draft"
    coord.validate_citations(meth_parsed.body)
    confirm_cold_start_drafts(coord)

    # 2. Multi-channel dedup + checkpoint crash recovery
    article_body = (
        "实测显示：在多人抢话且强口型对齐的出海短剧制作中，AI配音推理降价并未直接转化为总成本下降，"
        "后期人工审核与口型返工工时占总成本60%以上，因此应按每分钟验收通过的成片总成本评估工具价值。"
    )
    d1 = ingest_document(
        coord,
        title="AI短剧配音成片总成本实测反方分析",
        body=article_body,
        source_type="rss",
        channel="rss",
        origin_ref="feed_real_1",
        canonical_url="https://example.org/ai-dubbing-cost?utm_source=rss",
    )
    d2 = ingest_document(
        coord,
        title="AI短剧配音成片总成本实测反方分析",
        body=article_body,
        source_type="upload",
        channel="manual_upload",
        origin_ref="manual.md",
        canonical_url="https://example.org/ai-dubbing-cost",
    )
    assert d1.doc_id == d2.doc_id and d2.deduplicated is True
    assert len(parse_markdown_file(vault_dir / d1.rel_path).frontmatter["discoveries"]) == 2

    bus = JobEventBus()
    runner = JobRunner(db, logger, bus)
    job_id = runner.enqueue("sim_fetch", {"item": "it_fail"})
    runner.mark_job_running(job_id)
    runner.mark_phase_done(job_id, "it_fail", JobPhase.DISCOVERED)
    runner.mark_item_retry_pending(job_id, "it_fail", JobPhase.FETCHED, "simulated 503")
    resumed_phases: list[str] = []

    async def _sim_handler(ctx: JobContext) -> dict:
        for ph in (JobPhase.DISCOVERED, JobPhase.FETCHED, JobPhase.CONVERTED):
            if not ctx.is_phase_done("it_fail", ph):
                resumed_phases.append(ph.value)
                ctx.mark_phase_done("it_fail", ph)
        return {"ok": True}

    runner.register_handler("sim_fetch", _sim_handler)
    assert runner.recover_interrupted_jobs() == 1
    await runner.run_until_idle()
    assert resumed_phases == ["fetched", "converted"]

    # 3. Rating & Stance decoupling survives re-run without touching wiki/me
    me_before = (vault_dir / "wiki/me/worldview.md").read_text(encoding="utf-8")
    await rate_document(coord, llm_router, d1.doc_id)
    set_manual_rating(coord, d1.doc_id, 5)
    set_stance(coord, d1.doc_id, "disagree")
    rerun_rating = await rate_document(coord, llm_router, d1.doc_id)
    assert rerun_rating["manual_score"] == 5 and rerun_rating["display_score"] == 5
    assert rerun_rating["stance"] == "disagree"
    assert (vault_dir / "wiki/me/worldview.md").read_text(encoding="utf-8") == me_before

    recs = await build_today_recommendations(coord, llm_router, limit=10, max_per_topic=4)
    assert any(r["doc_id"] == d1.doc_id for r in recs)

    # 4. Incremental Wiki compile + proposal edit_approve (v1 -> v2) + prediction review
    untouched = coord.save_wiki_page(
        "wiki/topics/untouched_baseline.md",
        {"id": "topic_untouched", "title": "无关历史专题"},
        "# 无关历史专题\n\n不应被改写。\n",
        validate_refs=False,
    )
    untouched_mtime = untouched.stat().st_mtime_ns
    comp = await compile_documents_incrementally(coord, llm_router, [d1.doc_id])
    assert comp["extracted"] == 1 and len(comp["updated_topics"]) >= 1
    assert untouched.stat().st_mtime_ns == untouched_mtime

    now_iso = datetime.now(timezone.utc).isoformat()
    vp_id = "vp_live_dubbing"
    vp_rel = f"wiki/me/viewpoints/{vp_id}.md"
    coord.save_wiki_page(
        vp_rel,
        {
            "id": vp_id,
            "title": "AI配音短剧成本评估口径",
            "current_version": 1,
            "status": "active",
            "topic_ids": ["ai_dubbing"],
            "updated_at": now_iso,
            "versions": [
                {
                    "version": 1,
                    "statement": "AI配音已直接将短剧交付成本降低50%",
                    "conditions": "单人旁白",
                    "effective_from": "2026-05-01",
                    "evidence_refs": [f"{d1.doc_id}@v1#p01"],
                }
            ],
        },
        f"# AI配音短剧成本评估口径\n\n## v1\n依据 [[{d1.doc_id}@v1#p01]]。\n",
        validate_refs=True,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at) VALUES (?, ?, 1, 'active', '[]', ?, ?, ?)",
            (vp_id, "AI配音短剧成本评估口径", vp_rel, now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO viewpoint_versions(viewpoint_id, version, statement, conditions, effective_from, revision_reason, evidence_refs_json, created_at) VALUES (?, 1, 'AI配音已直接将短剧交付成本降低50%', '单人旁白', '2026-05-01', '', '[]', ?)",
            (vp_id, now_iso),
        )

    prop_id = "prop_live_1"
    prop_rel = f"wiki/proposals/{prop_id}.md"
    coord.save_wiki_page(
        prop_rel,
        {
            "id": prop_id,
            "proposal_type": "revise_viewpoint",
            "status": "pending",
            "target_id": vp_id,
            "title": "修订AI配音成本口径",
            "old_statement": "AI配音已直接将短剧交付成本降低50%",
            "proposed_statement": "按每分钟验收成片总成本评估AI配音",
            "evidence_refs": [f"{d1.doc_id}@v1#p01"],
        },
        f"修订依据 [[{d1.doc_id}@v1#p01]]。\n",
        validate_refs=True,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO proposals(id, proposal_type, status, target_id, title, old_statement, proposed_statement, evidence_refs_json, scope_conditions, rel_path, created_at, updated_at) VALUES (?, 'revise_viewpoint', 'pending', ?, '修订AI配音成本口径', 'AI配音已直接将短剧交付成本降低50%', '按每分钟验收成片总成本评估AI配音', ?, '多人抢话强口型剧集', ?, ?, ?)",
            (prop_id, vp_id, f'["{d1.doc_id}@v1#p01"]', prop_rel, now_iso, now_iso),
        )

    approved = apply_proposal_action(
        coord,
        "prop_live_1",
        action="edit_approve",
        edited_statement="应以每分钟验收通过的成片总成本评价AI配音工具",
        edited_conditions="多人抢话且要求口型对齐的出海剧集",
        revision_reason="实测显示返工工时占60%以上",
    )
    assert approved["version"] == 2

    # Due prediction review
    pred_id = "pred_live_1"
    pred_rel = f"wiki/me/predictions/{pred_id}.md"
    coord.save_wiki_page(
        pred_rel,
        {"id": pred_id, "title": "2026推理单价趋势", "deadline": "2026-12-01", "review_status": "pending"},
        "预测推理成本下降。\n",
        validate_refs=False,
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO predictions(id, title, statement, confidence, deadline, review_status, rel_path, created_at, updated_at) VALUES (?, '2026推理单价趋势', '推理成本下降', 0.8, '2026-12-01', 'pending', ?, ?, ?)",
            (pred_id, pred_rel, now_iso, now_iso),
        )
    assert len(list_due_predictions(db, as_of=date(2026, 12, 2))) == 1
    reviewed = review_prediction(
        coord,
        pred_id,
        outcome="verified",
        actual_result="推理单价实测显著下降",
        analysis="架构与推理引擎双重优化",
    )
    assert reviewed["review_status"] == "reviewed"

    # 5. Real Pi Agent + Skill interactive 5-slide PPT generation -> edit -> Pi re-export -> v3 impact
    use_claude = bool(os.environ.get("CLAUDE_TOKEN"))
    provider = "sudocode-claude" if use_claude else "sudocode-gpt"
    model = "claude-sonnet-5-5" if use_claude else "gpt-6.2-astra"

    def real_pi_factory(sandbox: PiSandboxPolicy) -> PiRpcClient:
        return PiRpcClient(
            pi_bin=cfg.resolved_pi_bin(),
            pi_config_dir=cfg.resolved_pi_config_dir(),
            sandbox=sandbox,
            logger=logger,
            read_timeout=240.0,
        )

    work_svc = WorkService(coord, real_pi_factory, logger, default_provider=provider, default_model=model)
    ppt_events = [
        e
        async for e in work_svc.generate_work(
            "ppt",
            "speech-ppt",
            topic="AI配音短剧的真实成本口径",
            audience="出海内容制作团队与投资人",
            duration_min=10,
            viewpoint_refs=[(vp_id, 2)],
            instructions=(
                f"Generate exactly 5 slides (## P01 through ## P05) in source.md, speaker_notes.md, "
                f"build_notes.md, and deck.pptx using python-pptx. Every factual citation MUST use "
                f"exact existing anchor [[{d1.doc_id}@v1#p01]] and NO invented doc IDs."
            ),
        )
    ]
    assert ppt_events[-1]["type"] == "done", ppt_events[-1]
    work_id = ppt_events[-1]["work_id"]
    pptx_file = Path(ppt_events[-1]["pptx_path"])
    assert pptx_file.exists() and pptx_file.stat().st_size > 1000
    prs = Presentation(str(pptx_file))
    assert len(prs.slides) >= 4

    # Edit source.md then re-export via Pi Agent + Skill
    work_data = work_svc.get_work(work_id)
    edited_md = work_data["source_md"] + f"\n\n## P06 · 行动清单\n- 优先按成片工时核算 [[{d1.doc_id}@v1#p01]]\n\n> 讲稿：现场落地建议。\n"
    work_svc.update_work_source(work_id, edited_md)
    reexp_events = [
        e
        async for e in work_svc.reexport_pptx(
            work_id,
            instructions="Update deck.pptx and speaker_notes.md to include the newly added P06 slide while preserving the visual palette.",
        )
    ]
    assert reexp_events[-1]["type"] == "done", reexp_events[-1]
    prs2 = Presentation(str(Path(reexp_events[-1]["pptx_path"])))
    assert len(prs2.slides) >= len(prs.slides)

    # Generate blog post via real Pi Agent + viewpoint-blog Skill
    blog_events = [
        e
        async for e in work_svc.generate_work(
            "blog",
            "viewpoint-blog",
            topic="AI配音短剧成本核算的误区与修正",
            audience="AI内容创业者",
            duration_min=None,
            viewpoint_refs=[(vp_id, 2)],
            instructions=(
                f"Write source.md as a concise blog post (~400 Chinese characters) in the current staging directory. "
                f"Use ONLY exact existing citation [[{d1.doc_id}@v1#p01]] and NO invented doc IDs."
            ),
        )
    ]
    assert blog_events[-1]["type"] == "done", blog_events[-1]

    # Upgrade viewpoint to v3 -> reverse impact tracks work_id
    edit_viewpoint_directly(
        coord,
        vp_id,
        new_statement="以每分钟验收成片总成本及返工率双指标评价AI配音工具",
        new_conditions="全品类多语言短剧",
        revision_reason="补充返工率维度",
    )
    affected = work_svc.get_affected_works(vp_id)
    assert any(a["work_id"] == work_id and a["used_version"] == 2 and a["current_version"] == 3 for a in affected)

    # 6. Verify logs queryable by job_id & ZERO secret leakage + git status ignores 3rd/ and test/
    job_logs = logger.query(job_id=job_id)
    assert len(job_logs) >= 1
    all_log_text = "\n".join(p.read_text(encoding="utf-8") for p in cfg.logs_dir.glob("*.jsonl*"))
    for secret_env in ("DEEPSEEK_TOKEN", "CLAUDE_TOKEN", "GPT_TOKEN"):
        secret_val = resolve_secret(secret_env, runtime_dir)
        if secret_val and len(secret_val) >= 6:
            assert secret_val not in all_log_text, f"Secret {secret_env} leaked into logs!"

    git_out = subprocess.check_output(["git", "status", "--short"], cwd=str(REPO_ROOT), text=True)
    for line in git_out.splitlines():
        path_part = line[3:].strip()
        assert not path_part.startswith("3rd/"), f"3rd/ leaked into git status: {line}"
        assert not path_part.startswith("test/"), f"test/ leaked into git status: {line}"
