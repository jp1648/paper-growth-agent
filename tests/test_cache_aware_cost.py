from decimal import Decimal

import pytest

from tests.test_research_accounting import fixture_run
from trader.config import ResearchModel, Settings
from trader.models import dec
from trader.paper_dispatch import fingerprint
from trader.research_accounting import AccountingEvidenceError, close_expired_run
from trader.research_team import Budget, Guard

# Distinct ceilings so a token priced in the wrong category changes the total.
RATES = {
    "input_cost_per_million": "4",
    "cache_write_cost_per_million": "5",
    "cached_input_cost_per_million": "1",
    "output_cost_per_million": "10",
}
# 1,000 input tokens = 100 plain + 600 written + 300 cached; 10 output.
SPLIT = (100 * 4 + 600 * 5 + 300 * 1 + 10 * 10) / Decimal(1_000_000)
ALL_WRITTEN = (1000 * 5 + 10 * 10) / Decimal(1_000_000)


def route(**changes):
    return ResearchModel(model="fixture-model", **{**RATES, **changes})


def test_each_reported_input_category_is_priced_at_its_own_ceiling():
    assert route().cost(1000, 10, written=600, cached=300) == SPLIT


def test_without_cache_ceilings_every_input_token_keeps_the_input_ceiling():
    plain = ResearchModel(model="fixture-model", input_cost_per_million="4", output_cost_per_million="10")
    assert plain.cost(1000, 10, written=600, cached=300) == (1000 * 4 + 10 * 10) / Decimal(1_000_000)


@pytest.mark.parametrize(
    "written,cached",
    [(None, None), (600, None), (None, 300), (-1, 300), (True, 300), ("600", 300), (600, 401), (1001, 0)],
)
def test_missing_or_impossible_breakdown_prices_all_input_as_written(written, cached):
    assert route().cost(1000, 10, written=written, cached=cached) == ALL_WRITTEN


def test_cache_write_ceiling_below_the_input_ceiling_is_refused():
    with pytest.raises(ValueError, match="cache_write_cost_per_million"):
        route(cache_write_cost_per_million="3")


def test_default_model_rates_reach_the_route_and_role_overrides_keep_their_own():
    cfg = Settings(
        **RATES, role_models={"catalysts": {"model": "small", **RATES, "cached_input_cost_per_million": "2"}}
    )
    assert cfg.research_model("business").cost(1000, 10, written=600, cached=300) == SPLIT
    assert cfg.research_model("catalysts").cached_input_cost_per_million == dec(2)


def test_unset_cache_settings_leave_the_configuration_fingerprint_unchanged():
    # Saved spending rows, manifests and approvals are bound to this fingerprint.
    cfg = Settings(input_cost_per_million="4", output_cost_per_million="10")
    dumped = cfg.model_dump(mode="json")
    new = {
        "cache_write_cost_per_million",
        "cached_input_cost_per_million",
        "research_reserve_bytes_per_token",
    }
    assert not new & dumped.keys()
    assert not new & cfg.research_model("business").model_dump(mode="json").keys()
    assert fingerprint(cfg) != fingerprint(Settings(**RATES))
    assert Settings(**Settings(**RATES).model_dump(mode="json")) == Settings(**RATES)


def test_reserve_counts_one_byte_as_one_token_by_default():
    budget = Budget(Settings(**RATES))
    # Unknown before the call whether input is written or read: reserve at the write ceiling.
    assert budget.model(10_000, "business") == ((10_000 + 2048) * 5 + 3000 * 10) / Decimal(1_000_000)


def test_reserve_uses_the_configured_bytes_per_token_rounded_up():
    budget = Budget(Settings(**RATES, research_reserve_bytes_per_token=2))
    assert budget.model(10_001, "business") == ((5001 + 2048) * 5 + 3000 * 10) / Decimal(1_000_000)


def test_bytes_per_token_cannot_exceed_three():
    with pytest.raises(ValueError):
        Settings(**RATES, research_reserve_bytes_per_token=4)


def usage(details):
    return {"input_tokens": 1000, "output_tokens": 10, "total_tokens": 1010, "input_token_details": details}


def test_settled_call_charges_the_split_and_records_it():
    budget = Budget(Settings(**RATES))
    Guard(budget, "business", set()).record_usage([usage({"cache_creation": 600, "cache_read": 300})], dec(0))
    event = budget.events[-1][1]
    assert budget.reserved == SPLIT and dec(event["estimated_usd"]) == SPLIT and not budget.failed
    assert event["usage"] == {
        "input_tokens": 1000,
        "output_tokens": 10,
        "cache_write_tokens": 600,
        "cached_tokens": 300,
    }
    assert event["cache_write_cost_per_million"] == dec(5) and event["cached_input_cost_per_million"] == dec(
        1
    )


def test_settled_call_without_a_breakdown_is_charged_and_recorded_as_written():
    budget = Budget(Settings(**RATES))
    Guard(budget, "business", set()).record_usage([usage({})], dec(0))
    assert budget.reserved == ALL_WRITTEN
    assert budget.events[-1][1]["usage"]["cache_write_tokens"] == 1000
    assert budget.events[-1][1]["usage"]["cached_tokens"] == 0


def test_settled_call_without_cache_ceilings_records_the_same_event_as_before():
    budget = Budget(Settings(input_cost_per_million="4", output_cost_per_million="10"))
    Guard(budget, "business", set()).record_usage([usage({"cache_creation": 600, "cache_read": 300})], dec(0))
    event = budget.events[-1][1]
    assert budget.reserved == (1000 * 4 + 10 * 10) / Decimal(1_000_000)
    assert event["usage"] == {"input_tokens": 1000, "output_tokens": 10}
    assert "cache_write_cost_per_million" not in event and "cached_input_cost_per_million" not in event


# Expired-run accounting re-derives every charge from saved evidence and must agree with the gate.
CACHE = {"cache_write_cost_per_million": "3", "cached_input_cost_per_million": "0.5"}
PRIOR = {
    "cache_write_cost_per_million": dec(3),
    "cached_input_cost_per_million": dec("0.5"),
    "usage": {"input_tokens": 10, "output_tokens": 0, "cache_write_tokens": 4, "cached_tokens": 4},
    "estimated_usd": (2 * 1 + 4 * 3 + 4 * dec("0.5")) / Decimal(1_000_000),
}


def wire(details):
    return {"input_tokens": 20, "output_tokens": 30, "total_tokens": 50, "input_tokens_details": details}


def test_expired_run_settles_prior_and_wire_usage_at_category_ceilings(tmp_path):
    cfg, root, reference = fixture_run(
        tmp_path, settings=CACHE, prior=PRIOR, usage=wire({"cache_write_tokens": 10, "cached_tokens": 8})
    )
    receipt = close_expired_run(cfg, cfg.database, root, reference)
    current = (2 * 1 + 10 * 3 + 8 * dec("0.5") + 30 * 2) / Decimal(1_000_000)
    assert receipt["status"] == "settled"
    assert dec(receipt["settlement_usd"]) == PRIOR["estimated_usd"] + current


def test_expired_run_prices_wire_usage_without_a_breakdown_as_written(tmp_path):
    cfg, root, reference = fixture_run(
        tmp_path, settings=CACHE, prior=PRIOR, usage=wire({"cached_tokens": 8})
    )
    receipt = close_expired_run(cfg, cfg.database, root, reference)
    assert dec(receipt["settlement_usd"]) == PRIOR["estimated_usd"] + (20 * 3 + 30 * 2) / Decimal(1_000_000)


def test_prior_charge_recorded_before_cache_ceilings_were_set_cannot_close(tmp_path):
    cfg, root, reference = fixture_run(tmp_path, settings=CACHE)
    with pytest.raises(AccountingEvidenceError, match="price changed"):
        close_expired_run(cfg, cfg.database, root, reference)


@pytest.mark.parametrize("tokens", [{"cache_write_tokens": 8, "cached_tokens": 4}, {"cached_tokens": -1}])
def test_prior_charge_with_impossible_breakdown_cannot_close(tmp_path, tokens):
    prior = {**PRIOR, "usage": {"input_tokens": 10, "output_tokens": 0, **tokens}}
    cfg, root, reference = fixture_run(tmp_path, settings=CACHE, prior=prior)
    with pytest.raises(AccountingEvidenceError, match="usage is malformed"):
        close_expired_run(cfg, cfg.database, root, reference)


def test_cached_ceiling_above_the_input_ceiling_is_refused():
    with pytest.raises(ValueError, match="cached_input_cost_per_million"):
        route(cached_input_cost_per_million="4.5")


@pytest.mark.parametrize(
    "bad", [{"cache_write_cost_per_million": "3"}, {"cached_input_cost_per_million": "4.5"}]
)
def test_default_model_ceilings_are_checked_when_settings_load(bad):
    with pytest.raises(ValueError, match="cost_per_million"):
        Settings(**{**RATES, **bad})


@pytest.mark.parametrize("details", [None, ["cache_read"], "cache_read"])
def test_unusable_usage_details_are_still_recorded_and_charged_as_written(details):
    budget = Budget(Settings(**RATES))
    Guard(budget, "business", set()).record_usage([usage(details)], dec(0))
    assert budget.reserved == ALL_WRITTEN and budget.events[-1][0] == "model_cost"


def test_several_usage_entries_are_summed_and_one_missing_split_charges_all_as_written():
    whole = usage({"cache_creation": 600, "cache_read": 300})
    budget = Budget(Settings(**RATES))
    Guard(budget, "business", set()).record_usage([whole, whole], dec(0))
    assert budget.reserved == 2 * SPLIT
    budget = Budget(Settings(**RATES))
    Guard(budget, "business", set()).record_usage([whole, usage({})], dec(0))
    assert budget.reserved == 2 * ALL_WRITTEN


def test_prior_charge_missing_its_split_under_cache_ceilings_cannot_close(tmp_path):
    # Without the split the checker would price all input as plain, below what the gate charged.
    prior = {**PRIOR, "usage": {"input_tokens": 10, "output_tokens": 0}, "estimated_usd": dec("0.00001")}
    cfg, root, reference = fixture_run(tmp_path, settings=CACHE, prior=prior)
    with pytest.raises(AccountingEvidenceError, match="usage is malformed"):
        close_expired_run(cfg, cfg.database, root, reference)


def test_a_charge_recorded_by_the_gate_reconciles_in_the_expired_run_check(tmp_path):
    import json

    from trader.models import dumps

    budget = Budget(
        Settings(
            model="fixture-model",
            **{**RATES, **CACHE, "input_cost_per_million": "1", "output_cost_per_million": "2"},
        )
    )
    Guard(budget, "valuation", set()).record_usage(
        [usage({"cache_creation": 600, "cache_read": 300})], dec(0)
    )
    event = json.loads(dumps(budget.events[-1][1]))
    prior = {k: event[k] for k in ("cache_write_cost_per_million", "cached_input_cost_per_million", "usage")}
    prior["estimated_usd"] = dec(event["estimated_usd"])
    cfg, root, reference = fixture_run(tmp_path, settings=CACHE, prior=prior)
    assert close_expired_run(cfg, cfg.database, root, reference)["status"] == "settled"
