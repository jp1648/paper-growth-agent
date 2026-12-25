from datetime import date, timedelta

import httpx
import pytest
from test_graph_reporting import FixtureTeam
from test_sec_facts import provider

from trader import discovery as scan
from trader import models
from trader.models import dec
from trader.research import build_graph
from trader.research_manifest import prepare_manifest
from trader.runner import Runner


def report():
    return {
        "day": str(models.now().date()),
        "at": models.now().isoformat(),
        "assets": 12000,
        "matched": 5100,
        "liquid": 2600,
        "annual": 2100,
        "ranked": {s: [] for s in scan.STRATEGIES}
        | {
            scan.DEAL: [
                {
                    "symbol": "NEW",
                    "cik": 1,
                    "price": "20",
                    "offer": "21",
                    "score": ".05",
                    "strategy": scan.DEAL,
                    "filed": "2026-10-05",
                    "form": "DEFM14A",
                    "url": "https://www.sec.gov/",
                }
            ]
        },
        "misses": ["filing text"],
    }


def test_universe_rejects_unmatched_ambiguous_non_common_and_otc():
    common = {
        "class": "us_equity",
        "name": "Example Common Stock",
        "tradable": True,
        "status": "active",
        "exchange": "NASDAQ",
    }
    assets = [common | {"symbol": symbol} for symbol in ("AA", "BB", "CC", "DD", "EE", "FF", "GG")]
    assets[1]["exchange"] = "OTC"
    assets[2]["name"] = "Example ETF"
    assets[3]["name"] = "Example Preferred Stock"
    assets[4]["tradable"] = False
    tickers = [[1, "Test", r["symbol"], "Nasdaq"] for r in assets[:-1]] + [[2, "Test", "FF", "Nasdaq"]]
    assert scan.listings(assets, tickers) == {"AA": 1}


def test_prices_filter_stale_thin_and_missing_batches(monkeypatch):
    monkeypatch.setattr(scan.time, "sleep", lambda n: None)

    class Data:
        def get(self, path, params):
            assert params["feed"] == "sip"
            if params["symbols"] == "ZZZ":
                raise httpx.ReadTimeout("test")
            bar = {"t": "2026-10-20T04:00:00Z", "c": 10, "v": 200000}
            return {"bars": {"A": [bar], "B": [bar | {"v": 1}], "C": [bar | {"t": "2026-10-19T04:00:00Z"}]}}

    misses = []
    assert scan.prices(
        Data(), ["A", "B", "C"] + [f"D{i}" for i in range(147)] + ["ZZZ"], date(2026, 10, 20), misses
    ) == {"A": 10}
    assert misses == ["price batch"]


def test_financial_requires_positive_fcf_and_matching_filing():
    day = date(2026, 10, 21)
    row = {"price": dec(10)}
    facts = {
        k: (dec(v) * 1_000_000, "filing") for k, v in zip(scan.FACTS, [100, 120, 20, 600, 100], strict=True)
    }
    periods = {
        (date(2025, 12, 31), date(2025, 1, 1)): facts,
        (date(2024, 12, 31), date(2024, 1, 1)): {"sales": (dec(500_000_000), "old")},
    }
    matches = scan.financial(row, periods, day)
    assert {m["strategy"] for m in matches} == {scan.VALUE, scan.GROWTH, scan.QUALITY}
    assert matches[0]["score"] == dec(".10")
    assert not scan.financial(row, periods, day + timedelta(days=365))
    facts["capex"] = (dec(20_000_000), "other")
    assert not scan.financial(row, periods, day)
    facts["capex"] = (dec(150_000_000), "filing")
    assert not scan.financial(row, periods, day)
    del facts["capex"]
    assert not scan.financial(row, periods, day)


def test_cash_offer_rejects_ambiguous_terms():
    text = "Merger consideration means the right to receive $20.35 per share in cash."
    assert scan.cash_offer(text) == dec("20.35")
    for risk in [
        "exchange ratio",
        "contingent value right",
        "$35 in cash per share",
        "merger agreement was terminated",
    ]:
        assert scan.cash_offer(text + " " + risk) is None
    assert scan.cash_offer("The dividend was $2.00 per share in cash") is None


def test_discovery_scope_is_pinned_and_research_only(env, tmp_path, monkeypatch, decision):
    service, broker, _ = env
    cfg, store = service.cfg, service.store
    cfg.market_discovery = True
    store.put("market_discovery", report())
    assert not cfg.research_security("NEW")
    pick = scan.choose(store, cfg, "session", models.now())
    assert pick["symbol"] == "NEW" and "NEW" not in cfg.research_universe
    assert provider(env, monkeypatch).fetch("NEW")["sources"][0]["content"]["cik"] == "0000000001"
    context = {
        "symbol": "NEW",
        "current_timestamp": models.now().isoformat(),
        "run_key": "session:NEW",
        "discovery": pick,
        "portfolio": {},
        "research_only": True,
    }
    prepare_manifest(tmp_path / "root", cfg, store.scope, context)
    with pytest.raises(ValueError, match="Research-only"):
        prepare_manifest(tmp_path / "root", cfg, store.scope, context | {"discovery": pick | {"cik": 9}})
    decision.symbol = "NEW"
    graph = build_graph(service, FixtureTeam(decision))
    result = graph.invoke({"symbol": "NEW", "run_key": "outside", "research_only": False})
    assert result["execution"]["status"] == "research_only"
    assert broker.submits == 0 and not store.items("intent")
    cfg.market_discovery = False
    assert cfg.research_security("NEW") is None


def test_ranked_pick_enters_preopen_only_once_and_respects_limits(env):
    service, broker, _ = env
    cfg, store = service.cfg, service.store
    cfg.market_discovery = True
    store.put("market_discovery", report())

    class Capture:
        def __init__(self):
            self.calls = []

        def invoke(self, payload):
            self.calls.append(payload)
            return {
                "decision": {"action": "WATCH", "confidence": "0"},
                "execution": {"status": "research_only"},
            }

    graph = Capture()
    runner = Runner(service, graph)
    runner.research_batch("session", "preopen")
    runner.research_batch("session", "preopen")
    runner.research_batch("other", "intraday")
    assert graph.calls[0]["symbol"] == "NEW" and graph.calls[0]["research_only"]
    assert sum(p["symbol"] == "NEW" for p in graph.calls) == 1
    assert not scan.choose(store, cfg, "tomorrow", models.now() + timedelta(days=1))
    assert not scan.choose(store, cfg, "stale", models.now() + timedelta(days=6))
    assert broker.submits == 0


def test_discovery_alert_idempotent_and_qualified(env, monkeypatch):
    monkeypatch.setattr(scan, "now", models.now)
    service, _, _ = env
    store = service.store
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:fixture")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
    store.put("telegram_enabled", {"at": models.now()})
    store.put("market_discovery", report())
    sent = []

    def post(url, **kwargs):
        sent.append(kwargs["json"]["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    monkeypatch.setattr("trader.notifications.httpx.post", post)
    scan.notify_discovery(store)
    scan.notify_discovery(store)
    [message] = sent
    assert "5.00% gross" in message and "Partial data" in message and "break risk" in message


def test_deal_spread_uses_target_identity_and_suppresses_amended_terms(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(scan.time, "sleep", lambda n: None)
    form = "SC 14D9"

    def search(url, params, **kwargs):
        hits = (
            [
                {
                    "_id": "0001234567-26-000001:offer.htm",
                    "_source": {"form": form, "file_date": "2026-10-01", "ciks": ["0000000001"]},
                }
            ]
            if params["forms"] == "SC 14D9"
            else []
        )
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"hits": {"hits": hits, "total": {"value": len(hits)}}},
        )

    def request(url):
        assert url == "https://www.sec.gov/Archives/edgar/data/1/000123456726000001/offer.htm"
        return httpx.Response(200, text="<p>Tender offer of $11.00 per share in cash</p>")

    sec = SimpleNamespace(
        request=request, client=SimpleNamespace(get=search), cfg=SimpleNamespace(sec_user_agent="test")
    )
    rows = [{"symbol": "ONE", "cik": 1, "price": dec(10)}, {"symbol": "TWO", "cik": 2, "price": dec(6)}]
    [item] = scan.deals(sec, rows, date(2026, 10, 21), [])
    assert item["symbol"] == "ONE" and item["strategy"] == scan.DEAL and item["score"] == dec(".1")
    form = "SC 14D9/A"
    [item] = scan.deals(sec, rows, date(2026, 10, 21), [])
    assert item["strategy"] == scan.SPECIAL and "offer" not in item


def test_rank_filters_financials_and_rechecks_ticker():
    from types import SimpleNamespace

    def request(url):
        cik = int(url.split("CIK")[1].split(".")[0])
        return httpx.Response(
            200, json={"cik": cik, "tickers": ["CO" + str(cik)], "sic": 6011 if cik == 3 else 3523}
        )

    rows = [
        {"symbol": s, "cik": i, "strategy": scan.VALUE, "score": i}
        for i, s in enumerate(["CO1", "CO2", "CO3", "OLD"], 1)
    ]
    ranked = scan.rank(rows, SimpleNamespace(request=request), [])
    assert [r["symbol"] for r in ranked[scan.VALUE]] == ["CO2", "CO1"]
