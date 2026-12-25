"""The price test that decides every purchase, applied when research ends and again before an order.

Analysts supply numbers; this code makes the call. Something nobody could put a number on lowers
the price we will pay by a standard allowance. It never stops the decision, because no filing
settles every question and a rule that waits for that never buys anything.
"""

from decimal import ROUND_DOWN, ROUND_UP, InvalidOperation

from .claims import claim_gaps, stress_amount
from .financials import cash_flow_reviewed
from .models import ZERO, dec

CENT = dec("0.01")


def critique_usable(critique, sources):
    """A critique that cites only evidence we kept."""
    refs = critique.get("evidence_ids") if isinstance(critique, dict) else None
    return isinstance(refs, list) and bool(refs) and all(isinstance(r, str) and r in sources for r in refs)


def earlier_flags(valuation, critique):
    """Reports saved under the earlier rules that did not declare themselves resolved."""
    review = valuation.get("normalization_review")
    return any(
        isinstance(report, dict) and report.get("unresolved_material_gaps", False) is not False
        for report in (review, critique)
    )


def without_earlier_flags(valuation, critique):
    """The same reports judged on their numbers alone, to see what today's rule makes of them."""
    valuation = dict(valuation or {})
    if isinstance(valuation.get("normalization_review"), dict):
        valuation["normalization_review"] = {
            k: v for k, v in valuation["normalization_review"].items() if k != "unresolved_material_gaps"
        }
    if isinstance(critique, dict):
        critique = {k: v for k, v in critique.items() if k != "unresolved_material_gaps"}
    return valuation, critique


def purchase_stops(valuation, critique, sources):
    """Facts that rule a purchase out at any price. Doubt is not one of them; it is priced below."""
    stops = []
    if earlier_flags(valuation, critique):
        # Those reports were written to a question nobody could answer; only fresh research may buy.
        stops.append("Research was saved as unresolved under the earlier rules")
    if not valuation.get("calculation_id") or not valuation.get("base_value"):
        stops.append("Research has no calculated valuation")
    elif not cash_flow_reviewed(valuation):
        stops.append("Valuation has no cash-flow review")
    if not critique_usable(critique, sources):
        stops.append("Adversarial review is missing or lacks retained evidence")
    elif critique.get("thesis_broken") is True:
        stops.append("The critic found the thesis already broken")
    return stops


def deductions(valuation, critique, allowance):
    """Every amount taken off base value: stated by an analyst, or the standard allowance."""
    standard = (dec(valuation["base_value"]) * allowance).quantize(CENT, rounding=ROUND_UP)
    rows = []
    seen = set()
    for origin, items in (
        ("valuation", valuation.get("open_items")),
        ("critic", (critique or {}).get("value_reductions")),
    ):
        for item in items or []:
            stated = stress_amount(item)
            # An identical estimate copied into either report is one charge. Similar labels,
            # common citations or matching claims alone do not establish economic overlap.
            identity = (
                item["issue"].strip(),
                item.get("claim"),
                stated,
                (item.get("basis") or "").strip(),
                tuple(sorted(item.get("evidence_ids") or [])),
            )
            if identity[3] and identity[4]:
                if identity in seen:
                    continue
                seen.add(identity)
            rows.append(
                {
                    "issue": item["issue"],
                    "from": origin,
                    "claim": item.get("claim"),
                    "usd_per_share": str(standard if stated is None else stated),
                    "stated": stated is not None,
                }
            )
    covered = {row["claim"] for row in rows}
    rows.extend(
        {
            "issue": f"{gap['claim']}: {gap['status']}",
            "from": "ownership",
            "claim": gap["claim"],
            "usd_per_share": str(standard),
            "stated": False,
        }
        for gap in claim_gaps(valuation)
        if gap["claim"] not in covered
    )
    return rows


def bear_comparisons(valuation, calculations):
    """Find cited, like-for-like cash sensitivities. Diagnostics only, never an automatic rebate."""
    chosen = calculations.get((valuation or {}).get("calculation_id"))
    if not chosen:
        return []
    inputs = chosen.get("inputs") or {}
    axes = (
        "years",
        "discount_rate",
        "growth_rates",
        "terminal_multiples",
        "financial_period_end",
        "financial_source_id",
    )
    if any(inputs.get(k) is None for k in axes):
        return []
    comparisons = []
    for index, item in enumerate(valuation.get("open_items") or [], 1):
        amount = stress_amount(item)
        if not amount:
            continue
        for key, variant in calculations.items():
            if key not in item.get("basis", ""):
                continue
            other = variant.get("inputs") or {}
            if any(inputs[k] != other.get(k) for k in axes):
                continue
            if dec(chosen["base_value"]) - dec(variant["base_value"]) != amount:
                continue
            bear_loss = dec(chosen["bear_value"]) - dec(variant["bear_value"])
            if bear_loss != amount:
                comparisons.append(
                    {
                        "open_item": index,
                        "calculation_id": key,
                        "base_loss": str(amount),
                        "bear_loss": str(bear_loss),
                    }
                )
    return comparisons


def stress_summary(test, valuation):
    """Describe a saved test without repricing it or changing its decision."""
    rows = test.get("deductions") or []
    if not rows or not test.get("base_value"):
        return {}
    total = sum((dec(row["usd_per_share"]) for row in rows), ZERO)
    remaining = dec(test["base_value"]) - total
    bear = (valuation or {}).get("bear_value")
    return {
        "total": str(total),
        "remaining": str(remaining),
        "below_bear": bear is not None and remaining < dec(bear),
        "largest": max(rows, key=lambda row: dec(row["usd_per_share"])),
    }


def weighted_scenarios(valuation, rows, weights):
    """The joint stress and the saved bear are alternative downside estimates.

    Stated incremental losses belong to the joint path. Keep standard allowances for
    unquantified exposures in every path. The shareholder loss is capped at equity.
    """
    bear, base, bull = (dec(valuation[k]) for k in ("bear_value", "base_value", "bull_value"))
    if not bear <= base <= bull or base <= ZERO:
        raise ValueError("Invalid valuation order")
    reserve = sum((dec(r["usd_per_share"]) for r in rows if not r["stated"]), ZERO)
    stresses = sum((dec(r["usd_per_share"]) for r in rows if r["stated"]), ZERO)
    values = {
        "downside": max(ZERO, min(bear, base - stresses) - reserve),
        "base": max(ZERO, base - reserve),
        "upside": max(ZERO, bull - reserve),
    }
    probabilities = weights.model_dump()
    expected = sum((values[key] * weight for key, weight in probabilities.items()), ZERO)
    return {
        "weights": weights.model_dump(mode="json"),
        "values": {key: str(value) for key, value in values.items()},
        "reserve": str(reserve),
        "expected_value": str(expected),
    }


def price_test(valuation, critique, price, cfg, sources):
    """Whether research supports buying at price, with every number behind the answer.

    Apply the margin once to either stressed or weighted equity. An open question without a
    figure, or an ownership claim nobody settled, costs unquantified_risk_allowance of base value.
    """
    valuation = valuation or {}
    stops = purchase_stops(valuation, critique, sources)
    result = {
        "price": None if price is None else str(price),
        "base_value": None,
        "deductions": [],
        "margin_of_safety": str(cfg.buy_margin_of_safety),
        "limit": None,
        "stops": stops,
        "passes": False,
    }
    if valuation.get("calculation_id") and valuation.get("base_value"):
        rows = deductions(valuation, critique, cfg.unquantified_risk_allowance)
        left = dec(valuation["base_value"]) - sum((dec(row["usd_per_share"]) for row in rows), ZERO)
        result.update(base_value=valuation["base_value"], deductions=rows)
        if cfg.scenario_weights is not None:
            try:
                scenarios = weighted_scenarios(valuation, rows, cfg.scenario_weights)
            except (KeyError, ValueError, InvalidOperation):
                stops.append("Weighted pricing requires finite ordered bear, base and bull values")
                return result
            result["scenarios"] = scenarios
            left = dec(scenarios["expected_value"])
        limit = (max(left, ZERO) * (1 - cfg.buy_margin_of_safety)).quantize(CENT, rounding=ROUND_DOWN)
        result["limit"] = str(limit)
        result["passes"] = not stops and price is not None and dec(price) <= limit
    return result


def purchase_objections(valuation, critique, limit_price, cfg, sources):
    """Reasons this research does not support buying at limit_price. Empty means it does."""
    test = price_test(valuation, critique, limit_price, cfg, sources)
    reasons = list(test["stops"])
    if not reasons and not test["passes"]:
        reasons.append(f"Price is above the research purchase limit of ${test['limit']}")
    return reasons


def unsupported_purchase(result, cfg):
    """Why a finished research result must not buy at its own limit. Empty for anything else."""
    decision = result["decision"]
    if decision["action"] not in {"BUY", "ADD"}:
        return []
    sources = {source["id"] for source in result["evidence"]["sources"]}
    return purchase_objections(
        result.get("valuation") or {}, result.get("critique"), decision["limit_price"], cfg, sources
    )
