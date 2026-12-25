"""Overnight research plans the next session; the plan is carried out after the open."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from test_graph_reporting import FixtureTeam

from trader.config import Security, Settings
from trader.models import dec
from trader.paper_dispatch import fingerprint
from trader.research import build_graph
from trader.runner import Runner

NEW_YORK = ZoneInfo("America/New_York")
MODULES = ("models", "service", "alpaca", "research", "reports", "runner", "spending")


@pytest.fixture
def overnight(env, decision, monkeypatch):
    service, broker, data = env
    service.cfg.overnight_research_hour = 22
    service.cfg.universe = {"ACME": service.cfg.universe["ACME"]}
    model = FixtureTeam(decision)
    runner = Runner(service, build_graph(service, model))

    def at(stamp, is_open=False):
        moment = datetime.fromisoformat(stamp).replace(tzinfo=NEW_YORK)
        for module in MODULES:
            monkeypatch.setattr(f"trader.{module}.now", lambda: moment)
        monkeypatch.setattr("trader.research_team.now", lambda: moment)
        broker.at, broker.open, data.at = moment, is_open, moment
        prior = moment.date() - timedelta(days=1)
        while prior.weekday() >= 5:
            prior -= timedelta(days=1)
        broker.raw_account["balance_asof"] = prior.isoformat()  # The real broker rolls this daily.
        return moment

    return service, broker, data, model, runner, at


def done(service, *slots):
    for slot in slots:
        service.store.put(slot, {"status": "complete"}, "job")


def test_evening_research_is_carried_out_once_at_the_next_open(overnight):
    service, broker, _, model, runner, at = overnight
    done(service, "2026-10-21:postclose")
    at("2026-10-21T21:59")
    runner.tick()
    assert model.calls == 0
    at("2026-10-21T22:01")
    runner.tick()
    assert model.calls == 1 and broker.submits == 0
    assert service.store.get("ACME", "thesis")["run_key"] == "2026-10-22:preopen:ACME"
    for stamp in ("2026-10-21T22:30", "2026-10-22T00:30", "2026-10-22T09:00"):
        at(stamp)
        assert runner.tick() == {"status": "cadence already handled"}
    at("2026-10-22T09:31", is_open=True)
    runner.tick()
    runner.tick()
    assert model.calls == 1 and broker.submits == 1


def test_close_report_comes_before_overnight_research(overnight):
    service, _, _, model, runner, at = overnight
    at("2026-10-21T22:01")
    runner.tick()
    assert model.calls == 0
    assert service.store.get("2026-10-21:postclose", "job")["status"] == "complete"
    runner.tick()
    assert model.calls == 1


def test_run_never_starts_when_it_could_cross_midnight_and_resumes_after(overnight):
    service, _, _, model, runner, at = overnight
    service.cfg.research_max_seconds = 3600
    done(service, "2026-10-21:postclose")
    at("2026-10-21T23:01")
    assert runner.tick() == {"status": "overnight research resumes after midnight"}
    assert model.calls == 0
    at("2026-10-22T00:01")
    runner.tick()
    assert model.calls == 1


def test_spent_daily_allowance_is_tried_again_after_midnight(overnight):
    service, _, _, model, runner, at = overnight
    done(service, "2026-10-21:postclose")
    service.store.put(
        "spent",
        {"day": "2026-10-21", "usd": "20", "status": "settled", "unknown_total": False},
        "research_spend",
        scope="global",
    )
    at("2026-10-21T22:01")
    assert runner.tick()["outcomes"] == [{"symbol": "ACME", "status": "daily model budget exhausted"}]
    assert model.calls == 0 and service.store.get("2026-10-22:preopen", "job") is None
    at("2026-10-22T00:01")
    runner.tick()
    assert model.calls == 1
    assert service.store.get("2026-10-22:preopen", "job")["status"] == "complete"


def test_only_evenings_before_a_session_are_used(overnight):
    service, _, _, model, runner, at = overnight
    done(service, "2026-10-23:postclose")
    for stamp in ("2026-10-23T22:01", "2026-10-24T22:01", "2026-10-25T21:00"):  # Friday to Sunday.
        at(stamp)
        runner.tick()
    assert model.calls == 0
    at("2026-10-25T22:01")
    runner.tick()
    assert service.store.get("ACME", "thesis")["run_key"] == "2026-10-26:preopen:ACME"


def test_friday_review_does_not_also_buy_weekly_research(overnight):
    _, _, _, model, runner, at = overnight
    at("2026-10-23T16:20")
    runner.tick()
    assert model.calls == 0


def test_pause_stops_overnight_research(overnight):
    service, _, _, model, runner, at = overnight
    done(service, "2026-10-21:postclose")
    service.kill("review")
    at("2026-10-21T22:01")
    runner.tick()
    assert model.calls == 0


def planned(overnight):
    service, _, _, _, runner, at = overnight
    done(service, "2026-10-21:postclose")
    at("2026-10-21T22:01")
    runner.tick()
    return at("2026-10-22T09:31", is_open=True)


def test_planned_trade_waits_for_an_acceptable_market_instead_of_being_used_up(overnight):
    service, broker, data, model, runner, at = overnight
    planned(overnight)
    data.bid, data.ask = dec("95"), dec("100")  # Wide opening spread.
    result = runner.tick()
    assert "planned trade waiting" in result["outcomes"][0]["status"]
    assert broker.submits == 0 and not service.store.items("intent")
    at("2026-10-22T09:46", is_open=True)
    data.bid = dec("99.99")
    runner.tick()
    assert broker.submits == 1 and model.calls == 1


@pytest.mark.parametrize(
    "ask,news,reviewed",
    [("101", True, False), ("97.9", True, True), ("97.9", False, False), ("105", False, True)],
)
def test_planned_trade_is_reviewed_only_for_a_real_change(overnight, ask, news, reviewed):
    _service, broker, data, model, runner, _ = overnight
    opened = planned(overnight)
    data.ask, data.bid = dec(ask), dec(ask) - dec("0.01")
    data.news_items = [{"created_at": (opened - timedelta(hours=2)).isoformat()}] if news else []
    runner.tick()
    assert model.calls == (2 if reviewed else 1)
    # A price above the approved limit waits; it is not itself a reason to pay for research.
    assert broker.submits == (0 if dec(ask) > 100 else 1)


def test_order_pays_the_market_price_not_the_approved_maximum(overnight, decision):
    service, _, _data, model, runner, _ = overnight
    model.decision = decision.model_copy(update={"limit_price": dec("110")})
    planned(overnight)
    runner.tick()
    (intent,) = service.store.items("intent")
    assert intent["status"] == "submitted"
    assert (intent["decision"]["limit_price"], intent["approved_limit_price"]) == ("100.25", "110")


def test_settled_stock_is_not_researched_again_until_something_changes(overnight, decision, monkeypatch):
    service, _, _, model, runner, at = overnight
    review = datetime(2026, 11, 20, 10, tzinfo=NEW_YORK)
    model.decision = decision.model_copy(
        update={
            "action": "WATCH",
            "quantity": dec(0),
            "limit_price": dec(0),
            "holding_period_days": 0,
            "next_review": review,
        }
    )
    filings = []
    monkeypatch.setattr(service, "filings_since", lambda symbol, since: filings)
    done(service, "2026-10-21:postclose", "2026-10-22:postclose", "2026-10-23:postclose")
    at("2026-10-21T22:01")
    runner.tick()
    at("2026-10-22T22:01")
    assert runner.tick()["outcomes"] == [{"symbol": "ACME", "status": "no material trigger"}]
    assert model.calls == 1
    filings.append({"form": "8-K"})
    at("2026-10-25T22:01")
    runner.tick()
    assert model.calls == 2


@pytest.mark.parametrize("execution", ["rejected", "unfilled", "deferred"])
def test_planned_trade_that_never_happened_is_planned_again_only_if_possible(
    overnight, execution, monkeypatch
):
    service, _, _, _, runner, at = overnight
    monkeypatch.setattr(service, "filings_since", lambda symbol, since: [])
    planned(overnight)
    thesis = service.store.get("ACME", "thesis")
    if execution == "rejected":
        thesis["execution"] = {"status": "rejected", "client_order_id": "x"}
    elif execution == "unfilled":
        thesis["execution"] = {"status": "submitted", "client_order_id": "x"}
        service.store.put("x", {"status": "canceled", "filled_qty": "0"}, "order")
    limit = dec(thesis["decision"]["limit_price"])
    assert not runner.unfinished_trade(thesis, limit)  # Still fresh.
    at("2026-10-26T22:01")
    assert runner.unfinished_trade(thesis, limit)
    assert not runner.unfinished_trade(thesis, limit + 1)  # Paying again could not make it happen.


def test_protective_exit_sells_into_a_fall_instead_of_buying_research(overnight, decision):
    service, broker, data, model, runner, _at = overnight
    entry = service.execute(decision, "entry")
    broker.fixture_fill(entry["client_order_id"])
    service.reconcile()
    model.decision = decision.model_copy(
        update={"action": "SELL", "exit_reason": "risk", "limit_price": dec("80")}
    )
    service.store.put("ACME", None, "thesis")
    planned(overnight)
    calls = model.calls
    data.ask, data.bid = dec("90.01"), dec("90")
    data.news_items = [{"created_at": datetime.now(NEW_YORK).isoformat()}]
    service.cfg.research_daily_cost_usd = dec(0)
    runner.tick()
    assert model.calls == calls
    assert broker.submits == 2


def test_small_dip_through_bear_value_keeps_a_planned_trade(overnight):
    service, broker, data, model, runner, _ = overnight
    planned(overnight)
    thesis = service.store.get("ACME", "thesis")
    thesis["valuation"]["bear_value"] = "99.5"
    service.store.put("ACME", thesis, "thesis")
    data.ask, data.bid = dec("99.4"), dec("99.39")
    runner.tick()
    assert (model.calls, broker.submits) == (1, 1)


def test_free_screen_orders_paid_research_and_skips_expensive_stocks(overnight, monkeypatch):
    service, _, _, _, runner, at = overnight
    service.cfg.research_screen_ratio = dec("0.8")
    service.cfg.universe = {name: Security(sector=name, cik="3") for name in ("AAA", "BBB", "CCC", "DDD")}
    estimates = {"AAA": "0.9", "BBB": "1.6", "CCC": "0.5"}
    asked = []

    def baseline(symbol, price):
        asked.append(symbol)
        if symbol == "DDD":
            raise RuntimeError("SEC outage")
        return {"available": True, "value_to_price": estimates[symbol]}

    monkeypatch.setattr(service, "baseline", baseline)
    at("2026-10-21T22:01")
    researched = []

    def stop(payload):
        researched.append(payload["symbol"])
        raise RuntimeError("stop before any paid work")

    monkeypatch.setattr(runner.graph, "invoke", stop)
    outcomes = {o["symbol"]: o.get("status") for o in runner.research_batch("night", "preopen")["outcomes"]}
    assert researched == ["BBB", "AAA"]
    assert outcomes["CCC"] == "not researched: estimated value is 0.5 times the price"
    assert outcomes["DDD"].startswith("not researched: ")
    runner.research_batch("night", "preopen")
    assert asked == ["AAA", "BBB", "CCC", "DDD"]  # Screened once a night.


def test_tradable_symbols_are_researched_before_comparison_only_symbols(overnight):
    service, _, _, _, runner, at = overnight
    service.cfg.research_only_universe = {"AAA": Security(sector="Other", cik="3")}
    at("2026-10-21T22:01")
    result = runner.research_batch("order", "preopen")
    started = service.store.db.execute(
        "SELECT key FROM documents WHERE kind='job' AND key LIKE 'order:%' ORDER BY rowid"
    ).fetchall()
    assert [row[0] for row in started] == ["order:ACME", "order:AAA"], result


def test_unset_schedule_leaves_saved_configuration_identity_unchanged():
    assert "overnight_research_hour" not in Settings().model_dump(mode="json")
    assert fingerprint(Settings(overnight_research_hour=22)) != fingerprint(Settings())


def test_no_trade_does_not_reopen_an_old_workflow(overnight, decision, monkeypatch):
    service, broker, _, model, runner, at = overnight
    model.decision = decision.model_copy(
        update={
            "action": "WATCH",
            "quantity": dec(0),
            "limit_price": dec(0),
            "holding_period_days": 0,
            "next_review": datetime(2026, 11, 20, 10, tzinfo=NEW_YORK),
        }
    )
    done(service, "2026-10-21:postclose")
    at("2026-10-21T22:01")
    runner.tick()
    thesis = service.store.get("ACME", "thesis")
    assert thesis["execution"]["status"] == "no_order"
    thesis["execution"] = {"status": "deferred"}
    service.store.put("ACME", thesis, "thesis")
    monkeypatch.setattr(runner.graph, "invoke", lambda *_: pytest.fail("reopened a completed WATCH"))
    at("2026-10-22T10:00", True)
    assert runner.tick()["outcomes"] == [{"symbol": "ACME", "status": "no order planned"}]
    assert broker.submits == 0 and model.calls == 1
    assert service.store.get("ACME", "thesis") == thesis


def test_open_does_not_spend_on_failed_first_coverage_screen(overnight):
    service, broker, _, model, runner, at = overnight
    service.cfg.research_screen_ratio = dec("1")
    service.store.put("2026-10-22:preopen", {"ACME": {"available": True, "value_to_price": "0.75"}}, "screen")
    at("2026-10-22T10:00", True)
    assert "not researched" in runner.tick()["outcomes"][0]["status"]
    assert model.calls == 0 and broker.submits == 0
    at("2026-10-23T10:00", True)
    runner.tick()
    assert model.calls == 1
