from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.daemon.reinit import reinit_workspace
from doraku.ingest.dedup import ingest_document
from doraku.llm.cold_start import PersonalCoreOutput, ProfileCardOutput, SelfMapExtract
from doraku.llm.focus_classifier import (
    DocFocusMatch,
    FocusBatchClassifyOutput,
    classify_documents_for_focus_items,
)
from doraku.storage.coordinator import (
    VAULT_FILENAME_RE,
    StorageCoordinator,
    format_vault_filename,
    sanitize_filename_title,
)
from doraku.storage.db import Database
from doraku.storage.markdown import parse_markdown_file
from doraku.storage.migration_v2 import migrate_vault_to_v2
from doraku.storage.profile_cards import (
    ProfileCard,
    load_profile_cards,
    parse_profile_cards_from_markdown,
    save_profile_cards,
    strip_citations,
)


def test_clean_vault_filename_strips_punctuation_and_truncates_10_cjk():
    exact = format_vault_filename(
        "zhihu",
        "我要吃饭方法发发",
        timestamp="2026-03-04T14:51:03+08:00",
        timezone_name="Asia/Shanghai",
    )
    assert exact == "zhihu_20260304145103_我要吃饭方法发发.md"

    long_noisy = format_vault_filename(
        "weibo",
        "这是一个除了AI搞钱还是搞钱的合集……当然有效性还是得自己验证🐶！",
        timestamp="2026-03-04T06:51:03Z",
        timezone_name="Asia/Shanghai",
    )
    assert VAULT_FILENAME_RE.match(long_noisy)
    assert long_noisy.startswith("weibo_20260304145103_")
    stem_title = long_noisy[:-3].split("_", 2)[2]
    assert "…" not in stem_title and "🐶" not in stem_title and "！" not in stem_title
    assert len(sanitize_filename_title("我要吃饭方法发发一一二二三三", max_cjk=10)) == 10
    assert sanitize_filename_title("！@#￥%……&*（）", max_cjk=10) == "untitled"


def test_git_versioning_chinese_filenames_and_reinit_preserves_old_tag(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db, timezone_name="Asia/Shanghai")
    coord.ensure_vault_layout()

    res = ingest_document(
        coord,
        title="中文标题测试：带标点，且超过十个汉字以上截断！",
        body="测试正文内容。",
        source_type="zhihu",
        channel="zhihu",
        origin_ref="https://zhihu.com/p/1",
    )
    assert VAULT_FILENAME_RE.match(Path(res.rel_path).name)
    assert (cfg.vault_dir / ".git").exists()
    assert coord.git.has_changes() is False

    # Edit focus profile -> committed cleanly with index.md
    save_profile_cards(
        coord,
        "focus",
        [ProfileCard(id="foc_1", title="Agent 工程化", bucket="current_focus")],
    )
    assert coord.git.has_changes() is False
    commits = coord.git.list_commits(limit=10)
    assert len(commits) >= 2

    # --reinit tags old state and creates a new blank commit while keeping old files in the git tag
    reinit_res = reinit_workspace(cfg)
    old_tag = reinit_res["reinit_tag"]
    assert old_tag.startswith("pre-reinit-")
    assert coord.git.has_changes() is False
    assert not (cfg.vault_dir / res.rel_path).exists()
    show_proc = subprocess.run(
        ["git", "-C", str(cfg.vault_dir), "ls-tree", "-r", "--name-only", old_tag],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.rel_path in show_proc.stdout
    assert "wiki/me/focus.md" in show_proc.stdout


def test_parse_legacy_focus_prefers_markdown_body_over_stale_frontmatter():
    fm = {
        "id": "me_focus",
        "buckets": {
            "long_term": ["旧的前端元数据"],
            "current_focus": ["过时条目"],
        },
    }
    body = (
        "# 我目前关注的问题\n\n"
        "## long_term（长期核心关注）\n"
        "- AGI 是否已经到来\n"
        "- 具身智能方向的技术进展\n\n"
        "## current_focus（近期高优关注）\n"
        "- LLM 训练技术进展 [[doc_1@v1#p01]]\n"
    )
    cards = parse_profile_cards_from_markdown("focus", fm, body)
    titles = [c.title for c in cards]
    assert titles == ["AGI 是否已经到来", "具身智能方向的技术进展", "LLM 训练技术进展"]
    assert "过时条目" not in titles
    assert "[[" not in strip_citations(body)
    assert "\n" in strip_citations(body)


@pytest.mark.asyncio
async def test_wiki_v2_api_incremental_focus_reclassify_and_outputs_tab(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])

    classify_calls: list[str] = []

    class _FocusRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is FocusBatchClassifyOutput:
                classify_calls.append(prompt)
                # Inspect which focus IDs are in the prompt
                fids_in_prompt = [
                    line.split(" | ")[0][2:].strip()
                    for line in prompt.splitlines()
                    if line.startswith("- foc_")
                ]
                with Database(cfg.db_path).connect() as conn:
                    dids = [str(r["id"]) for r in conn.execute("SELECT id FROM documents WHERE is_self = 0").fetchall()]
                matches = []
                for did in dids:
                    if did in prompt:
                        matches.append(DocFocusMatch(doc_id=did, focus_ids=list(fids_in_prompt), reason="匹配"))
                return FocusBatchClassifyOutput(matches=matches)
            if schema is SelfMapExtract:
                return SelfMapExtract(methods=["第一性原理"], worldview_points=["STEM 与电力"], focus_topics=[])
            if schema is PersonalCoreOutput:
                return PersonalCoreOutput(
                    methodology_items=[ProfileCardOutput(title="第一性原理", detail="拆解到最基本物理与逻辑约束。")],
                    worldview_items=[ProfileCardOutput(title="中国生产力依靠 STEM 工程师和电力", detail="决定制造与算力长期成本。")],
                )
            raise AssertionError(f"Unexpected schema {schema}")

    app = create_app(cfg, llm_router=_FocusRouter(), enable_scheduler_loop=False, acquire_lock=False)
    async with app.router.lifespan_context(app):
        c = app.state.container
        token = c.session_token
        headers = {"Authorization": f"Bearer {token}"}

        # Seed initial focus card + 2 external docs (older then newer) + 2 personal outputs + 1 personal note
        save_profile_cards(
            c.coord,
            "focus",
            [ProfileCard(id="foc_existing", title="AI Agent 工程", bucket="current_focus")],
        )
        d_old = ingest_document(
            c.coord,
            title="较早的 Agent 文章",
            body="早期探讨。",
            source_type="zhihu",
            channel="zhihu",
            origin_ref="https://zhihu.com/p/old",
        )
        await asyncio.sleep(0.02)
        d_new = ingest_document(
            c.coord,
            title="最新的 Agent 文章",
            body="最新 Agent 上下文工程实践。",
            source_type="x",
            channel="x",
            origin_ref="https://x.com/u/status/2",
        )
        # Personal interview + speech + note
        ingest_document(
            c.coord,
            title="2025媒体深度专访",
            body="张涛：问题。\n\n方汉：中国生产力核心在STEM工程师与电力。",
            source_type="personal_interview",
            channel="personal_import",
            origin_ref="iv.md",
            published_at="2025-06",
            occasion="媒体专访",
            is_self=True,
        )
        ingest_document(
            c.coord,
            title="2026大会主题演讲",
            body="使用第一性原理拆解AI应用终局。",
            source_type="personal_speech",
            channel="personal_import",
            origin_ref="sp.md",
            published_at="2026-01",
            occasion="WAIC 演讲",
            is_self=True,
        )
        ingest_document(
            c.coord,
            title="私人随笔不应出现在输出Tab",
            body="随手记录。",
            source_type="personal_note",
            channel="personal_import",
            origin_ref="note.md",
            is_self=True,
        )
        # Pre-tag existing focus card so we can prove adding a new focus card leaves foc_existing untouched
        await classify_documents_for_focus_items(c.coord, c.llm_router, focus_ids=["foc_existing"])
        classify_calls.clear()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. GET profile focus
            pf = await client.get("/api/v1/wiki/profile/focus", headers=headers)
            assert pf.status_code == 200
            assert pf.json()["items"][0]["doc_count"] == 2

            # 2. Browse focus docs -> strict reverse chronological order (newest first), title & source_label, no rel_path
            docs_resp = await client.get("/api/v1/wiki/focus/foc_existing/documents", headers=headers)
            assert docs_resp.status_code == 200
            browse_items = docs_resp.json()["items"]
            assert [it["doc_id"] for it in browse_items] == [d_new.doc_id, d_old.doc_id]
            assert browse_items[0]["source_label"] == "X"
            assert browse_items[1]["source_label"] == "知乎"
            assert "rel_path" not in browse_items[0]

            # 3. Add second focus item -> triggers incremental reclassification ONLY for new item!
            add_resp = await client.post(
                "/api/v1/wiki/profile/focus/items",
                json={"title": "具身智能与世界模型", "bucket": "long_term", "after_id": "foc_existing"},
                headers=headers,
            )
            assert add_resp.status_code == 200
            new_fid = add_resp.json()["item"]["id"]
            assert add_resp.json()["reclassify_triggered"] is True
            await c.focus_reclassifier.wait_idle()

            assert len(classify_calls) == 1
            assert new_fid in classify_calls[0]
            assert "foc_existing" not in classify_calls[0]  # Existing category NOT re-queried!

            # Both docs now belong to BOTH focus categories (M:N)!
            docs_new = (await client.get(f"/api/v1/wiki/focus/{new_fid}/documents", headers=headers)).json()["items"]
            assert [it["doc_id"] for it in docs_new] == [d_new.doc_id, d_old.doc_id]
            docs_old_after = (await client.get("/api/v1/wiki/focus/foc_existing/documents", headers=headers)).json()["items"]
            assert len(docs_old_after) == 2

            # 4. Update new focus item -> reclassifies ONLY that item
            classify_calls.clear()
            upd_resp = await client.put(
                f"/api/v1/wiki/profile/focus/items/{new_fid}",
                json={"title": "具身智能与视频世界模型", "detail": "", "bucket": "long_term"},
                headers=headers,
            )
            assert upd_resp.status_code == 200
            assert upd_resp.json()["reclassify_triggered"] is True
            await c.focus_reclassifier.wait_idle()
            assert len(classify_calls) == 1
            assert new_fid in classify_calls[0]
            assert "foc_existing" not in classify_calls[0]

            # 5. Delete focus item -> removes its tags with ZERO LLM calls
            classify_calls.clear()
            del_resp = await client.delete(f"/api/v1/wiki/profile/focus/items/{new_fid}", headers=headers)
            assert del_resp.status_code == 200
            assert classify_calls == []
            with c.db.connect() as conn:
                assert conn.execute("SELECT COUNT(*) FROM document_focus_tags WHERE focus_id = ?", (new_fid,)).fetchone()[0] == 0
                assert conn.execute("SELECT COUNT(*) FROM document_focus_tags WHERE focus_id = 'foc_existing'").fetchone()[0] == 2

            # 6. Search endpoint finds content without filename
            sr = await client.get("/api/v1/wiki/search?q=上下文工程", headers=headers)
            assert sr.status_code == 200
            assert sr.json()["total"] == 1
            assert sr.json()["items"][0]["doc_id"] == d_new.doc_id
            assert "rel_path" not in sr.json()["items"][0]

            # 7. My Outputs tab returns only interviews & speeches with accurate counts
            out_all = await client.get("/api/v1/wiki/outputs", headers=headers)
            assert out_all.status_code == 200
            odata = out_all.json()
            assert odata["counts"] == {"all": 2, "interview": 1, "speech": 1}
            assert [it["output_kind"] for it in odata["items"]] == ["speech", "interview"]

            out_iv = await client.get("/api/v1/wiki/outputs?kind=interview", headers=headers)
            assert out_iv.status_code == 200
            assert len(out_iv.json()["items"]) == 1
            assert out_iv.json()["items"][0]["output_label"] == "采访"

            # 8. Methodology/Worldview cards + regenerate endpoint
            regen = await client.post("/api/v1/wiki/profile/regenerate", json={"kind": "me_core"}, headers=headers)
            assert regen.status_code == 200
            await asyncio.sleep(0.05)
            meth_pf = (await client.get("/api/v1/wiki/profile/methodology", headers=headers)).json()
            wv_pf = (await client.get("/api/v1/wiki/profile/worldview", headers=headers)).json()
            assert meth_pf["items"][0]["title"] == "第一性原理"
            assert wv_pf["items"][0]["title"] == "中国生产力依靠 STEM 工程师和电力"


@pytest.mark.asyncio
async def test_migrate_vault_to_v2_end_to_end(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt", owner_names=["方汉"])
    db = Database(cfg.db_path)
    db.init_schema()
    coord = StorageCoordinator(cfg.vault_dir, cfg.runtime_dir, db, timezone_name="Asia/Shanghai")
    coord.ensure_vault_layout()

    # Build a legacy v1 file layout manually
    old_raw_rel = "raw/web/2026/doc_legacy1-这是一个老文件名！🐶.md"
    old_raw_abs = cfg.vault_dir / old_raw_rel
    old_raw_abs.parent.mkdir(parents=True, exist_ok=True)
    old_raw_abs.write_text(
        "---\nid: doc_legacy1\ntitle: 这是一个老文件名！🐶\nsource_type: zhihu\nversion: 1\n---\n\n测试老文章内容。\n",
        encoding="utf-8",
    )
    now = "2026-03-04T06:51:03+00:00"
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO documents(id, current_version, title, source_type, is_self, rel_path, status, created_at, updated_at)
            VALUES ('doc_legacy1', 1, '这是一个老文件名！🐶', 'zhihu', 0, ?, 'active', ?, ?)
            """,
            (old_raw_rel, now, now),
        )
        conn.execute(
            "INSERT INTO document_versions(doc_id, version, content_hash, rel_path, created_at) VALUES ('doc_legacy1', 1, 'h1', ?, ?)",
            (old_raw_rel, now),
        )
        conn.execute(
            "INSERT INTO discoveries(doc_id, channel, discovered_at, origin_ref) VALUES ('doc_legacy1', 'zhihu', ?, 'https://zhihu.com/p/1')",
            (now,),
        )
        conn.execute(
            """
            INSERT INTO documents(id, current_version, title, source_type, is_self, rel_path, status, created_at, updated_at)
            VALUES ('doc_self1', 1, '个人演讲', 'personal_speech', 1, 'raw/personal/speeches/2026/doc_self1-old.md', 'active', ?, ?)
            """,
            (now, now),
        )
        self_abs = cfg.vault_dir / "raw/personal/speeches/2026/doc_self1-old.md"
        self_abs.parent.mkdir(parents=True, exist_ok=True)
        self_abs.write_text("---\nid: doc_self1\ntitle: 个人演讲\nversion: 1\nsource_type: personal_speech\n---\n\n第一性原理与STEM工程师电力。\n", encoding="utf-8")
        conn.execute(
            "INSERT INTO document_versions(doc_id, version, content_hash, rel_path, created_at) VALUES ('doc_self1', 1, 'h2', 'raw/personal/speeches/2026/doc_self1-old.md', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO doc_blocks(doc_id, version, block_id, start_line, end_line, snippet, speaker_role) VALUES ('doc_self1', 1, 'p01', 1, 1, '第一性原理与STEM工程师电力。', 'self')"
        )

    # Legacy topic page + manually edited focus.md + citation-heavy methodology/worldview
    old_topic = cfg.vault_dir / "wiki/topics/ai_legacy.md"
    old_topic.parent.mkdir(parents=True, exist_ok=True)
    old_topic.write_text("---\nid: topic_ai_legacy\ntitle: AI Legacy\n---\n\nOld topic content.\n", encoding="utf-8")
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO wiki_pages(rel_path, page_id, page_type, title, status, content_hash, updated_at) VALUES ('wiki/topics/ai_legacy.md', 'topic_ai_legacy', 'topic', 'AI Legacy', 'active', 'hh', ?)",
            (now,),
        )

    (cfg.vault_dir / "wiki/me/focus.md").write_text(
        "---\nid: me_focus\nbuckets:\n  current_focus:\n  - 过时前端项\n---\n\n# 我目前关注的问题\n\n## long_term\n- AGI 是否到来\n",
        encoding="utf-8",
    )
    (cfg.vault_dir / "wiki/me/methodology.md").write_text(
        "---\nid: me_methodology\ntitle: 我的方法论\n---\n\n# 《我的方法论》草案\n\n- 旧细节 [[doc_self1@v1#p01]]\n",
        encoding="utf-8",
    )
    (cfg.vault_dir / "wiki/me/worldview.md").write_text(
        "---\nid: me_worldview\ntitle: 我的世界观\n---\n\n# 《我的世界观》草案\n\n- 旧观点 [[doc_self1@v1#p01]]\n",
        encoding="utf-8",
    )

    class _MigrationRouter:
        async def complete_json(self, prompt: str, schema: Any, **kwargs: Any) -> Any:
            if schema is SelfMapExtract:
                return SelfMapExtract(methods=["第一性原理"], worldview_points=["STEM 与电力"], focus_topics=[])
            if schema is PersonalCoreOutput:
                return PersonalCoreOutput(
                    methodology_items=[ProfileCardOutput(title="第一性原理", detail="从最基础约束出发推演问题。")],
                    worldview_items=[ProfileCardOutput(title="中国生产力依靠 STEM 工程师和电力", detail="决定算力与工业成本。")],
                )
            if schema is FocusBatchClassifyOutput:
                return FocusBatchClassifyOutput(
                    matches=[DocFocusMatch(doc_id="doc_legacy1", focus_ids=[load_profile_cards(coord, "focus")["items"][0]["id"]], reason="相关")]
                )
            raise AssertionError(f"Unexpected schema: {schema}")

    dry = await migrate_vault_to_v2(cfg, dry_run=True)
    assert dry["dry_run"] is True
    assert dry["docs_to_rename"] == 2
    assert dry["legacy_topics_to_remove"] == 1
    assert dry["focus_items_detected"] == 1

    res = await migrate_vault_to_v2(cfg, router=_MigrationRouter(), dry_run=False, skip_llm=False)
    assert res["renamed_docs"] == 2
    assert res["removed_legacy_topics"] == 1
    assert res["focus_items_count"] == 1
    assert res["methodology_cards_count"] == 1
    assert res["worldview_cards_count"] == 1
    assert res["tagged_relations"] == 1
    assert res["old_tag"].startswith("pre-v2-migration-")
    assert res["new_tag"].startswith("wiki-v2-")
    assert Path(res["db_backup"]).exists()

    # Legacy topic removed from working tree, preserved in old_tag!
    assert not old_topic.exists()
    ls_old = subprocess.run(
        ["git", "-C", str(cfg.vault_dir), "ls-tree", "-r", "--name-only", res["old_tag"]],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "wiki/topics/ai_legacy.md" in ls_old.stdout
    assert old_raw_rel in ls_old.stdout

    # Working tree uses clean filenames and clean cards without citations
    with db.connect() as conn:
        new_rel = conn.execute("SELECT rel_path FROM documents WHERE id = 'doc_legacy1'").fetchone()[0]
        assert VAULT_FILENAME_RE.match(Path(new_rel).name)
        assert new_rel.endswith("zhihu_20260304145103_这是一个老文件名.md")
        assert (cfg.vault_dir / new_rel).exists()
        assert conn.execute("SELECT COUNT(*) FROM document_focus_tags WHERE doc_id = 'doc_legacy1'").fetchone()[0] == 1
    assert "[[" not in (cfg.vault_dir / "wiki/me/methodology.md").read_text(encoding="utf-8")
    assert "[[" not in (cfg.vault_dir / "wiki/me/worldview.md").read_text(encoding="utf-8")
    assert parse_markdown_file(cfg.vault_dir / "wiki/me/focus.md").frontmatter["items"][0]["title"] == "AGI 是否到来"
    assert coord.git.has_changes() is False
