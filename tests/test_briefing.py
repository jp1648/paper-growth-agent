from datetime import datetime

import httpx
import pytest

from trader import briefing as b
from trader.config import ResearchModel
from trader.intraday import NY, session
from trader.models import dec
from trader.spending import spending_status


@pytest.fixture
def setup(env, monkeypatch):
    service, _, _ = env
    service.broker = service.data = None
    cfg, store = service.cfg, service.store
    cfg.robinhood_intraday = True
    cfg.role_models["catalysts"] = ResearchModel(
        model="gpt-6.1-terra",
        input_cost_per_million=1,
        cache_write_cost_per_million="1.25",
        output_cost_per_million=5,
    )
    cfg.research_daily_cost_usd = dec(2)
    cfg.research_max_cost_usd = dec(1)
    monkeypatch.setattr(b, "now", lambda: datetime(2026, 10, 21, 11, tzinfo=NY))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr("trader.paper_dispatch.funding_gate", lambda *a: None)
    store.put("confirmed", {"evidence_sha256": "a" * 64}, "research_funding", scope="global")
    store.put(
        "2026-10-21-am",
        {"at": b.now(), "groups": {"Value": [{"symbol": "ACME", "price": 12, "why": "P/E 7"}]}},
        "intraday_screen",
    )
    monkeypatch.setattr(b, "issuer", lambda *a: {"name": "Acme", "filings": []})
    return service


def test_independent_once(setup, monkeypatch):
    calls = []

    def send(url, json, **kwargs):
        calls.append(json)
        assert json["max_tool_calls"] == 1 and json["store"] is False
        assert spending_status(setup.store, dec(2))["unresolved_runs"] == 1
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={
                "model": json["model"],
                "status": "completed",
                "usage": {"input_tokens": 1000, "output_tokens": 100},
                "output": [
                    {"type": "web_search_call", "status": "completed"},
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "Material event",
                                "annotations": [{"type": "url_citation", "url": "https://example.org/news"}],
                            }
                        ],
                    },
                ],
            },
        )

    monkeypatch.setattr(httpx, "post", send)
    for _ in range(2):
        assert b.evening(setup) == "research brief recorded"
    assert len(calls) == 1
    assert (
        "https://example.org/news"
        in setup.store.get("research-brief-2026-10-21", "research_brief")["message"]
    )
    assert spending_status(setup.store, dec(2))["charged_or_reserved_usd"] == dec("0.01175")


@pytest.mark.parametrize("reason", ["funding", "timeout", "budget", "pause", "study", "stale"])
def test_guards(setup, monkeypatch, reason):
    calls = []

    def fail(*a, **kw):
        calls.append(True)
        raise httpx.ReadTimeout("no response")

    monkeypatch.setattr(httpx, "post", fail)
    if reason == "funding":
        monkeypatch.setattr("trader.paper_dispatch.funding_gate", lambda *a: "no credit")
    elif reason == "pause":
        setup.kill_path.touch()
    elif reason == "study":
        setup.store.put("active", {"id": "study"}, "paper_study")
    elif reason == "budget":
        setup.cfg.research_daily_cost_usd = dec(".02")
    elif reason == "stale":
        monkeypatch.setattr(b, "now", lambda: datetime(2026, 10, 22, 19, tzinfo=NY))
    for _ in range(2):
        b.evening(setup)
    assert len(calls) == int(reason == "timeout")
    record = setup.store.get("research-brief-2026-10-21", "research_brief")
    if reason in {"study", "pause", "stale"}:
        assert record is None
    else:
        assert "No cited" in record["message"]
    assert spending_status(setup.store, dec(2))["charged_or_reserved_usd"] == int(reason == "timeout")


def test_session():
    assert session(datetime(2026, 12, 24, 10, 30, tzinfo=NY))
    assert not session(datetime(2026, 12, 24, 14, 30, tzinfo=NY))
    assert not session(datetime(2026, 12, 25, 10, 30, tzinfo=NY))
