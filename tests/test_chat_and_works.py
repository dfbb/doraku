from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from pptx import Presentation

from doraku.agent.chat import ChatService
from doraku.agent.pi_rpc import PiRpcEvent, PiSandboxPolicy, PiUnavailableError
from doraku.agent.works import WorkService
from doraku.ingest.dedup import ingest_document
from doraku.llm.proposals import edit_viewpoint_directly
from doraku.observability.logger import StructuredLogger
from doraku.storage.coordinator import CitationValidationError, StorageCoordinator
from doraku.storage.db import Database
from doraku.storage.markdown import dump_markdown


def make_approved_viewpoint_fixture(tmp_path: Path) -> tuple[StorageCoordinator, str, str]:
    db = Database(tmp_path / "rt/state/doraku.db")
    db.init_schema()
    coord = StorageCoordinator(tmp_path / "vault", tmp_path / "rt", db)
    coord.ensure_vault_layout()
    ev = ingest_document(
        coord,
        title="AI短剧实测",
        body="多人对白场景的口型返工吞噬推理成本红利。",
        source_type="rss",
        channel="rss",
        origin_ref="feed_1",
    )
    vp_id = "vp_dub_cost"
    now = datetime.now(timezone.utc).isoformat()
    vp_fm: dict[str, Any] = {
        "id": vp_id,
        "title": "AI配音成本评估口径",
        "current_version": 2,
        "status": "active",
        "topic_ids": ["ai_dubbing"],
        "updated_at": now,
        "versions": [
            {
                "version": 1,
                "statement": "AI配音降低成本50%",
                "conditions": "单人旁白",
                "effective_from": "2026-05-01",
                "evidence_refs": [f"{ev.doc_id}@v1#p01"],
            },
            {
                "version": 2,
                "statement": "应以每分钟验收成片总成本评价AI配音",
                "conditions": "多人抢话剧集",
                "effective_from": "2026-12-01",
                "supersedes_version": 1,
                "evidence_refs": [f"{ev.doc_id}@v1#p01"],
            },
        ],
    }
    coord.save_wiki_page(
        f"wiki/me/viewpoints/{vp_id}.md",
        vp_fm,
        f"# AI配音成本评估口径\n\n## v2\n证据见 [[{ev.doc_id}@v1#p01]]。\n",
        validate_refs=True,
    )
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO viewpoints(id, title, current_version, status, topic_ids_json, rel_path, created_at, updated_at)
            VALUES (?, ?, 2, 'active', '["ai_dubbing"]', ?, ?, ?)
            """,
            (vp_id, vp_fm["title"], f"wiki/me/viewpoints/{vp_id}.md", now, now),
        )
        for v in vp_fm["versions"]:
            conn.execute(
                """
                INSERT INTO viewpoint_versions(
                    viewpoint_id, version, statement, conditions, effective_from,
                    supersedes_version, revision_reason, evidence_refs_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, '', '[]', ?)
                """,
                (
                    vp_id,
                    v["version"],
                    v["statement"],
                    v["conditions"],
                    v["effective_from"],
                    v.get("supersedes_version"),
                    now,
                ),
            )
    return coord, vp_id, ev.doc_id


class FakePiWorkClient:
    def __init__(self, sandbox: PiSandboxPolicy, cite_ref: str, vp_ref: tuple[str, int]) -> None:
        self.sandbox = sandbox
        self.cite_ref = cite_ref
        self.vp_ref = vp_ref

    async def start(self, provider: str, model: str) -> None:
        self.sandbox.staging_dir.mkdir(parents=True, exist_ok=True)

    async def prompt(self, text: str) -> AsyncIterator[PiRpcEvent]:
        yield PiRpcEvent(type="delta", payload={"delta": "Generating draft..."})
        staging = self.sandbox.staging_dir
        is_reexport = "re-export" in text.lower() or "重导" in text
        if not is_reexport:
            fm = {
                "work_type": "ppt" if "speech-ppt" in text else "blog",
                "status": "draft",
                "title": "AI短剧演讲",
                "audience": "投资人",
                "duration_min": 10,
                "used_viewpoints": [{"id": self.vp_ref[0], "version": self.vp_ref[1]}],
                "citations": [self.cite_ref.strip("[]")],
            }
            body = f"# 第一幕：现实口径\n\n## P01 · 成片验收总成本\n- 依据 {self.cite_ref}\n\n> 讲稿：大家好。\n"
            (staging / "source.md").write_text(dump_markdown(fm, body), encoding="utf-8")

        (staging / "speaker_notes.md").write_text("## P01\n大家好。\n", encoding="utf-8")
        (staging / "build_notes.md").write_text("Dark editorial palette, Noto Sans CJK SC.\n", encoding="utf-8")
        if "speech-ppt" in text or is_reexport:
            prs = Presentation()
            slide = prs.slides.add_slide(prs.slide_layouts[0])
            slide.shapes.title.text = "AI短剧成片成本口径"
            prs.save(str(staging / "deck.pptx"))
        yield PiRpcEvent(type="response", payload={"success": True})

    async def close(self) -> None:
        pass


class FakePiWorkFactory:
    def __init__(self, cite_ref: str, vp_ref: tuple[str, int]) -> None:
        self.cite_ref = cite_ref
        self.vp_ref = vp_ref

    def __call__(self, sandbox: PiSandboxPolicy) -> FakePiWorkClient:
        return FakePiWorkClient(sandbox, self.cite_ref, self.vp_ref)


class CrashingPiFactory:
    def __call__(self, sandbox: PiSandboxPolicy):
        class _Crashing:
            async def start(self, provider: str, model: str) -> None:
                pass

            async def prompt(self, text: str) -> AsyncIterator[PiRpcEvent]:
                yield PiRpcEvent(type="delta", payload={"delta": "starting..."})
                raise PiUnavailableError("simulated pi crash mid-reexport")

            async def close(self) -> None:
                pass

        return _Crashing()


@pytest.mark.asyncio
async def test_work_generation_reexport_and_reverse_viewpoint_impact(tmp_path: Path):
    coord, vp_id, doc_id = make_approved_viewpoint_fixture(tmp_path)
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)
    svc = WorkService(
        coord,
        FakePiWorkFactory(cite_ref=f"[[{doc_id}@v1#p01]]", vp_ref=(vp_id, 2)),
        logger,
    )
    events = [
        e
        async for e in svc.generate_work(
            "ppt",
            "speech-ppt",
            topic="AI短剧",
            audience="投资人",
            duration_min=10,
            viewpoint_refs=[(vp_id, 2)],
        )
    ]
    assert events[-1]["type"] == "done"
    work_id = events[-1]["work_id"]

    new_md = dump_markdown(
        {
            "work_type": "ppt",
            "status": "draft",
            "title": "AI短剧演讲",
            "used_viewpoints": [{"id": vp_id, "version": 2}],
            "citations": [f"{doc_id}@v1#p01"],
        },
        f"## P01 · 修改后标题\n引用 [[{doc_id}@v1#p01]]\n\n> 讲稿：更新后的讲稿。\n",
    )
    svc.update_work_source(work_id, new_md)

    failing_svc = WorkService(coord, CrashingPiFactory(), logger)
    err_events = [e async for e in failing_svc.reexport_pptx(work_id)]
    assert err_events[-1]["type"] == "error"
    assert "修改后标题" in svc.get_work(work_id)["source_md"]

    ok_events = [e async for e in svc.reexport_pptx(work_id)]
    assert ok_events[-1]["type"] == "done"
    assert Path(ok_events[-1]["pptx_path"]).stat().st_size > 0

    svc.finalize_work(work_id)
    with pytest.raises(ValueError, match="finalized"):
        svc.update_work_source(work_id, "attempted overwrite")

    edit_viewpoint_directly(coord, vp_id, new_statement="v3新表述", new_conditions="新条件")
    affected = svc.get_affected_works(vp_id)
    assert len(affected) == 1
    assert affected[0]["work_id"] == work_id
    assert affected[0]["used_version"] == 2
    assert affected[0]["current_version"] == 3


@pytest.mark.asyncio
async def test_work_commit_rejects_broken_citations_from_pi(tmp_path: Path):
    coord, vp_id, _ = make_approved_viewpoint_fixture(tmp_path)
    svc = WorkService(
        coord,
        FakePiWorkFactory(cite_ref="[[doc_999@v1#p01]]", vp_ref=(vp_id, 2)),
        StructuredLogger(tmp_path / "logs", mirror_stdout=False),
    )
    with pytest.raises(CitationValidationError):
        _ = [
            e
            async for e in svc.generate_work(
                "blog",
                "viewpoint-blog",
                topic="T",
                audience="A",
                duration_min=None,
                viewpoint_refs=[(vp_id, 2)],
            )
        ]
    assert list((tmp_path / "vault/works").iterdir()) == []


@pytest.mark.asyncio
async def test_chat_service_persists_sessions_and_proposes_from_selection(tmp_path: Path):
    coord, vp_id, doc_id = make_approved_viewpoint_fixture(tmp_path)
    logger = StructuredLogger(tmp_path / "logs", mirror_stdout=False)

    class EchoPiFactory:
        def __call__(self, sandbox: PiSandboxPolicy):
            class _Echo:
                async def start(self, provider: str, model: str) -> None:
                    pass

                async def prompt(self, text: str) -> AsyncIterator[PiRpcEvent]:
                    yield PiRpcEvent(type="delta", payload={"delta": f"参考 [[{doc_id}@v1#p01]] 的分析。"})
                    yield PiRpcEvent(type="response", payload={"success": True})

                async def close(self) -> None:
                    pass

            return _Echo()

    chat = ChatService(coord, coord.db, EchoPiFactory(), logger)
    sess = chat.create_session("深度探讨", [{"type": "viewpoint", "id": vp_id, "version": 2}])
    events = [e async for e in chat.send_message(sess["id"], "请梳理核心反驳点")]
    assert events[-1]["type"] == "done"

    messages = chat.get_messages(sess["id"])
    assert len(messages) == 2
    assert messages[0]["role"] == "user" and messages[1]["role"] == "assistant"
    assert f"{doc_id}@v1#p01" in messages[1]["citations"]

    prop = chat.propose_from_selection("应以单位验收成片分钟成本作为唯一衡量口径", doc_id)
    assert prop["status"] == "pending"
    assert (tmp_path / "vault" / prop["rel_path"]).exists()
