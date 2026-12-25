import copy
import json
from pathlib import Path

import pytest
from test_financials import CFO, CUTOFF
from test_research_team import Evidence

from trader.config import Settings
from trader.evaluation import score
from trader.financials import MissingAnnualFact, normalized_cash_flow
from trader.models import dec
from trader.research_team import Budget, ResearchDesk, Valuation


@pytest.fixture
def normalization():
    provider = Evidence()
    bundle = provider.get("ACME")
    source = bundle["sources"][0]
    source["content"]["cik"] = "1"
    facts = source["content"]["facts"]
    facts["ShareBasedCompensation"] = {"USD": [{**facts[CFO]["USD"][0], "val": 40}]}
    support = {
        "id": "assumptions",
        "content": "Synthetic share-base and adjustment evidence only.",
        "source": "SEC EDGAR filing passage",
        "url": "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/fixture.htm",
    }
    bridge = {
        "adjustments": [
            {
                "category": key,
                "annual_delta_usd": amount,
                "rationale": "Synthetic delta, not whole expense",
                "evidence_ids": ["assumptions"],
            }
            for key, amount in (
                ("cash_taxes", "10"),
                ("working_capital", "-5"),
                ("capital_expenditure", "-20"),
                ("net_borrowing", "0"),
            )
        ],
        "valuation_shares": "80",
        "share_base_date": "2026-09-30",
        "share_evidence_ids": ["assumptions"],
        "share_rationale": "Synthetic constant-share policy",
        "financing_and_claims": "Synthetic cash-equivalent compensation, no additional claims or borrowing",
    }
    cfg = Settings(input_cost_per_million="1", output_cost_per_million="1")
    desk = ResearchDesk(
        cfg,
        provider,
        {"symbol": "ACME", "portfolio": {}},
        bundle,
        Budget(cfg),
        None,
        evaluation_at=CUTOFF.isoformat(),
    )
    desk.sources[support["id"]] = support
    return desk, source, bridge


def test_bridge_source_immutability_and_independent_arithmetic(normalization):
    desk, source, bridge = normalization
    original = copy.deepcopy((source, bridge))
    result = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    # (600 CFO - 100 capex - 40 SBC + 10 tax - 5 WC - 20 extra capex) / 80 shares.
    assert result["bridged_equity_cash_flow_usd"] == "445"
    assert result["cash_flow_per_share"] == "5.562500"
    assert result["historical_provenance"]["cash_flow_per_share"] == "5.000000"
    assert result["adjustments_total_usd"] == "-15"
    assert (source, bridge) == original


def _batch_args(source, bridge, alternatives=None):
    args = {
        "financial_source_id": source["id"],
        "financial_period_end": "2025-12-31",
        "growth_rates": ["0", "0", "0"],
        "discount_rate": ".1",
        "terminal_multiples": ["0", "0", "0"],
        "years": 1,
        "normalization_bridge": bridge,
    }
    if alternatives is not None:
        args["normalization_alternatives"] = alternatives
    return args


def _adjustment_variant(bridge, category, amount, *, label="adverse", evidence="assumptions"):
    row = copy.deepcopy(next(row for row in bridge["adjustments"] if row["category"] == category))
    row.update(
        annual_delta_usd=amount, rationale="Distinct conditional annual treatment", evidence_ids=[evidence]
    )
    return {"kind": "adjustment", "label": label, "replacement": row}


def test_batched_normalization_alternatives_are_standalone_and_replayable(normalization):
    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    original = copy.deepcopy((source, bridge, desk.sources))
    main = tool.invoke(_batch_args(source, bridge))
    pair = {
        "kind": "tax_working_capital",
        "label": "combined tax and operating movement",
        "cash_taxes": _adjustment_variant(bridge, "cash_taxes", "15")["replacement"],
        "working_capital": _adjustment_variant(bridge, "working_capital", "-7")["replacement"],
    }
    policy = {
        "kind": "compensation_policy",
        "label": "future service cost",
        "replacement": {
            "annual_cash_usd": "60",
            "rationale": "Conditional future service cash cost",
            "legacy_award_treatment": "Existing awards remain in dated shares; no second charge",
            "evidence_ids": ["assumptions"],
        },
    }
    variants = [
        _adjustment_variant(bridge, "capital_expenditure", "-30", label="more investment"),
        pair,
        policy,
    ]
    response = tool.invoke(_batch_args(source, bridge, variants))
    assert {key: value for key, value in response.items() if key != "alternatives"} == main
    assert len(response["alternatives"]) == 3
    assert len(desk.calculations) == 4
    assert (
        len(
            {item["cash_flow_per_share"] for item in response["alternatives"]}
            | {main["inputs"]["cash_flow_per_share"]}
        )
        == 4
    )
    assert all("normalization_bridge" not in item for item in response["alternatives"])
    assert all(
        set(item)
        == {
            "label",
            "kind",
            "changes",
            "cash_flow_per_share",
            "bear_value",
            "base_value",
            "bull_value",
            "calculation_id",
        }
        for item in response["alternatives"]
    )
    assert (source, bridge, desk.sources) == original
    read_source = next(item for item in desk.tools() if item.name == "read_source")
    for identifier, saved in list(desk.calculations.items()):
        assert saved["calculation_id"] == identifier
        assert saved["inputs"]["cash_flow_per_share"] == saved["normalization_bridge"]["cash_flow_per_share"]
        # This is the same standalone provenance replay used by finalize().
        assert tool.invoke(saved["inputs"]) == saved
        assert json.loads(read_source.invoke({"source_id": identifier})["content"]) == saved
    assert len(desk.calculations) == 4
    assert set(desk.final_context()["calculations"]) == set(desk.calculations)


def test_batched_normalization_rejects_late_invalid_source_atomically(normalization):
    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    variants = [
        _adjustment_variant(bridge, "capital_expenditure", "-30", label="supported"),
        _adjustment_variant(bridge, "cash_taxes", "20", label="unsupported", evidence="unknown-source"),
    ]
    with pytest.raises(ValueError, match="retained original evidence"):
        tool.invoke(_batch_args(source, bridge, variants))
    assert not desk.calculations


@pytest.mark.parametrize("finite", [False, True])
def test_batched_normalization_responses_wire_schema_and_tool_call(normalization, finite):
    import httpx
    from langchain_openai import ChatOpenAI

    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    arguments = _batch_args(
        source,
        bridge,
        [_adjustment_variant(bridge, "capital_expenditure", "-30", label="investment sensitivity")],
    )
    if finite:
        arguments["finite_cash_adjustments"] = [
            {
                "year": 1,
                "amount_usd": "-88",
                "rationale": "Incremental finite payment",
                "evidence_ids": ["assumptions"],
            }
        ]
    requests = []

    def respond(request):
        requests.append(request)
        assert str(request.url) == "https://api.openai.com/v1/responses"
        payload = json.loads(request.content)
        schema = next(item["parameters"] for item in payload["tools"] if item["name"] == "value_scenarios")
        alternative = schema["properties"]["normalization_alternatives"]
        assert "anyOf" in alternative
        assert any("oneOf" in branch.get("items", {}) for branch in alternative["anyOf"])
        finite_schema = schema["properties"]["finite_cash_adjustments"]
        assert any(
            "year" in branch.get("items", {}).get("properties", {}) for branch in finite_schema["anyOf"]
        )
        return httpx.Response(
            200,
            json={
                "id": "resp_batch_fixture",
                "object": "response",
                "created_at": 1,
                "model": "gpt-6.1-sol",
                "status": "completed",
                "error": None,
                "incomplete_details": None,
                "output": [
                    {
                        "id": "fc_batch_fixture",
                        "type": "function_call",
                        "status": "completed",
                        "name": "value_scenarios",
                        "call_id": "call_batch_fixture",
                        "arguments": json.dumps(arguments),
                    }
                ],
                "usage": {
                    "input_tokens": 20,
                    "output_tokens": 30,
                    "total_tokens": 50,
                    "input_tokens_details": {"cached_tokens": 0},
                    "output_tokens_details": {"reasoning_tokens": 0},
                },
            },
        )

    model = ChatOpenAI(
        model="gpt-6.1-sol",
        api_key="fixture-only",
        base_url="https://api.openai.com/v1",
        use_responses_api=True,
        store=False,
        max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(respond)),
    )
    message = model.bind_tools([tool]).invoke("Call the valuation tool for the supplied synthetic case")
    assert len(requests) == 1
    assert len(message.tool_calls) == 1
    assert message.tool_calls[0]["name"] == "value_scenarios"
    assert message.tool_calls[0]["args"] == arguments
    result = tool.invoke(message.tool_calls[0]["args"])
    assert len(result["alternatives"]) == 1
    assert len(desk.calculations) == 2


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate_label",
        "identical",
        "duplicate_numeric_rationale",
        "numeric_noop",
        "bad_pair",
        "too_many",
        "explicit_scalar",
        "missing_bridge",
    ],
)
def test_batched_normalization_rejects_invalid_variants_atomically(normalization, fault):
    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    first = _adjustment_variant(bridge, "capital_expenditure", "-30", label="first")
    second = _adjustment_variant(bridge, "capital_expenditure", "-40", label="second")
    args = _batch_args(source, bridge, [first, second])
    if fault == "duplicate_label":
        second["label"] = "FIRST"
    elif fault == "identical":
        second["replacement"] = copy.deepcopy(first["replacement"])
    elif fault == "duplicate_numeric_rationale":
        second["replacement"]["annual_delta_usd"] = "-30.0"
        second["replacement"]["rationale"] = "Different words, same economic amount"
    elif fault == "numeric_noop":
        second["replacement"]["annual_delta_usd"] = "-20"
    elif fault == "bad_pair":
        second.update(kind="tax_working_capital", cash_taxes=second.pop("replacement"))
        second["working_capital"] = _adjustment_variant(bridge, "working_capital", "-7")["replacement"]
    elif fault == "too_many":
        args["normalization_alternatives"] = [first, second, second, second]
    elif fault == "explicit_scalar":
        args["cash_flow_per_share"] = "5.562500"
    else:
        args.pop("normalization_bridge")
    with pytest.raises((ValueError, TypeError)):
        tool.invoke(args)
    assert not desk.calculations


def test_future_service_policy_replaces_historical_sbc_and_retains_provenance(normalization):
    desk, source, bridge = normalization
    legacy = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert legacy["bridge_version"] == 1
    assert "compensation_policy" not in legacy["assumptions"]
    bridge["compensation_policy"] = {
        "annual_cash_usd": "60",
        "rationale": "Synthetic observed new-grant value used as conditional future cash cost",
        "legacy_award_treatment": "Existing awards reserved in dated shares; no second cash charge",
        "evidence_ids": ["assumptions"],
    }
    result = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert result["bridge_version"] == 2
    assert result["sbc_fact"]["val"] == 40
    assert result["sbc_expense_equivalent_usd"] == "40"
    assert result["future_compensation_cash_usd"] == "60"
    # 600 - 100 - 60 - 15 = 425; the historical 40 is not also deducted.
    assert result["bridged_equity_cash_flow_usd"] == "425"
    assert result["cash_flow_per_share"] == "5.312500"


@pytest.mark.parametrize(
    "fault", ["negative", "nan", "unknown_evidence", "future_evidence", "blank_legacy", "blank_rationale"]
)
def test_future_compensation_policy_rejects_unsupported_inputs(normalization, fault):
    desk, source, bridge = normalization
    policy = {
        "annual_cash_usd": "60",
        "rationale": "Conditional future-service policy",
        "legacy_award_treatment": "Existing shares include awards",
        "evidence_ids": ["assumptions"],
    }
    bridge["compensation_policy"] = policy
    if fault in {"negative", "nan"}:
        policy["annual_cash_usd"] = "-1" if fault == "negative" else "NaN"
    elif fault == "unknown_evidence":
        policy["evidence_ids"] = ["invented"]
    elif fault == "future_evidence":
        desk.sources["assumptions"]["available_at"] = "2027-01-01T00:00:00Z"
    else:
        policy["legacy_award_treatment" if fault == "blank_legacy" else "rationale"] = " "
    with pytest.raises(ValueError):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)


@pytest.mark.parametrize(
    "fault",
    [
        "missing_sbc",
        "mixed_sbc",
        "negative_sbc",
        "duplicate_category",
        "missing_category",
        "unknown_reference",
        "future_source",
        "future_shares",
        "zero_shares",
        "negative_result",
        "nan_delta",
        "blank_rationale",
    ],
)
def test_invalid_normalization_is_not_a_supported_value(normalization, fault):
    desk, source, bridge = normalization
    facts = source["content"]["facts"]
    if fault == "missing_sbc":
        del facts["ShareBasedCompensation"]
    elif fault == "mixed_sbc":
        facts["ShareBasedCompensation"]["USD"][0]["accn"] = "0000000001-26-000002"
    elif fault == "negative_sbc":
        facts["ShareBasedCompensation"]["USD"][0]["val"] = -1
    elif fault == "duplicate_category":
        bridge["adjustments"][0]["category"] = "working_capital"
    elif fault == "missing_category":
        bridge["adjustments"].pop()
    elif fault == "unknown_reference":
        bridge["share_evidence_ids"] = ["invented"]
    elif fault == "future_source":
        desk.sources["assumptions"]["available_at"] = "2027-01-01T00:00:00Z"
    elif fault == "future_shares":
        bridge["share_base_date"] = CUTOFF.date().isoformat()
    elif fault == "zero_shares":
        bridge["valuation_shares"] = "0"
    elif fault == "negative_result":
        bridge["adjustments"][0]["annual_delta_usd"] = "-1000"
    elif fault == "nan_delta":
        bridge["adjustments"][0]["annual_delta_usd"] = "NaN"
    else:
        bridge["adjustments"][0]["rationale"] = " "
    with pytest.raises((ValueError, MissingAnnualFact)):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)


@pytest.mark.parametrize("explicit_compensation", [False, True])
@pytest.mark.parametrize("financial_reinvestment", [False, True])
@pytest.mark.parametrize("noncommon_cash", [False, True])
def test_tools_and_frozen_replay_recompute_bridge_and_require_all_citations(
    normalization, explicit_compensation, financial_reinvestment, noncommon_cash
):
    desk, source, bridge = normalization
    if explicit_compensation:
        bridge["compensation_policy"] = {
            "annual_cash_usd": "60",
            "rationale": "Synthetic future-service cash replacement",
            "legacy_award_treatment": "Existing awards already reserved in shares",
            "evidence_ids": ["assumptions"],
        }
    per_share = "5.312500" if explicit_compensation else "5.562500"
    present_value = "4.83" if explicit_compensation else "5.06"
    if financial_reinvestment:
        bridge["adjustments"].append(
            {
                "category": "financial_asset_reinvestment",
                "annual_delta_usd": "-40",
                "rationale": "Synthetic incremental lending cash deployment outside consolidated CFO/PPE; no funding netting",
                "evidence_ids": ["assumptions"],
            }
        )
        per_share = "4.812500" if explicit_compensation else "5.062500"
        present_value = "4.38" if explicit_compensation else "4.60"
    if noncommon_cash:
        bridge["adjustments"].append(
            {
                "category": "noncommon_equity_cash_flows",
                "annual_delta_usd": "-24",
                "rationale": "Synthetic conditional NCI/common attribution outside starting cash, not historical earnings; retained minority ownership and terminal claims reserved separately",
                "evidence_ids": ["assumptions"],
            }
        )
        per_share = str((dec(per_share) - dec(".3")).quantize(dec(".000001")))
        present_value = str((dec(per_share) / dec("1.1")).quantize(dec(".01")))
    tools = {t.name: t for t in desk.tools()}
    args = {
        "financial_source_id": source["id"],
        "financial_period_end": "2025-12-31",
        "normalization_bridge": bridge,
    }
    inspected = tools["inspect_cash_flow"].invoke(args)
    assert inspected["cash_flow_per_share"] == per_share
    args.update(
        cash_flow_per_share=inspected["cash_flow_per_share"],
        growth_rates=["0"] * 3,
        discount_rate=".1",
        terminal_multiples=["0"] * 3,
        years=1,
    )
    calc = tools["value_scenarios"].invoke(args)
    assert calc["base_value"] == present_value  # Cash per share / 1.1, rounded to cents.
    assert calc["normalization_bridge"] == inspected
    omitted = tools["value_scenarios"].invoke(
        {key: value for key, value in args.items() if key != "cash_flow_per_share"}
    )
    assert omitted == tools["value_scenarios"].invoke(dict(args, cash_flow_per_share=None)) == calc
    assert len(desk.calculations) == 1
    rejected = tools["value_scenarios"].invoke(dict(args, cash_flow_per_share="5"))
    assert rejected["available"] is False and rejected["error"] == "cash_flow_input_mismatch"
    assert rejected["required_cash_flow_per_share"] == per_share
    assert "calculation_id" not in rejected
    assert len(desk.calculations) == 1

    case = json.loads(Path("evaluations/baseline-v1.json").read_text())["cases"][0]
    candidate = json.loads(Path("tests/fixtures/evaluation/recording.json").read_text())["cases"][case["id"]]
    case["inputs"]["sources"] = list(desk.sources.values())
    case["expected"].update(required_evidence_ids=[source["id"]], cash_flow_per_share="5.000000")
    candidate["sources"] = []
    for report in [candidate["decision"], *candidate["reports"].values()]:
        report["evidence_ids"] = [source["id"], "assumptions"]
    valuation = candidate["reports"]["valuation"]
    valuation.update({key: calc[key] for key in ("calculation_id", "bear_value", "base_value", "bull_value")})
    candidate["calculations"] = {calc["calculation_id"]: calc}
    assert score(case, candidate)["acceptance"] == "pending_human_review"
    if financial_reinvestment:
        finance_row = next(
            row
            for row in calc["inputs"]["normalization_bridge"]["adjustments"]
            if row["category"] == "financial_asset_reinvestment"
        )
        finance_row["annual_delta_usd"] = "-41"
        assert "unverified_financial_provenance" in score(case, candidate)["failures"]
        finance_row["annual_delta_usd"] = "-40"
        assert score(case, candidate)["acceptance"] == "pending_human_review"
    if noncommon_cash:
        common_row = next(
            row
            for row in calc["inputs"]["normalization_bridge"]["adjustments"]
            if row["category"] == "noncommon_equity_cash_flows"
        )
        common_row["annual_delta_usd"] = "-25"
        assert "unverified_financial_provenance" in score(case, candidate)["failures"]
        common_row["annual_delta_usd"] = "-24"
        assert score(case, candidate)["acceptance"] == "pending_human_review"
    # The baseline stays frozen even when a supported bridge changes forecast input.
    case["expected"]["cash_flow_per_share"] = per_share
    assert "unsupported_cash_flow_input" in score(case, candidate)["failures"]
    case["expected"]["cash_flow_per_share"] = "5.000000"
    calc["inputs"]["cash_flow_per_share"] = "5"
    assert "unverified_financial_provenance" in score(case, candidate)["failures"]
    calc["inputs"]["cash_flow_per_share"] = per_share
    assert desk.validate(Valuation, valuation)["base_value"] == present_value
    valuation["evidence_ids"] = [source["id"]]
    with pytest.raises(ValueError, match="bridge evidence"):
        desk.validate(Valuation, valuation)
    assert "unverified_normalization_evidence" in score(case, candidate)["failures"]
    valuation["evidence_ids"].append("assumptions")
    calc["normalization_bridge"]["bridged_equity_cash_flow_usd"] = "999"
    assert "unverified_financial_provenance" in score(case, candidate)["failures"]


def test_missing_sbc_tools_disclose_gap_without_creating_calculation(normalization):
    desk, source, bridge = normalization
    del source["content"]["facts"]["ShareBasedCompensation"]
    # Desk source ownership is retained; explicitly remove from its copied source as well.
    desk.sources[source["id"]] = source
    tools = {t.name: t for t in desk.tools()}
    args = {
        "financial_source_id": source["id"],
        "financial_period_end": "2025-12-31",
        "normalization_bridge": bridge,
    }
    assert tools["inspect_cash_flow"].invoke(args)["available"] is False
    args.update(
        cash_flow_per_share="5",
        growth_rates=["0"] * 3,
        discount_rate=".1",
        terminal_multiples=["0"] * 3,
        years=1,
    )
    assert tools["value_scenarios"].invoke(args)["available"] is False
    assert not desk.calculations


@pytest.mark.parametrize("symbol,sbc", [("AAPL", "12863000000"), ("MSFT", "11974000000")])
def test_frozen_v3_canonical_sec_sbc_enables_arithmetic_not_economic_approval(symbol, sbc):
    import hashlib
    from datetime import datetime

    from trader.financials import annual_facts
    from trader.models import dec

    path = Path("evaluations/annual-filings-v3.json")
    manifest = json.loads(Path("evaluations/annual-filings-v3-manifest.json").read_text())
    assert hashlib.sha256(path.read_bytes()).hexdigest() == manifest["suite_sha256"]
    old = json.loads(Path("evaluations/annual-filings-v2.json").read_text())
    new = json.loads(path.read_text())
    for before, after in zip(old["cases"], new["cases"], strict=True):
        stripped = copy.deepcopy(after)
        stripped["inputs"]["sources"][0]["content"]["facts"].pop("ShareBasedCompensation", None)
        stripped["inputs"]["sources"][0]["content"].get("fact_taxonomies", {}).pop(
            "ShareBasedCompensation", None
        )
        assert stripped == before
    case = next(
        c for c in new["cases"] if c["inputs"]["symbol"] == symbol and c["expected"]["outcome"] == "complete"
    )
    src = case["inputs"]["sources"][0]
    assert src["content"]["fact_taxonomies"]["ShareBasedCompensation"] == "us-gaap"
    entry = next(e for e in manifest["sources"] if e["symbol"] == symbol)
    cutoff = datetime.fromisoformat(case["cutoff"])
    record = annual_facts(src, entry["period_end"], cutoff, [("ShareBasedCompensation", "USD")])[
        "ShareBasedCompensation"
    ]
    assert str(record["val"]) == sbc
    assert record["accn"] == entry["accession"]
    bridge = {
        "adjustments": [
            {
                "category": k,
                "annual_delta_usd": "0",
                "rationale": "Arithmetic test only; no economic assertion",
                "evidence_ids": [src["id"]],
            }
            for k in ("cash_taxes", "working_capital", "capital_expenditure", "net_borrowing")
        ],
        "valuation_shares": entry["diluted_shares"],
        "share_base_date": entry["period_end"],
        "share_evidence_ids": [src["id"]],
        "share_rationale": "Historical shares for arithmetic test only",
        "financing_and_claims": "Synthetic zero bridge, not an accepted investment forecast",
    }
    result = normalized_cash_flow(src, entry["period_end"], cutoff, bridge, {src["id"]: src})
    assert dec(result["bridged_equity_cash_flow_usd"]) == dec(entry["cfo_usd"]) - dec(
        entry["capex_usd"]
    ) - dec(sbc)
    original = next(c for c in old["cases"] if c["id"] == case["id"])["inputs"]["sources"][0]
    with pytest.raises(MissingAnnualFact):
        normalized_cash_flow(original, entry["period_end"], cutoff, bridge, {original["id"]: original})


def test_explicit_allocated_expense_is_not_an_automatic_canonical_alias(normalization):
    desk, source, bridge = normalization
    default = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    explicit = normalized_cash_flow(
        source,
        "2025-12-31",
        CUTOFF,
        {**bridge, "compensation_source_tag": "ShareBasedCompensation"},
        desk.sources,
    )
    assert default == explicit and default["bridged_equity_cash_flow_usd"] == "445"
    assert "compensation_source_tag" not in default["assumptions"]
    assert "compensation_source_tag" not in default
    facts = source["content"]["facts"]
    facts["AllocatedShareBasedCompensationExpense"] = {
        "USD": [{**facts["ShareBasedCompensation"]["USD"][0], "val": 75}]
    }
    source["content"]["fact_taxonomies"] = {"AllocatedShareBasedCompensationExpense": "us-gaap"}
    del facts["ShareBasedCompensation"]
    with pytest.raises(MissingAnnualFact, match="ShareBasedCompensation"):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    bridge["compensation_source_tag"] = "AllocatedShareBasedCompensationExpense"
    with pytest.raises(ValueError, match="explicit future-service compensation_policy"):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    bridge["compensation_policy"] = {
        "annual_cash_usd": "60",
        "rationale": "Conditional future replacement assumption, not disclosed historical expense",
        "legacy_award_treatment": "Legacy claims separately reserved in shares; no accounting expense double charge",
        "evidence_ids": ["assumptions"],
    }
    before = copy.deepcopy((source, bridge))
    result = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert result["compensation_source_tag"] == "AllocatedShareBasedCompensationExpense"
    assert result["compensation_source_taxonomy"] == "us-gaap"
    assert "not verified CFO addback" in result["compensation_measure_label"]
    assert result["sbc_fact"]["val"] == 75 and result["sbc_fact"]["unit"] == "USD"
    assert result["sbc_fact"]["accn"] == facts[CFO]["USD"][0]["accn"]
    assert result["future_compensation_cash_usd"] == "60"
    assert (
        result["bridged_equity_cash_flow_usd"] == "425"
    )  # 600 -100 -60 -15; no 75 expense/addback substitution.
    assert (source, bridge) == before


@pytest.mark.parametrize("fault", ["accession", "currency", "conflict", "period", "negative", "taxonomy"])
def test_allocated_expense_selection_keeps_original_annual_guards(normalization, fault):
    desk, source, bridge = normalization
    record = {**source["content"]["facts"][CFO]["USD"][0], "val": 75}
    selected = {"USD": [record]}
    source["content"]["facts"]["AllocatedShareBasedCompensationExpense"] = selected
    source["content"]["fact_taxonomies"] = {"AllocatedShareBasedCompensationExpense": "us-gaap"}
    bridge.update(
        compensation_source_tag="AllocatedShareBasedCompensationExpense",
        compensation_policy={
            "annual_cash_usd": "60",
            "rationale": "Conditional future cash cost",
            "legacy_award_treatment": "Separate outstanding claims",
            "evidence_ids": ["assumptions"],
        },
    )
    if fault == "accession":
        record["accn"] = "0000000001-26-000009"
    elif fault == "currency":
        selected["EUR"] = selected.pop("USD")
    elif fault == "conflict":
        selected["USD"].append({**record, "val": 76})
    elif fault == "period":
        record["start"] = "2025-10-01"
    elif fault == "taxonomy":
        source["content"]["fact_taxonomies"]["AllocatedShareBasedCompensationExpense"] = "custom"
    else:
        record["val"] = -1
    with pytest.raises(ValueError):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)


def test_both_compensation_tags_are_distinct_and_never_summed(normalization):
    from trader.financials import cash_flow_diagnostics

    desk, source, bridge = normalization
    facts = source["content"]["facts"]
    facts["AllocatedShareBasedCompensationExpense"] = {
        "USD": [{**facts["ShareBasedCompensation"]["USD"][0], "val": 75}]
    }
    source["content"]["fact_taxonomies"] = {
        "ShareBasedCompensation": "us-gaap",
        "AllocatedShareBasedCompensationExpense": "us-gaap",
    }
    canonical = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert (
        canonical["sbc_expense_equivalent_usd"] == "40" and canonical["bridged_equity_cash_flow_usd"] == "445"
    )
    diagnostic = cash_flow_diagnostics(source, "2025-12-31", CUTOFF)
    assert diagnostic["sbc_deduction_sensitivity_usd"] == "460"
    assert diagnostic["allocated_compensation_expense_fact"]["val"] == 75
    assert diagnostic["facts"]["ShareBasedCompensation"]["val"] == 40
    assert diagnostic["facts"]["AllocatedShareBasedCompensationExpense"]["val"] == 75
    del facts["ShareBasedCompensation"]
    diagnostic = cash_flow_diagnostics(source, "2025-12-31", CUTOFF)
    assert diagnostic["sbc_deduction_sensitivity_usd"] is None
    assert "ShareBasedCompensation" in diagnostic["missing_facts"]
    assert diagnostic["allocated_compensation_expense_fact"]["val"] == 75


def test_existing_calculation_and_prior_diagnostic_fields_remain_byte_stable(normalization):
    import hashlib

    from trader.financials import cash_flow_diagnostics
    from trader.models import dumps

    desk, source, bridge = normalization
    normalized = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    diagnostic = cash_flow_diagnostics(source, "2025-12-31", CUTOFF)
    # Pre-change canonical fixture payloads: preserve historical calculation IDs/replay.
    assert (
        hashlib.sha256(dumps(normalized).encode()).hexdigest()
        == "f6aaedcfc9991945ffcbd1aedf970cce49e892ef8a1aead5c933bec7bc22808d"
    )
    assert diagnostic["cash_flow_per_share"] == "5.000000"
    prior_fields = {key: value for key, value in diagnostic.items() if key != "cash_flow_per_share"}
    assert (
        hashlib.sha256(dumps(prior_fields).encode()).hexdigest()
        == "33a42573c3585cfc29a563dc80248940df98bc4552a5ccbb2333dd0bcbc8ac65"
    )
    assert "compensation_source_tag" not in normalized["assumptions"]
    assert "allocated_compensation_expense_fact" not in diagnostic


@pytest.mark.parametrize("amount,expected", [("-40", "405"), ("20", "465"), ("0", "445")])
def test_optional_financial_reinvestment_is_incremental_signed_and_once(normalization, amount, expected):
    desk, source, bridge = normalization
    before = copy.deepcopy((source, bridge))
    legacy = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    bridge["adjustments"].append(
        {
            "category": "financial_asset_reinvestment",
            "annual_delta_usd": amount,
            "rationale": "Consolidated net lending deployment/release outside the starting CFO/PPE baseline; reconcile operating reclassifications, no lease/funding overlap",
            "evidence_ids": ["assumptions"],
        }
    )
    result = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert result["bridge_version"] == 3
    assert result["financial_asset_reinvestment_usd"] == amount
    assert result["bridged_equity_cash_flow_usd"] == expected
    assert dec(result["adjustments_total_usd"]) == dec(legacy["adjustments_total_usd"]) + dec(amount)
    assert result["historical_provenance"] == legacy["historical_provenance"]
    bridge["adjustments"][3]["annual_delta_usd"] = "10"
    bridge["adjustments"][3]["rationale"] = "Separate net debt funding assumption, not lending income"
    with_funding = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert dec(with_funding["bridged_equity_cash_flow_usd"]) == dec(expected) + 10
    assert source == before[0]


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "missing_core",
        "unknown_category",
        "missing_evidence",
        "future_evidence",
        "blank_rationale",
        "nonfinite",
    ],
)
def test_financial_reinvestment_keeps_category_and_source_guards(normalization, fault):
    desk, source, bridge = normalization
    row = {
        "category": "financial_asset_reinvestment",
        "annual_delta_usd": "-40",
        "rationale": "Synthetic additional consolidated lending investment, outside baseline",
        "evidence_ids": ["finance-assumptions"],
    }
    desk.sources["finance-assumptions"] = {
        "id": "finance-assumptions",
        "source": "SEC EDGAR filing passage",
        "content": "Synthetic consolidated cash lending deployment, not source valuation endorsement",
    }
    bridge["adjustments"].append(row)
    if fault == "duplicate":
        bridge["adjustments"].append(copy.deepcopy(row))
    elif fault == "missing_core":
        bridge["adjustments"].pop(0)
    elif fault == "unknown_category":
        row["category"] = "finance_debt_income"
    elif fault == "missing_evidence":
        row["evidence_ids"] = ["unknown-evidence"]
    elif fault == "future_evidence":
        desk.sources["finance-assumptions"]["available_at"] = "2027-01-01T00:00:00Z"
    elif fault == "blank_rationale":
        row["rationale"] = " "
    else:
        row["annual_delta_usd"] = "NaN"
    with pytest.raises(ValueError):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)


@pytest.mark.parametrize("amount", ["-24", "12", "0"])
@pytest.mark.parametrize("future_compensation", [False, True, "allocated"])
def test_noncommon_cash_applied_once_separately_from_lending_and_future_compensation(
    normalization, amount, future_compensation
):
    desk, source, bridge = normalization
    if future_compensation:
        bridge["compensation_policy"] = {
            "annual_cash_usd": "60",
            "rationale": "Synthetic future service cost",
            "legacy_award_treatment": "Existing awards already reserved, no duplicate charge",
            "evidence_ids": ["assumptions"],
        }
    if future_compensation == "allocated":
        source["content"]["facts"]["AllocatedShareBasedCompensationExpense"] = {
            "USD": [{**source["content"]["facts"][CFO]["USD"][0], "val": 75}]
        }
        source["content"]["fact_taxonomies"] = {"AllocatedShareBasedCompensationExpense": "us-gaap"}
        bridge["compensation_source_tag"] = "AllocatedShareBasedCompensationExpense"
    bridge["adjustments"].extend(
        [
            {
                "category": "financial_asset_reinvestment",
                "annual_delta_usd": "-40",
                "rationale": "Incremental consolidated lending assets outside CFO/PPE, financing separately stated",
                "evidence_ids": ["assumptions"],
            },
            {
                "category": "noncommon_equity_cash_flows",
                "annual_delta_usd": amount,
                "rationale": "Synthetic incremental common attribution; negative removes ownership entitlement, positive only a separately assumed cash reversal/release; historical earnings are not cash and minority retained/terminal claims persist",
                "evidence_ids": ["assumptions"],
            },
        ]
    )
    result = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    expected = dec("425" if future_compensation else "445") - 40 + dec(amount)
    assert result["bridge_version"] == 4 and result["noncommon_equity_cash_flows_usd"] == amount
    assert result["financial_asset_reinvestment_usd"] == "-40"
    assert dec(result["bridged_equity_cash_flow_usd"]) == expected
    assert any(
        "Free-text policy and arithmetic do not independently validate" in note
        for note in result["limitations"]
    )


@pytest.mark.parametrize(
    "fault",
    [
        "duplicate",
        "missing_core",
        "unknown_category",
        "unknown_evidence",
        "future_evidence",
        "blank_rationale",
        "nonfinite",
    ],
)
def test_noncommon_cash_preserves_original_citation_and_category_guards(normalization, fault):
    desk, source, bridge = normalization
    desk.sources["noncommon-source"] = {
        "id": "noncommon-source",
        "source": "SEC EDGAR filing passage",
        "content": "Synthetic ownership/attribution source; not an investment claim",
    }
    row = {
        "category": "noncommon_equity_cash_flows",
        "annual_delta_usd": "-24",
        "rationale": "Conditional common cash attribution, baseline coverage and retained/terminal minority interests reconciled",
        "evidence_ids": ["noncommon-source"],
    }
    bridge["adjustments"].append(row)
    if fault == "duplicate":
        bridge["adjustments"].append(copy.deepcopy(row))
    elif fault == "missing_core":
        bridge["adjustments"].pop(0)
    elif fault == "unknown_category":
        row["category"] = "minority_accounting_earnings_is_cash"
    elif fault == "unknown_evidence":
        row["evidence_ids"] = ["invented"]
    elif fault == "future_evidence":
        desk.sources["noncommon-source"]["published_at"] = "2027-01-01T00:00:00Z"
    elif fault == "blank_rationale":
        row["rationale"] = " "
    else:
        row["annual_delta_usd"] = "NaN"
    with pytest.raises(ValueError):
        normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)


def test_synthetic_preferred_conversion_and_cash_claim_policies_are_distinct(normalization):
    desk, source, base = normalization
    converted = copy.deepcopy(base)
    converted["valuation_shares"] = "100"
    converted["share_rationale"] = (
        "80 dated common plus20 assumed converted preferred; no second preferred cash deduction. Existing employee awards separately reserved."
    )
    converted["financing_and_claims"] = (
        "Synthetic preferred conversion changes denominator; minority retained ownership and terminal entitlement remain. Not a historical source claim."
    )
    converted["adjustments"].append(
        {
            "category": "noncommon_equity_cash_flows",
            "annual_delta_usd": "-10",
            "rationale": "Only conditional minority entitlement; preferred converted into20shares, so no preferred dividend deduction",
            "evidence_ids": ["assumptions"],
        }
    )
    first = normalized_cash_flow(source, "2025-12-31", CUTOFF, converted, desk.sources)
    cash = copy.deepcopy(base)
    cash["financing_and_claims"] = (
        "Preferred stays outside common denominator with20conditional annualcash plus10minority attribution; no capitalized/redemption duplicate, minority retained ownership and terminal claims separately reserved."
    )
    cash["adjustments"].append(
        {
            "category": "noncommon_equity_cash_flows",
            "annual_delta_usd": "-30",
            "rationale": "20conditional cash preferred plus10minority attribution outside baseline; not earnings-as-cash or recurring issuance",
            "evidence_ids": ["assumptions"],
        }
    )
    second = normalized_cash_flow(source, "2025-12-31", CUTOFF, cash, desk.sources)
    assert first["bridged_equity_cash_flow_usd"] == "435" and first["cash_flow_per_share"] == "4.350000"
    assert second["bridged_equity_cash_flow_usd"] == "415" and second["cash_flow_per_share"] == "5.187500"
    assert (
        first["assumptions"]["valuation_shares"] == "100"
        and second["assumptions"]["valuation_shares"] == "80"
    )


def test_noncommon_absence_preserves_approved_financial_asset_v3_payload(normalization):
    import hashlib

    from trader.models import dumps

    desk, source, bridge = normalization
    bridge["adjustments"].append(
        {
            "category": "financial_asset_reinvestment",
            "annual_delta_usd": "-40",
            "rationale": "Synthetic incremental finance asset deployment; not working capital or net funding",
            "evidence_ids": ["assumptions"],
        }
    )
    result = normalized_cash_flow(source, "2025-12-31", CUTOFF, bridge, desk.sources)
    assert result["bridge_version"] == 3 and "noncommon_equity_cash_flows_usd" not in result
    # Payload recorded independently from approved9fc7d06 before adding the new category.
    assert (
        hashlib.sha256(dumps(result).encode()).hexdigest()
        == "9f0135633edd2922ed976a18b3e1eb53a0faf7df92375e832834195228a9353c"
    )


@pytest.mark.parametrize("tool_name", ["inspect_cash_flow", "value_scenarios"])
def test_missing_compensation_policy_is_correctable_without_creating_calculation(normalization, tool_name):
    desk, source, bridge = normalization
    facts = source["content"]["facts"]
    facts["AllocatedShareBasedCompensationExpense"] = {
        "USD": [{**facts["ShareBasedCompensation"]["USD"][0], "val": 75}]
    }
    source["content"]["fact_taxonomies"] = {"AllocatedShareBasedCompensationExpense": "us-gaap"}
    desk.sources[source["id"]] = source
    bridge["compensation_source_tag"] = "AllocatedShareBasedCompensationExpense"
    tool = next(t for t in desk.tools() if t.name == tool_name)
    args = {
        "financial_source_id": source["id"],
        "financial_period_end": "2025-12-31",
        "normalization_bridge": bridge,
    }
    if tool_name == "value_scenarios":
        args.update(
            growth_rates=["0", ".05", ".10"],
            discount_rate=".10",
            terminal_multiples=["10", "15", "20"],
            years=5,
        )
    original = copy.deepcopy((source, bridge))
    rejected = tool.invoke(args)
    assert rejected["available"] is False and rejected["error"] == "compensation_policy_required"
    assert not desk.calculations and (source, bridge) == original
    bridge["compensation_policy"] = {
        "annual_cash_usd": "60",
        "rationale": "Conditional replacement assumption",
        "legacy_award_treatment": "Legacy claims reserved separately",
        "evidence_ids": ["assumptions"],
    }
    corrected = tool.invoke(args)
    assert corrected.get("available") is not False
    if tool_name == "value_scenarios":
        assert corrected["calculation_id"] in desk.calculations
    else:
        assert corrected["cash_flow_per_share"] == "5.312500"
    # A missing policy is correctable; invalid original provenance is still a hard failure.
    source["content"]["fact_taxonomies"]["AllocatedShareBasedCompensationExpense"] = "custom"
    with pytest.raises(ValueError, match="original us-gaap"):
        tool.invoke(args)


def test_finite_cash_is_discounted_once_and_replays_with_diagnostics(normalization):
    from trader.financials import valuation_diagnostics

    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    args = {**_batch_args(source, bridge), "years": 2, "terminal_multiples": ["2", "2", "2"]}
    legacy = tool.invoke(args)
    assert tool.invoke({**args, "finite_cash_adjustments": []}) == legacy
    rows = [
        {
            "year": 1,
            "amount_usd": "-880",
            "rationale": "Incremental first-year payment, not baseline or terminal",
            "evidence_ids": ["assumptions"],
        },
        {
            "year": 2,
            "amount_usd": "968",
            "rationale": "Separate second-year release",
            "evidence_ids": ["assumptions"],
        },
    ]
    result = tool.invoke({**args, "finite_cash_adjustments": rows})
    # -880/80/1.1 + 968/80/1.1**2 = zero; negative year-one cash is valid.
    assert result["base_value"] == legacy["base_value"]
    assert result["calculation_id"] != legacy["calculation_id"]
    assert tool.invoke(result["inputs"]) == result
    diagnostics = valuation_diagnostics(result["inputs"], "10")
    assert diagnostics == valuation_diagnostics(legacy["inputs"], "10")
    adverse = tool.invoke({**args, "finite_cash_adjustments": rows[:1]})
    assert dec(adverse["base_value"]) == dec(legacy["base_value"]) - 10
    changed = valuation_diagnostics(adverse["inputs"], "10")["rows"][0]
    original = diagnostics["rows"][0]
    assert dec(changed["annual_cash_flows_pv"]) == dec(original["annual_cash_flows_pv"]) - 10
    assert dec(changed["required_terminal_multiple"]) > dec(original["required_terminal_multiple"])
    assert dec(changed["terminal_value_fraction"]) > dec(original["terminal_value_fraction"])


@pytest.mark.parametrize(
    "fault",
    ["future", "missing", "empty", "nan", "year", "duplicate", "bridge", "bound", "foreign", "derived"],
)
def test_finite_cash_validation_is_atomic(normalization, fault):
    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    args = _batch_args(source, bridge, [_adjustment_variant(bridge, "capital_expenditure", "-30")])
    row = {
        "year": 1,
        "amount_usd": "-10",
        "rationale": "Separate incremental cash",
        "evidence_ids": ["assumptions"],
    }
    args["finite_cash_adjustments"] = [row]
    if fault == "future":
        desk.sources["assumptions"]["available_at"] = "2099-01-01T00:00:00Z"
    elif fault == "missing":
        row["evidence_ids"] = ["unknown"]
    elif fault == "empty":
        desk.sources["assumptions"]["content"] = ""
    elif fault == "nan":
        row["amount_usd"] = "NaN"
    elif fault == "year":
        row["year"] = 2
    elif fault == "duplicate":
        args["finite_cash_adjustments"].append(copy.deepcopy(row))
    elif fault == "bridge":
        args.pop("normalization_bridge")
    elif fault == "foreign":
        desk.sources["assumptions"]["url"] = (
            "https://www.sec.gov/Archives/edgar/data/2/000000000226000001/fixture.htm"
        )
    elif fault == "derived":
        desk.sources["assumptions"]["original_source"] = False
    else:
        args["finite_cash_adjustments"] *= 21
    with pytest.raises(ValueError):
        tool.invoke(args)
    assert not desk.calculations


def test_finite_cash_batch_retains_standalone_inputs_and_rejects_bad_sibling(normalization):
    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    variant = _adjustment_variant(bridge, "capital_expenditure", "-30")
    args = _batch_args(source, bridge, [variant])
    args["finite_cash_adjustments"] = [
        {
            "year": 1,
            "amount_usd": "-88",
            "rationale": "Finite cash separate from normalized capex",
            "evidence_ids": ["assumptions"],
        }
    ]
    result = tool.invoke(args)
    for saved in list(desk.calculations.values()):
        assert saved["inputs"]["finite_cash_adjustments"] == args["finite_cash_adjustments"]
        assert tool.invoke(saved["inputs"]) == saved
    before = copy.deepcopy(desk.calculations)
    args["normalization_alternatives"].append(
        _adjustment_variant(bridge, "cash_taxes", "20", evidence="missing")
    )
    with pytest.raises(ValueError):
        tool.invoke(args)
    assert desk.calculations == before
    tampered = copy.deepcopy(result["inputs"])
    tampered["finite_cash_adjustments"][0]["amount_usd"] = "-89"
    assert tool.invoke(tampered)["calculation_id"] != result["calculation_id"]


def test_valuation_must_cite_distinct_finite_cash_evidence(normalization):
    desk, source, bridge = normalization
    finite_source = copy.deepcopy(desk.sources["assumptions"])
    finite_source["id"] = "finite-payment-original"
    desk.sources[finite_source["id"]] = finite_source
    args = _batch_args(source, bridge)
    args["finite_cash_adjustments"] = [
        {
            "year": 1,
            "amount_usd": "-88",
            "rationale": "Incremental finite payment",
            "evidence_ids": [finite_source["id"]],
        }
    ]
    result = next(t for t in desk.tools() if t.name == "value_scenarios").invoke(args)
    report = {
        **{key: result[key] for key in ("calculation_id", "bear_value", "base_value", "bull_value")},
        "method": "Conditional finite cash model; source provenance is not economic approval",
        "assumptions": ["Unresolved minority entitlement remains a material gap"],
        "sensitivity": "Finite cash payment excluded from terminal cash",
        "margin_of_safety": "Unproven",
        "evidence_ids": [source["id"], "assumptions"],
    }
    with pytest.raises(ValueError, match="finite cash adjustment evidence"):
        desk.validate(Valuation, report)
    report["evidence_ids"].append(finite_source["id"])
    assert desk.validate(Valuation, report)["normalization_review"] is None
    assert desk.validate(Valuation, report)["base_value"] == result["base_value"]


def test_finite_cash_evaluation_requires_provenance_and_report_citations(normalization):
    desk, source, bridge = normalization
    finite_source = copy.deepcopy(desk.sources["assumptions"])
    finite_source["id"] = "finite-payment-original"
    desk.sources[finite_source["id"]] = finite_source
    args = _batch_args(source, bridge)
    args["finite_cash_adjustments"] = [
        {
            "year": 1,
            "amount_usd": "-88",
            "rationale": "Separate finite cash payment",
            "evidence_ids": [finite_source["id"]],
        }
    ]
    calc = next(t for t in desk.tools() if t.name == "value_scenarios").invoke(args)
    case = json.loads(Path("evaluations/baseline-v1.json").read_text())["cases"][0]
    candidate = json.loads(Path("tests/fixtures/evaluation/recording.json").read_text())["cases"][case["id"]]
    case["inputs"]["sources"] = list(desk.sources.values())
    case["expected"].update(required_evidence_ids=[source["id"]], cash_flow_per_share="5.000000")
    candidate["sources"] = []
    for report in [candidate["decision"], *candidate["reports"].values()]:
        report["evidence_ids"] = [source["id"], "assumptions", finite_source["id"]]
    valuation = candidate["reports"]["valuation"]
    valuation.update({key: calc[key] for key in ("calculation_id", "bear_value", "base_value", "bull_value")})
    candidate["calculations"] = {calc["calculation_id"]: calc}
    assert score(case, candidate)["acceptance"] == "pending_human_review"
    valuation["evidence_ids"].remove(finite_source["id"])
    assert "unverified_finite_cash_evidence" in score(case, candidate)["failures"]
    valuation["evidence_ids"].append(finite_source["id"])
    calc["inputs"]["finite_cash_adjustments"][0]["year"] = 2
    assert "unverified_financial_provenance" in score(case, candidate)["failures"]
    calc["inputs"]["finite_cash_adjustments"][0]["year"] = 1
    case["inputs"]["sources"][-1]["original_source"] = False
    assert "unverified_financial_provenance" in score(case, candidate)["failures"]


def test_schedule_applies_once_to_custom_calculation_and_survives_replay(normalization):
    from trader.research_team import check_normalization

    desk, source, bridge = normalization
    tool = next(item for item in desk.tools() if item.name == "value_scenarios")
    args = {**_batch_args(source, bridge), "years": 2, "terminal_multiples": ["2"] * 3}
    before = tool.invoke(args)
    payment = {
        "year": 1,
        "amount_usd": "-88",
        "rationale": "Dated equity commitment",
        "evidence_ids": ["assumptions"],
    }
    plan = desk.starting_valuation = {"scheduled_investments": [payment]}
    result = tool.invoke(args)
    assert dec(result["base_value"]) == dec(before["base_value"]) - 1
    assert tool.invoke(result["inputs"]) == result
    check_normalization(plan, result["inputs"])
    with pytest.raises(ValueError, match="dated equity"):
        check_normalization(plan, before["inputs"])
    with pytest.raises(ValueError, match="separate sources"):
        check_normalization(
            plan,
            {
                **result["inputs"],
                "normalization_bridge": {
                    "adjustments": [
                        {
                            "category": "financial_asset_reinvestment",
                            "annual_delta_usd": "-88",
                            "evidence_ids": ["assumptions"],
                        }
                    ]
                },
            },
        )
    assert not tool.invoke({**args, "finite_cash_adjustments": [payment, payment]})["available"]
    with pytest.raises(ValueError, match="stale annual"):
        check_normalization(
            {
                "share_basis": {
                    "annual": bridge["valuation_shares"],
                    "valuation_shares": "79",
                    "date": "2026-10-30",
                }
            },
            before["inputs"],
        )
