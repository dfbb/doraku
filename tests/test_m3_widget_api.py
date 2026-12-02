from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from doraku.api.app import create_app
from doraku.config import DorakuConfig, local_today
from doraku.ingest.dedup import ingest_document
from doraku.storage.markdown import new_id


def test_widget_cards_limit_rich_fields_and_enable_toggle(tmp_path: Path):
    cfg = DorakuConfig(vault_dir=tmp_path / "vault", runtime_dir=tmp_path / "rt")
    app = create_app(cfg, enable_scheduler_loop=False, acquire_lock=False)

    with TestClient(app) as client:
        c = app.state.container
        headers = {"Authorization": f"Bearer {c.session_token}"}
        today = local_today(cfg.timezone).isoformat()

        # Seed 3 recommendations and 2 pending proposals
        doc_ids: list[str] = []
        for idx in range(1, 4):
            ing = ingest_document(
                c.coord,
                title=f"Widget Article {idx}",
                body=f"# Widget Article {idx}\n\nDetailed findings #{idx}.\n",
                source_type="web",
                channel="rss",
                origin_ref=f"https://example.com/w/{idx}",
                published_at="2026-12-01",
                canonical_url=f"https://example.com/w/{idx}",
            )
            doc_ids.append(ing.doc_id)
            with c.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO daily_recommendations(rec_date, doc_id, rank_order, score, reason, created_at)
                    VALUES (?, ?, ?, ?, ?, '2026-12-02T00:00:00Z')
                    """,
                    (today, ing.doc_id, idx, 0.9 - idx * 0.1, f"Reason {idx}"),
                )

        for idx in range(1, 3):
            pid = new_id("prop_")
            with c.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO proposals(
                        id, title, proposal_type, status, target_id, old_statement, proposed_statement,
                        evidence_refs_json, applied_methods_json, model_inference_steps, strongest_counter,
                        scope_conditions, verification_plan, rel_path, created_at, updated_at
                    ) VALUES (?, ?, 'revise_viewpoint', 'pending', 'vp_1', ?, ?, '[]', '[]', '', '', '', '', ?, '2026-12-02', '2026-12-02')
                    """,
                    (
                        pid,
                        f"Proposal {idx}",
                        f"Old claim {idx}",
                        f"Revised claim {idx}",
                        f"wiki/proposals/{pid}.md",
                    ),
                )

        # Diagnose widget plugin -> ready (no longer planned_m3)
        diag = client.post("/api/v1/plugins/today_reading/diagnose", headers=headers)
        assert diag.status_code == 200
        assert diag.json()["status"] == "ready"

        # limit=2 returns max 2 items with rich fields
        cards = client.get("/api/v1/widgets/cards?limit=2", headers=headers).json()
        assert len(cards) == 2
        reading = next(x for x in cards if x["card_id"] == "today_reading")
        assert len(reading["items"]) == 2
        assert reading["badge_count"] == 3
        assert reading["items"][0]["subtitle"] == "Reason 1"
        assert reading["items"][0]["published_at"] == "2026-12-01"
        assert reading["items"][0]["deep_link"].endswith(f"/reading?doc={doc_ids[0]}")

        proposals_card = next(x for x in cards if x["card_id"] == "pending_proposals")
        assert proposals_card["badge_count"] == 2
        assert proposals_card["items"][0]["subtitle"].startswith("Revised claim")
        assert proposals_card["items"][0]["old_statement"].startswith("Old claim")

        # Disable pending_proposals -> omitted by default, visible with include_disabled=true
        assert client.patch("/api/v1/plugins/pending_proposals", headers=headers, json={"enabled": False}).status_code == 200
        active_cards = client.get("/api/v1/widgets/cards", headers=headers).json()
        assert [x["card_id"] for x in active_cards] == ["today_reading"]
        all_cards = client.get("/api/v1/widgets/cards?include_disabled=true", headers=headers).json()
        assert {x["card_id"] for x in all_cards} == {"today_reading", "pending_proposals"}
