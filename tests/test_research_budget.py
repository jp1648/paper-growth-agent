from datetime import timedelta

import pytest

from trader.config import Settings
from trader.models import dec, now
from trader.paper_dispatch import funding_gate
from trader.research_budget import approve_budget, budget_status
from trader.store import Store

HASH = "a" * 64


@pytest.fixture
def ledger(tmp_path):
    cfg = Settings(
        database=str(tmp_path / "ledger.sqlite"), input_cost_per_million="1", output_cost_per_million="1"
    )
    store = Store(cfg.database)
    store.put("active", {"id": "experiment-one"}, scope="global")
    store.experiment = store.get("active", scope="global")
    spend(store, "before-1", "7.50")
    yield store, cfg
    store.db.close()


def spend(store, key, usd, status="settled"):
    row = {
        "run_key": key,
        "experiment_id": "experiment-one",
        "day": "2026-01-02",
        "usd": dec(usd),
        "status": status,
        "unknown_total": False,
    }
    store.put(key, row, "research_spend", scope="global")


def request(at, **changes):
    return {
        "usd": "60",
        "valid_until": (at + timedelta(days=30)).isoformat(),
        "available_usd": "77.50",
        "buffer_usd": "15",
        "observed_at": (at - timedelta(minutes=5)).isoformat(),
        "evidence_sha256": HASH,
        "exclusive_account_use_evidence_sha256": "b" * 64,
        "verified_by": "owner",
        "approved_by": "owner",
        "account_id": "account",
        "project_id": "project",
        **changes,
    }


def test_approved_budget_admits_research_until_it_expires(ledger):
    store, cfg = ledger
    at = now()
    record = approve_budget(store, cfg, request(at), current=at)
    assert record["allocation"]["status"] == "operator_approved" and dec(record["allocation"]["usd"]) == 60
    assert funding_gate(store, cfg, at) is None
    assert funding_gate(store, cfg, at + timedelta(days=29)) is None
    assert (
        funding_gate(store, cfg, at + timedelta(days=30)) == "funding expires before bounded run can finish"
    )


def test_later_runs_draw_the_budget_down_until_a_full_run_no_longer_fits(ledger):
    store, cfg = ledger
    at = now()
    approve_budget(store, cfg, request(at), current=at)
    spend(store, "after-1", "25")
    assert funding_gate(store, cfg, at) is None
    assert budget_status(store, at) == {
        "allocation_id": "standing-" + at.date().isoformat(),
        "approved_usd": dec(60),
        "spent_usd": dec(25),
        "remaining_usd": dec(35),
        "valid_until": request(at)["valid_until"],
        "expired": False,
    }
    spend(store, "after-2", "16")
    assert funding_gate(store, cfg, at) == "confirmed credit cannot fund full capped run and buffer"
    assert budget_status(store, at)["remaining_usd"] == dec(19)
    assert budget_status(store, at + timedelta(days=31))["expired"] is True


def test_status_is_none_without_an_approved_budget(ledger):
    assert budget_status(ledger[0], now()) is None


@pytest.mark.parametrize(
    "changes,message",
    [
        ({"usd": "63"}, "exceeds confirmed credit"),
        ({"usd": "19.99"}, "cannot fund one full run"),
        ({"usd": "-1"}, "positive"),
        ({"usd": "NaN"}, "amount"),
        ({"buffer_usd": "9.99", "usd": "20"}, "buffer"),
        ({"valid_until": "+32d"}, "31 days"),
        ({"valid_until": "+10m"}, "too soon"),
        ({"observed_at": "-31m"}, "30 minutes"),
        ({"observed_at": "+1m"}, "30 minutes"),
        ({"evidence_sha256": "abc"}, "sha256"),
        ({"exclusive_account_use_evidence_sha256": ""}, "sha256"),
        ({"approved_by": "  "}, "approved_by"),
        ({"account_id": 7}, "account_id"),
        ({"note": "extra"}, "fields"),
    ],
)
def test_invalid_requests_are_refused_and_leave_no_record(ledger, changes, message):
    store, cfg = ledger
    at = now()
    for name, value in list(changes.items()):
        if isinstance(value, str) and value[:1] in ("+", "-") and value[-1:] in ("d", "m"):
            amount = int(value[:-1])
            delta = timedelta(days=amount) if value[-1] == "d" else timedelta(minutes=amount)
            changes[name] = (at + delta).isoformat()
    with pytest.raises(ValueError, match=message):
        approve_budget(store, cfg, request(at, **changes), current=at)
    assert store.get("confirmed", "research_funding", scope="global") is None
    assert not store.events("research_budget_approved")


def test_missing_field_is_refused(ledger):
    store, cfg = ledger
    at = now()
    incomplete = request(at)
    del incomplete["verified_by"]
    with pytest.raises(ValueError, match="fields"):
        approve_budget(store, cfg, incomplete, current=at)


@pytest.mark.parametrize("status", ["reserved", "unknown"])
def test_unsettled_spending_blocks_approval(ledger, status):
    store, cfg = ledger
    spend(store, "open-run", "20", status)
    at = now()
    with pytest.raises(ValueError, match="settled"):
        approve_budget(store, cfg, request(at), current=at)


def test_failed_replacement_keeps_the_existing_budget(ledger):
    store, cfg = ledger
    at = now()
    first = approve_budget(store, cfg, request(at), current=at)
    with pytest.raises(ValueError):
        approve_budget(store, cfg, request(at, usd="500"), current=at)
    assert store.get("confirmed", "research_funding", scope="global")["allocation"] == first["allocation"]


def test_approval_is_journaled_without_copying_the_spending_rows(ledger):
    store, cfg = ledger
    at = now()
    approve_budget(store, cfg, request(at), current=at)
    (event,) = store.events("research_budget_approved")
    assert event["body"]["usd"] == "60" and event["body"]["baseline_rows"] == 1
    assert "spending_baseline" not in str(event["body"])


def test_cli_approves_and_reports_a_budget_without_broker_credentials(ledger, tmp_path, monkeypatch, capsys):
    import json
    from argparse import Namespace

    from trader import cli

    store, cfg = ledger
    monkeypatch.setattr(cli.Settings, "load", lambda path: cfg)
    monkeypatch.setattr(cli, "AlpacaBroker", lambda cfg: pytest.fail("Broker not needed"))
    path = tmp_path / "budget.json"
    path.write_text(json.dumps(request(now())))
    assert cli.dispatch(Namespace(config="unused", command="approve-research-budget", file=str(path))) == 0
    assert json.loads(capsys.readouterr().out)["remaining_usd"] == "60"
    assert cli.dispatch(Namespace(config="unused", command="research-budget")) == 0
    assert json.loads(capsys.readouterr().out)["allocation_id"].startswith("standing-")
    assert len(store.events("research_budget_approved")) == 1
