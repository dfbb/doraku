from __future__ import annotations

import json
import stat
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from pptx import Presentation

from doraku.agent.pi_rpc import PiRpcEvent, PiSandboxPolicy
from doraku.api.app import create_app
from doraku.config import DorakuConfig
from doraku.storage.markdown import dump_markdown


class _FakeApiPiFactory:
    def __init__(self, cite_doc_id: str | None = None) -> None:
        self.cite_doc_id = cite_doc_id

    def __call__(self, sandbox: PiSandboxPolicy):
        cite_doc_id = self.cite_doc_id

        class _Client:
            async def start(self, provider: str, model: str) -> None:
                sandbox.staging_dir.mkdir(parents=True, exist_ok=True)

            async def prompt(self, text: str) -> AsyncIterator[PiRpcEvent]:
                yield PiRpcEvent(type="delta", payload={"delta": "pi-ok"})
                if "staging" in text.lower():
                    cite_tag = f"[[{cite_doc_id}@v1#p01]]" if cite_doc_id else ""
                    if not text.startswith("Re-export"):
                        fm = {
                            "work_type": "ppt",
                            "status": "draft",
                            "title": "API测试演讲",
                            "citations": [f"{cite_doc_id}@v1#p01"] if cite_doc_id else [],
                        }
                        body = f"## P01 · 核心判断\n依据 {cite_tag}\n\n> 讲稿：开场。\n"
                        (sandbox.staging_dir / "source.md").write_text(dump_markdown(fm, body), encoding="utf-8")
                    (sandbox.staging_dir / "speaker_notes.md").write_text("## P01\n开场。\n", encoding="utf-8")
                    prs = Presentation()
                    slide = prs.slides.add_slide(prs.slide_layouts[0])
                    slide.shapes.title.text = "API测试演讲"
                    prs.save(str(sandbox.staging_dir / "deck.pptx"))
                yield PiRpcEvent(type="response", payload={"success": True})

            async def close(self) -> None:
                pass

        return _Client()


def create_test_app(tmp_path: Path, pi_factory: Any | None = None, static_dir: Path | None = None):
    cfg = DorakuConfig(
        vault_dir=tmp_path / "vault",
        runtime_dir=tmp_path / "rt",
        owner_names=["方汉"],
    )
    return create_app(
        cfg,
        pi_factory=pi_factory or _FakeApiPiFactory(),
        static_dir=static_dir,
        enable_scheduler_loop=False,
    )


def test_api_requires_bearer_token_and_exposes_core_contracts(tmp_path: Path):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text(
        '<!doctype html><html><head><meta name="doraku-token" content=""></head><body>App</body></html>',
        encoding="utf-8",
    )
    app = create_test_app(tmp_path, static_dir=static_dir)
    with TestClient(app) as client:
        assert client.get("/api/v1/feed/today").status_code == 401
        token_path = tmp_path / "rt/state/session.token"
        assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
        token = token_path.read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}

        # Health endpoint & SPA token injection
        assert client.get("/api/v1/health").json()["status"] == "ok"
        assert client.get("/api/v1/health", headers=headers).json()["status"] == "ok"
        html = client.get("/").text
        assert f'content="{token}"' in html

        # Plugins & M2 real bookmark plugins
        plugins = client.get("/api/v1/plugins", headers=headers).json()
        assert any(p["id"] == "zhihu" and p["stage"] == "M2" and p["status"] in {"auth_required", "ready"} for p in plugins)
        diag = client.post("/api/v1/plugins/zhihu/diagnose", headers=headers).json()
        assert diag["status"] in {"auth_required", "ready"}

        # M3 Widget card contracts
        cards = client.get("/api/v1/widgets/cards", headers=headers).json()
        assert {c["card_id"] for c in cards} == {"today_reading", "pending_proposals"}
        card_one = client.get("/api/v1/widgets/cards/today_reading", headers=headers).json()
        assert card_one["card_id"] == "today_reading" and "deep_link" in card_one


def test_api_upload_opml_rating_wiki_proposals_works_and_logs(tmp_path: Path):
    factory = _FakeApiPiFactory()
    app = create_test_app(tmp_path, pi_factory=factory)
    with TestClient(app) as client:
        token = (tmp_path / "rt/state/session.token").read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}"}

        # Upload personal/regular markdown file
        up = client.post(
            "/api/v1/onboarding/upload",
            headers=headers,
            files={"file": ("note.md", "AI短剧配音实测数据与返工成本分析。".encode("utf-8"), "text/markdown")},
            data={"source_type": "upload", "is_self": "false"},
        )
        assert up.status_code == 200
        doc_id = up.json()["doc_id"]
        factory.cite_doc_id = doc_id

        # Import OPML
        opml_xml = '<?xml version="1.0"?><opml version="2.0"><body><outline text="Feed1" xmlUrl="https://ex.com/rss"/></body></opml>'
        opml_res = client.post(
            "/api/v1/onboarding/opml",
            headers=headers,
            files={"file": ("rss.opml", opml_xml.encode("utf-8"), "text/xml")},
        )
        assert opml_res.status_code == 200 and opml_res.json()["added"] == 1

        # Rating & Stance decoupled
        r_resp = client.patch(f"/api/v1/documents/{doc_id}/rating", headers=headers, json={"score": 5})
        assert r_resp.status_code == 200 and r_resp.json()["display_score"] == 5
        s_resp = client.patch(f"/api/v1/documents/{doc_id}/stance", headers=headers, json={"stance": "disagree"})
        assert s_resp.status_code == 200 and s_resp.json()["stance"] == "disagree" and s_resp.json()["display_score"] == 5

        # Document detail & search & wiki
        doc_detail = client.get(f"/api/v1/documents/{doc_id}", headers=headers).json()
        assert doc_detail["id"] == doc_id and len(doc_detail["blocks"]) >= 1
        hits = client.get("/api/v1/search?q=配音实测", headers=headers).json()
        assert len(hits) >= 1

        put_wiki = client.put(
            "/api/v1/wiki/page",
            headers=headers,
            json={"path": "wiki/me/focus.md", "title": "我的关注", "body": "# 我的关注\n\n- AI短剧\n"},
        )
        assert put_wiki.status_code == 200
        got_wiki = client.get("/api/v1/wiki/page?path=wiki/me/focus.md", headers=headers).json()
        assert "AI短剧" in got_wiki["body"]
        assert isinstance(client.get("/api/v1/wiki/tree", headers=headers).json(), list)

        # Proposal creation from selection + approve -> viewpoint history
        prop = client.post(
            "/api/v1/proposals",
            headers=headers,
            json={"text": "以每分钟验收成片总成本评估AI配音", "source_id": doc_id},
        ).json()
        assert prop["status"] == "pending"
        approved = client.post(
            f"/api/v1/proposals/{prop['id']}/action",
            headers=headers,
            json={"action": "approve"},
        ).json()
        assert approved["status"] == "approved"
        vp_id = approved["target_id"]
        hist = client.get(f"/api/v1/viewpoints/{vp_id}/history", headers=headers).json()
        assert len(hist["versions"]) == 1

        # Chat session & SSE message
        sess = client.post("/api/v1/chat/sessions", headers=headers, json={"title": "研讨", "context_refs": []}).json()
        msg_resp = client.post(
            f"/api/v1/chat/sessions/{sess['id']}/messages",
            headers=headers,
            json={"text": "总结要点"},
        )
        assert msg_resp.status_code == 200 and "pi-ok" in msg_resp.text

        # Skills + Work generation SSE + Edit source + Re-export PPTX + Download PPTX
        skills = client.get("/api/v1/skills", headers=headers).json()
        assert any(s["name"] == "speech-ppt" for s in skills)
        gen_resp = client.post(
            "/api/v1/works/generate",
            headers=headers,
            json={
                "work_type": "ppt",
                "skill_name": "speech-ppt",
                "topic": "API测试演讲",
                "audience": "投资人",
                "duration_min": 10,
                "viewpoint_refs": [{"id": vp_id, "version": 1}],
            },
        )
        assert gen_resp.status_code == 200
        done_lines = [line[6:] for line in gen_resp.text.splitlines() if line.startswith("data: ")]
        done_payload = json.loads(done_lines[-1])
        assert done_payload["type"] == "done", done_payload
        work_id = done_payload["work_id"]

        reexp = client.post(f"/api/v1/works/{work_id}/export-pptx", headers=headers, json={"instructions": "微调配色"})
        assert reexp.status_code == 200 and '"type": "done"' in reexp.text

        dl = client.get(f"/api/v1/works/{work_id}/download/pptx", headers=headers)
        assert dl.status_code == 200 and len(dl.content) > 100

        # Logs query & debug-modules toggle
        dbg = client.patch("/api/v1/logs/debug-modules", headers=headers, json={"modules": ["ingest.rss"]})
        assert dbg.status_code == 200
        logs = client.get("/api/v1/logs?limit=20", headers=headers).json()
        assert isinstance(logs, list)
