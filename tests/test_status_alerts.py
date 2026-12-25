"""Telegram budget warnings and the end-of-day summary."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from trader.models import dec
from trader.research_budget import approve_budget
from trader.runner import Runner

CLOSE = datetime(2026, 10, 21, 20, 20, tzinfo=UTC)  # 4:20 pm New York on a Wednesday.


class Chat:
    def __init__(self, monkeypatch, service):
        self.sent, self.service, self.monkeypatch = [], service, monkeypatch
        self.status = 200
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:fixture_token_only")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "123")
        monkeypatch.setattr("trader.notifications.httpx.post", self.post)
        self.at(CLOSE)
        service.store.put("telegram_enabled", {"at": CLOSE - timedelta(days=9)})

    def at(self, value):
        for module in ("trader.notifications", "trader.models", "trader.store"):
            self.monkeypatch.setattr(module + ".now", lambda: value)
        self.now = value

    def post(self, url, **kwargs):
        if self.status == 429:
            return httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 60}})
        self.sent.append(kwargs["json"]["text"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.sent)}})

    def notify(self):
        from trader.notifications import notify_status

        before = len(self.sent)
        notify_status(self.service)
        return self.sent[before:]


@pytest.fixture
def chat(env, monkeypatch):
    service, broker, _ = env
    service.cfg.research_max_cost_usd, service.cfg.research_daily_cost_usd = dec(5), dec(10)
    yield Chat(monkeypatch, service)
    assert broker.submits == 0


def approve(chat, usd="15", days=30):
    at = chat.now
    request = {
        "usd": usd,
        "valid_until": (at + timedelta(days=days)).isoformat(),
        "available_usd": "100",
        "buffer_usd": "10",
        "observed_at": at.isoformat(),
        "evidence_sha256": "a" * 64,
        "exclusive_account_use_evidence_sha256": "b" * 64,
        "verified_by": "owner",
        "approved_by": "owner",
        "account_id": "account",
        "project_id": "project",
    }
    approve_budget(chat.service.store, chat.service.cfg, request, current=at)


def spend(chat, key, usd, status="settled", unknown=False):
    row = {
        "run_key": key,
        "experiment_id": chat.service.store.scope,
        "day": chat.now.date().isoformat(),
        "usd": dec(usd),
        "status": status,
        "unknown_total": unknown,
        "started_at": chat.now,
        "finished_at": chat.now,
    }
    chat.service.store.put(key, row, "research_spend", scope="global")


def decide(chat, symbol="ACME", action="HOLD", why="Orders are steady. Second sentence.", key=None):
    key = key or f"day:{symbol}"
    decision = {"action": action, "why_now": why, "next_review": "2026-11-20T15:00:00Z"}
    chat.service.store.log("research_decision", {"run_key": key, "symbol": symbol, "decision": decision})


def close_day(chat):
    day = chat.now.date().isoformat()
    chat.service.store.put(f"{day}:postclose", {"status": "complete", "at": chat.now}, "job")


def test_budget_warning_is_sent_once_before_research_stops(chat):
    approve(chat)
    spend(chat, "run-1", "4")
    assert chat.notify() == []
    spend(chat, "run-2", "1.50")
    [text] = chat.notify()
    assert text.startswith("RESEARCH BUDGET LOW")
    assert "$9.50 left of $15.00" in text and "below $5.00" in text
    assert chat.notify() == []


def test_money_held_for_a_running_research_run_is_not_reported_as_spent(chat):
    approve(chat)
    spend(chat, "run-1", "4")
    spend(chat, "run-2", "5", status="reserved")
    assert chat.notify() == []


def test_budget_that_cannot_fund_a_run_is_reported_as_stopped(chat):
    approve(chat)
    spend(chat, "run-1", "10.01")
    [text] = chat.notify()
    assert text.startswith("RESEARCH STOPPED: BUDGET USED") and "$4.99 left" in text
    assert chat.notify() == []


def test_low_then_used_are_separate_alerts(chat):
    approve(chat)
    spend(chat, "run-1", "6")
    assert chat.notify()[0].startswith("RESEARCH BUDGET LOW")
    spend(chat, "run-2", "5")
    assert chat.notify()[0].startswith("RESEARCH STOPPED")


def test_budget_expiry_is_warned_three_days_ahead_then_reported(chat):
    approve(chat, days=10)
    start = chat.now
    chat.at(start + timedelta(days=6))
    assert chat.notify() == []
    chat.at(start + timedelta(days=7, minutes=1))
    assert chat.notify()[0].startswith("RESEARCH BUDGET EXPIRES SOON")
    assert chat.notify() == []
    chat.at(start + timedelta(days=10))
    assert chat.notify()[0].startswith("RESEARCH STOPPED: BUDGET EXPIRED")


def test_a_new_budget_can_warn_again_even_on_the_same_day(chat):
    approve(chat)
    spend(chat, "run-1", "6")
    assert len(chat.notify()) == 1
    chat.at(chat.now + timedelta(minutes=5))
    approve(chat)
    assert chat.notify() == []
    spend(chat, "run-2", "6")
    assert len(chat.notify()) == 1


def test_no_budget_record_sends_no_budget_alert(chat):
    assert chat.notify() == []


def test_daily_summary_says_what_was_decided_why_and_what_it_cost(chat):
    approve(chat, usd="50")
    decide(chat, "ACME", "HOLD")
    spend(chat, "day:ACME", "1.64")
    decide(chat, "OTHER", "WATCH", "No supported valuation yet.")
    spend(chat, "day:OTHER", "1.12")
    assert chat.notify() == []
    close_day(chat)
    [text] = chat.notify()
    assert text.startswith("DAILY SUMMARY - Wed Oct 21\nPaper account: $100,000.00")
    assert "ACME: HOLD ($1.64)\nOrders are steady." in text and "Second sentence" not in text
    assert "OTHER: WATCH ($1.12)\nNo supported valuation yet." in text
    assert "No trades." in text
    assert "Research cost: $2.76" in text
    assert "Budget: $47.24 left of $50.00" in text
    assert chat.notify() == []


def test_a_buy_that_placed_no_order_says_why(chat):
    decide(chat, "ACME", "BUY")
    execution = {"status": "rejected", "reasons": ["Spread exceeds limit", "Quote is stale"]}
    chat.service.store.put("ACME", {"run_key": "day:ACME", "execution": execution}, "thesis")
    decide(chat, "OTHER", "BUY")
    execution = {"status": "deferred", "reason": "Research outside regular trading hours"}
    chat.service.store.put("OTHER", {"run_key": "day:OTHER", "execution": execution}, "thesis")
    close_day(chat)
    [text] = chat.notify()
    assert "Order: rejected - Spread exceeds limit; Quote is stale" in text
    assert "Order: deferred - Research outside regular trading hours" in text


def test_summary_lists_trades_and_positions(chat):
    fill = {
        "id": "fill-1",
        "activity_type": "FILL",
        "transaction_time": chat.now.isoformat(),
        "side": "buy",
        "qty": "2",
        "symbol": "ACME",
        "price": "100.25",
    }
    store = chat.service.store
    store.put("fill-1", fill, "activity")
    old = {**fill, "id": "fill-0", "symbol": "OTHER", "transaction_time": "2026-10-01T15:00:00Z"}
    store.put("fill-0", old, "activity")
    snapshot = store.get("snapshot")
    snapshot["positions"] = [{"symbol": "ACME", "qty": "2", "market_value": "201.10"}]
    store.put("snapshot", snapshot)
    close_day(chat)
    [text] = chat.notify()
    assert "BUY 2 ACME @ $100.25" in text and "OTHER" not in text
    assert "Holding: ACME 2 ($201.10)" in text


def test_summary_reports_stopped_and_unfinished_research(chat):
    store = chat.service.store
    stopped = {
        "status": "failed",
        "at": chat.now,
        "key": "day:ACME",
        "closed_symbol": "ACME",
        "reason": "research stopped at lead; closed",
        "charged_usd": "1.09",
    }
    store.put("day:ACME", stopped, "job")
    running = {"status": "pending", "at": chat.now, "key": "day:OTHER", "state": {"symbol": "OTHER"}}
    store.put("day:OTHER", running, "job")
    close_day(chat)
    [text] = chat.notify()
    assert "ACME: stopped before a decision ($1.09)" in text
    assert "OTHER: still running" in text


def test_quiet_day_is_stated_plainly(chat):
    close_day(chat)
    [text] = chat.notify()
    assert "No research finished." in text and "No trades." in text
    assert "Budget: none approved, so research cannot run." in text


def test_summary_waits_for_weekly_research_but_not_past_eight(chat):
    day = chat.now.date().isoformat()
    chat.service.store.put(day, {"date": day}, "daily_report")
    assert chat.notify() == []
    chat.at(datetime(2026, 10, 22, 0, 1, tzinfo=UTC))  # 8:01 pm New York, same market day.
    assert chat.notify()[0].startswith("DAILY SUMMARY - Wed Oct 21")


def test_stuck_research_still_gets_a_summary(chat):
    running = {"status": "pending", "at": chat.now, "key": "day:ACME", "state": {"symbol": "ACME"}}
    chat.service.store.put("day:ACME", running, "job")
    assert chat.notify() == []
    chat.at(datetime(2026, 10, 22, 0, 1, tzinfo=UTC))
    assert "ACME: still running" in chat.notify()[0]


def test_market_holiday_or_weekend_sends_nothing(chat):
    chat.at(datetime(2026, 10, 25, 1, 0, tzinfo=UTC))
    assert chat.notify() == []


def test_work_finished_after_one_summary_appears_in_the_next(chat):
    close_day(chat)
    chat.notify()
    chat.at(chat.now + timedelta(hours=1))
    decide(chat, "ACME", "SELL", "Late result.")
    chat.at(CLOSE + timedelta(days=1))
    close_day(chat)
    [text] = chat.notify()
    assert "ACME: SELL" in text
    chat.at(CLOSE + timedelta(days=2))
    close_day(chat)
    assert "ACME: SELL" not in chat.notify()[0]


def test_summary_says_when_trading_is_paused_or_research_blocked(chat):
    approve(chat)
    spend(chat, "bad", "1", status="unknown", unknown=True)
    chat.service.kill_path.write_text("operator pause")
    close_day(chat)
    [text] = chat.notify()
    assert "Trading is PAUSED." in text
    assert "New research is blocked: unresolved model charge." in text


def test_long_model_text_is_shortened(chat):
    for number in range(40):
        decide(chat, "ACME", "HOLD", "word " * 400, key=f"run-{number}")
    close_day(chat)
    [text] = chat.notify()
    assert len(text) <= 4096


def test_rate_limited_summary_is_retried(chat):
    close_day(chat)
    chat.status = 429
    assert chat.notify() == []
    chat.status = 200
    assert chat.notify() == []
    chat.at(chat.now + timedelta(seconds=61))
    assert chat.notify()[0].startswith("DAILY SUMMARY")


def test_nothing_is_sent_when_telegram_is_not_configured(chat, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    close_day(chat)
    assert chat.notify() == []


def test_maintenance_sends_status_even_when_fill_alerts_fail(chat, monkeypatch):
    def fail(store):
        raise RuntimeError("SECRET")

    monkeypatch.setattr("trader.notifications.notify_fills", fail)
    close_day(chat)
    assert Runner(chat.service, None).maintain()["status"] == "reconciled"
    assert chat.sent[0].startswith("DAILY SUMMARY")
    assert "SECRET" not in str(chat.service.store.events("telegram_notification_failed"))


def test_status_alert_failure_does_not_interrupt_maintenance(chat, monkeypatch):
    def fail(service):
        raise RuntimeError("SECRET")

    monkeypatch.setattr("trader.notifications.notify_status", fail, raising=False)
    assert Runner(chat.service, None).maintain()["status"] == "reconciled"
    assert chat.service.store.events("telegram_notification_failed")[-1]["body"] == {
        "error_type": "RuntimeError"
    }


def test_summary_shows_screen_risks_and_repeated_failures_without_error_text(chat):
    store = chat.service.store
    chat.service.cfg.research_screen_ratio = dec("1")
    store.log(
        "research_screen",
        {"results": {"ACME": {"available": True, "value_to_price": "1.5"}, "OTHER": {"available": False}}},
    )
    for _ in range(2):
        store.log("error", {"run_key": "slot:ACME", "error": "Research manifest differs private details"})
        store.log(
            "opportunity_ranking",
            {
                "outcomes": [
                    {
                        "symbol": "ACME",
                        "status": "research funding unavailable: daily allowance cannot fund full capped run",
                    }
                ]
            },
        )
    store.log(
        "research_decision",
        {
            "run_key": "slot:ACME",
            "symbol": "ACME",
            "decision": {"action": "WATCH", "why_now": "Wait."},
            "valuation": {"bear_value": "60"},
            "price_test": {
                "price": "80",
                "base_value": "100",
                "limit": "42.50",
                "deductions": [{"issue": "Growth", "usd_per_share": "50"}],
            },
        },
    )
    close_day(chat)
    [text] = chat.notify()
    assert "2 stocks, 1 unavailable, 1 at or above" in text
    assert "Screen matches by value/price: ACME" in text
    assert "Daily budget delayed 1 distinct" in text
    assert "Today: $10.00 left of $10.00. A new run needs $5.00 available." in text
    assert "manifest mismatches: 2 (ACME)" in text and "private details" not in text
    assert "Reference $80 | Base $100 | Buy limit $42.50" in text
    assert "Below bear value" in text and "largest −$50 Growth" in text
    chat.at(CLOSE + timedelta(days=1))
    close_day(chat)
    [following] = chat.notify()
    assert "manifest mismatches" not in following and "Latest screen" not in following


def test_research_alerts_follow_committed_decisions_once(chat):
    from trader.notifications import notify_research

    store = chat.service.store
    decide(chat, "OLD")
    notify_research(store)
    assert not chat.sent
    for action in ("WATCH", "HOLD", "BUY", "SELL"):
        decide(chat, action=action, key=action)
        notify_research(store)
        notify_research(store)
        assert "ACME · " + action in chat.sent[-1]
        assert "Orders are steady" in chat.sent[-1]
        assert "No fill implied" in chat.sent[-1]
    assert len(chat.sent) == 4


def test_research_alert_waits_for_retry_and_skips_uncertain_sends(chat):
    from trader.notifications import notify_research

    store = chat.service.store
    notify_research(store)
    for symbol in ("FIRST", "SECOND", "THIRD"):
        decide(chat, symbol)
    chat.status = 429
    notify_research(store)
    chat.status = 200
    notify_research(store)
    assert not chat.sent
    chat.at(chat.now + timedelta(seconds=61))
    notify_research(store)
    store.put("research-decision:day:SECOND", {"status": "unknown"}, "telegram_notification")
    notify_research(store)
    notify_research(store)
    assert len(chat.sent) == 2
    assert "FIRST" in chat.sent[0] and "THIRD" in chat.sent[1]


def test_research_alert_includes_stressed_valuation_and_cited_filings():
    from trader.notifications import research_text

    url = "https://www.sec.gov/Archives/edgar/data/123/000000000000000001/report.htm"
    body = {
        "symbol": "ACME",
        "decision": {
            "action": "WATCH",
            "evidence_ids": ["a", "b"],
            "catalysts": ["Expansion"],
            "add_if": "Margins hold",
            "exit_if": "Debt grows",
        },
        "valuation": {"bear_value": 80, "base_value": 100, "bull_value": 120},
        "price_test": {
            "price": 95,
            "limit": 78,
            "margin_of_safety": ".2",
            "scenarios": {
                "weights": {"downside": ".25", "base": ".5", "upside": ".25"},
                "expected_value": "97.5",
                "values": {"downside": 70},
            },
        },
        "critique": {"objections": ["Pricing risk"]},
        "evidence": {
            "sources": [
                {"source": "SEC EDGAR filing passage", "id": k, "url": u}
                for k, u in (("a", url), ("b", "https://example.org"), ("c", url + "l"))
            ]
        },
    }
    text = research_text(body, CLOSE.isoformat())
    for value in (
        "$95.00",
        "$97.50",
        "$70.00",
        "25% / 50% / 25%",
        "$78.00",
        "Expansion",
        "Margins hold",
        "Debt grows",
        "Pricing risk",
        url,
    ):
        assert value in text
    assert text.count("https://") == 1
