import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest

from trader import intraday as market
from trader import robinhood_mcp as mcp
from trader.models import dec
from trader.robinhood import RobinhoodResearch

AT = datetime(2026, 10, 21, 10, 30, tzinfo=market.NY)
NIGHT = {
    "day": "2026-10-20",
    "ranked": {
        market.DEAL: [
            {
                "symbol": "CASH",
                "offer": "22",
                "form": "DEFM14A",
                "filed": "2026-10-15",
                "url": "https://www.sec.gov/",
            }
        ]
    },
}


def result(tool, args):
    if tool == "preview_scan":
        columns = {
            "Symbol": "TEST",
            "Last": "20",
            "Volume": "100000",
            "Market cap": "2e9",
            "% Change": "-.04",
            "P/E": "7",
            "PEG": "1.0",
            "Net profit margin": ".20",
            "RSI": "29",
            "Relative volume": "2.5",
        }
        data = {
            "result": {
                "results": [{"ticker": "TEST", "instrument_type": "EQUITY", "columns": columns}],
                "total_items": 230,
            }
        }
    elif tool == "get_earnings_calendar":
        data = {
            "results": [
                {"symbol": "EPS", "eps": {"actual": "1.2", "estimate": "1"}, "report": {"date": "2026-10-20"}}
            ]
        }
    else:
        assert tool == "get_equity_quotes"
        data = {
            "results": [
                {
                    "symbol": s,
                    "quote": {
                        "symbol": s,
                        "last_trade_price": "20",
                        "adjusted_previous_close": "18",
                        "has_traded": True,
                        "state": "active",
                        "venue_last_trade_time": AT + timedelta(seconds=7),
                    },
                }
                for s in args["symbols"]
            ]
        }
    source = {
        "id": tool,
        "retrieved_at": AT + timedelta(seconds=8),
        "content": {"response": {"structuredContent": {"data": data}}},
    }
    return {"state": "received", "sources": [source]}


def test_six_signals_and_second_pass_changes():
    report = market.collect(result, NIGHT, AT)
    assert len(report["sources"]) == len(report["groups"]) == 6
    assert all(report["groups"].values())
    text = market.brief(report)
    assert "10.00% gross" in text and "EPS 1.20" in text and "2.5×" in text
    assert "1/230" in text and not report["gaps"]
    assert not market.brief(report, report)
    prior = market.collect(result, NIGHT, AT)
    prior["groups"]["Value"][0]["price"] = dec("19")
    assert "P/E" in market.brief(report, prior) and "PEG" not in market.brief(report, prior)


def test_missing_quotes_stale_events_and_errors():
    report = market.collect(result, NIGHT, AT + timedelta(minutes=20))
    assert report["gaps"] and not report["groups"][market.SPREAD] and not report["groups"][market.EARNINGS]
    assert not market.surprises(
        [{"symbol": "ABC", "report": {"date": "2026-10-20"}, "eps": {"estimate": 0, "actual": 100}}],
        AT.date(),
    )
    report = market.collect(lambda *_: {"state": "unavailable"}, NIGHT, AT + timedelta(days=8))
    assert not any(report["groups"].values())
    assert "Partial coverage" in market.brief(report)
    assert not market.brief(report, report)


def test_research_and_scanner_are_isolated(env):
    service, _, _ = env
    cfg = service.cfg
    adapter = RobinhoodResearch(cfg, service.store, intraday=True)
    with pytest.raises(ValueError):
        adapter.market("2026-10-21-am", "preview_scan", {})
    cfg.robinhood_intraday = True
    for name in ("place_order", "get_accounts", "create_scan", "get_financials"):
        with pytest.raises(ValueError):
            adapter.market("2026-10-21-am", name, {})
    with pytest.raises(ValueError):
        adapter.fetch("ACME", "get_financials", {})
    with pytest.raises(ValueError):
        adapter.market("bad", "preview_scan", {})
    assert adapter.client.allowed == mcp.MARKET_TOOLS
    assert "preview_scan" not in mcp.TOOLS


def test_window_calendar_pause_and_duplicate_guard(env, monkeypatch):
    service, broker, _ = env
    service.cfg.robinhood_intraday = True
    monkeypatch.setattr(market, "now", lambda: AT)
    monkeypatch.setattr(broker, "clock", lambda: pytest.fail("must not call Alpaca"))
    assert not market.session(AT + timedelta(hours=1))
    assert not market.session(AT.replace(month=12, day=25))
    assert market.session(AT.replace(month=12, day=24))
    assert not market.session(AT.replace(month=12, day=24, hour=14))
    assert market.session(AT.replace(hour=14)).endswith("-pm")
    service.store.put("reconciliation", {"ok": False})
    service.store.put("loss_limit", {"daily": {"valid": False}})
    calls = []

    def fetch(slot, tool, args):
        calls.append(slot)
        return result(tool, args)

    adapter = SimpleNamespace(market=fetch)
    service.store.put("market_discovery", NIGHT)
    assert "6 responses" in market.run(service, adapter)
    assert market.run(service, adapter) == "already scanned"
    assert calls == ["2026-10-21-am"] * 6
    service.kill_path.touch()
    assert market.run(service, adapter) == "disabled"
    assert not broker.submits


def test_intraday_alert_only_once(env, monkeypatch):
    service, _, _ = env
    store = service.store
    monkeypatch.setattr(market, "now", lambda: AT)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fixture")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    sent = []

    def post(url, **kw):
        sent.append(kw["json"]["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("trader.notifications.httpx.post", post)
    store.put("telegram_enabled", {"at": AT})
    store.put("intraday_alert", {"at": AT, "slot": "test", "message": "research"})
    market.notify_intraday(store)
    market.notify_intraday(store)
    assert sent == ["research"]


def test_catalog_refresh_never_replays_tool(monkeypatch, tmp_path):
    client = mcp.RobinhoodClient(tmp_path / "auth", intraday=True)
    attempts = []

    async def exchange(name, args):
        attempts.append(name)
        client.transport = SimpleNamespace(expired=True)
        if len(attempts) != 2:
            raise mcp.RobinhoodUnavailable()
        return {}

    async def renew(tokens):
        assert len(attempts) == 1

    monkeypatch.setattr(client, "exchange", exchange)
    monkeypatch.setattr(mcp, "renew", renew)
    assert asyncio.run(client.authenticated(None, None)) == {}
    with pytest.raises(mcp.RobinhoodUnavailable):
        asyncio.run(client.authenticated("preview_scan", {}))
    assert attempts == [None, None, "preview_scan"]


def test_scanner_ledger_reserves_each_slot_once(env):
    service, _, _ = env
    cfg = service.cfg
    cfg.robinhood_intraday = True
    cfg.robinhood_daily_calls = 2
    calls = []

    def invoke(name=None, args=None):
        if name is None:
            return {"preview_scan": {"type": "object"}}
        calls.append(name)
        return result(name, args)["sources"][0]["content"]

    adapter = RobinhoodResearch(cfg, service.store, SimpleNamespace(run=invoke), intraday=True)
    args = {"filters": market.screens()["Value"]}
    for suffix in ("am", "pm"):
        slot = "2026-10-21-" + suffix
        assert not adapter.market(slot, "preview_scan", args)["cached"]
        assert adapter.market(slot, "preview_scan", args)["cached"]
    assert adapter.market(slot, "preview_scan", {})["reason"] == "daily request ceiling"
    assert len(calls) == 2


def test_scanner_wire_blocks_account_access():
    async def test():
        transport = mcp.ResearchTransport(
            httpx.MockTransport(lambda r: pytest.fail("unexpected request")), intraday=True
        )
        async with httpx.AsyncClient(transport=transport) as client:
            for name in (
                "place_order",
                "get_accounts",
                "create_scan",
                "update_scan_filters",
                "get_financials",
            ):
                with pytest.raises(mcp.RobinhoodUnavailable):
                    await client.post(mcp.ENDPOINT, json={"method": "tools/call", "params": {"name": name}})

    asyncio.run(test())
