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


def test_news_after_the_evidence_was_collected_reviews_a_planned_trade(overnight):
    service, _, data, model, runner, _ = overnight
    opened = planned(overnight)
    data.news_items = [{"created_at": (opened - timedelta(hours=2)).isoformat()}]
    runner.tick()
    assert model.calls == 2
    assert service.store.get("ACME", "thesis")["run_key"].startswith("2026-10-22:intraday:")


def test_news_about_a_plan_without_a_trade_waits_for_tonight(overnight, decision):
    _, broker, data, model, runner, _ = overnight
    model.decision = decision.model_copy(
        update={"action": "WATCH", "quantity": dec(0), "limit_price": dec(0), "holding_period_days": 0}
    )
    opened = planned(overnight)
    data.news_items = [{"created_at": (opened - timedelta(hours=2)).isoformat()}]
    runner.tick()
    assert model.calls == 1 and broker.submits == 0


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
