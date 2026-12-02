from __future__ import annotations

from pathlib import Path
from typing import Any

from doraku.widget.builtin_plugins import PendingProposalsWidgetPlugin, TodayReadingWidgetPlugin
from doraku.widget.discovery import discover_widget_plugins
from doraku.widget.plugin import WidgetCardSnapshot


class _StubClient:
    base_url = "http://127.0.0.1:7788"

    def get_json(self, path: str) -> Any:
        if path.startswith("/api/v1/widgets/cards/today_reading"):
            return {
                "card_id": "today_reading",
                "title": "今日推荐阅读",
                "badge_count": 3,
                "updated_at": "2026-12-02T08:00:00Z",
                "deep_link": "http://127.0.0.1:7788/reading",
                "items": [
                    {
                        "id": f"doc_{i}",
                        "title": f"Paper {i}",
                        "subtitle": f"Reason {i}",
                        "score": 5 - i % 2,
                        "deep_link": f"http://127.0.0.1:7788/reading?doc=doc_{i}",
                    }
                    for i in range(1, 4)
                ],
            }
        if path.startswith("/api/v1/widgets/cards/pending_proposals"):
            return {
                "card_id": "pending_proposals",
                "title": "待审观点提案",
                "badge_count": 2,
                "updated_at": "2026-12-02T08:00:00Z",
                "deep_link": "http://127.0.0.1:7788/wiki?tab=proposals",
                "items": [
                    {
                        "id": "prop_1",
                        "title": "配音成本口径",
                        "subtitle": "按成片验收分钟成本评估",
                        "old_statement": "降低50%",
                        "deep_link": "http://127.0.0.1:7788/wiki?proposal=prop_1",
                    }
                ],
            }
        if path.startswith("/api/v1/predictions/due"):
            return [
                {
                    "id": "pred_1",
                    "title": "开源推理价格预测",
                    "statement": "成本跌破0.1美元",
                    "deadline": "2026-12-01",
                    "confidence": 0.75,
                }
            ]
        raise RuntimeError(f"Unexpected path: {path}")


def test_builtin_widget_plugins_fetch_and_serialize():
    client = _StubClient()
    reading = TodayReadingWidgetPlugin()
    assert reading.manifest.plugin_id == "today_reading"
    assert reading.manifest.version
    assert "/api/v1/widgets/cards/today_reading" in reading.manifest.required_endpoints
    assert reading.manifest.refresh_interval_sec > 0
    assert reading.manifest.click_target == "/reading"

    snap = reading.fetch_card(client, max_items=2)
    assert len(snap.items) == 2
    assert snap.badge_count == 3
    restored = WidgetCardSnapshot.from_dict(snap.to_dict())
    assert restored == snap

    proposals = PendingProposalsWidgetPlugin()
    psnap = proposals.fetch_card(client, max_items=5)
    assert psnap.card_id == "pending_proposals"
    assert psnap.badge_count == 2
    assert psnap.items[0].deep_link.endswith("/wiki?proposal=prop_1")


def test_discovery_loads_example_third_party_plugin():
    examples_dir = Path(__file__).resolve().parents[1] / "examples" / "widget_plugins"
    result = discover_widget_plugins(plugins_dir=examples_dir, include_entry_points=False)
    assert not result.errors
    assert {"today_reading", "pending_proposals", "due_predictions"}.issubset(result.plugins.keys())
    due_plugin = result.plugins["due_predictions"]
    assert due_plugin.manifest.required_endpoints == ("/api/v1/predictions/due",)
    snap = due_plugin.fetch_card(_StubClient(), max_items=5)
    assert snap.card_id == "due_predictions"
    assert snap.badge_count == 1
    assert snap.items[0].title == "开源推理价格预测"
    assert snap.items[0].deep_link.startswith("http://127.0.0.1:7788/reading")


def test_discovery_isolates_broken_third_party_plugin(tmp_path: Path):
    (tmp_path / "bad_plugin.py").write_text("raise RuntimeError('broken third party plugin')\n", encoding="utf-8")
    (tmp_path / "good_plugin.py").write_text(
        "from doraku.widget.plugin import WidgetCardItem, WidgetCardSnapshot, WidgetPluginManifest\n"
        "class GoodPlugin:\n"
        "    manifest = WidgetPluginManifest(plugin_id='good_custom', name='Good Custom', version='0.1.0', required_endpoints=('/api/v1/health',), refresh_interval_sec=60, default_max_items=3, click_target='/reading')\n"
        "    def fetch_card(self, client, *, max_items=3):\n"
        "        return WidgetCardSnapshot(card_id='good_custom', title='Good Custom', badge_count=1, items=[WidgetCardItem(id='1', title='OK', subtitle='sub', deep_link=client.base_url + '/reading')], updated_at='2026-12-02T00:00:00Z', deep_link=client.base_url + '/reading', plugin_version='0.1.0')\n"
        "PLUGIN = GoodPlugin()\n",
        encoding="utf-8",
    )
    res = discover_widget_plugins(plugins_dir=tmp_path, include_entry_points=False)
    assert {"today_reading", "pending_proposals", "good_custom"}.issubset(res.plugins.keys())
    assert len(res.errors) == 1
    assert "bad_plugin.py" in res.errors[0]["source"]
