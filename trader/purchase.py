"""The price test that decides every purchase, applied when research ends and again before an order.

Analysts supply numbers; this code makes the call. Something nobody could put a number on lowers
the price we will pay by a standard allowance. It never stops the decision, because no filing
settles every question and a rule that waits for that never buys anything.
"""

from decimal import ROUND_DOWN, ROUND_UP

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
    for origin, items in (
        ("valuation", valuation.get("open_items")),
        ("critic", (critique or {}).get("value_reductions")),
    ):
        for item in items or []:
            stated = stress_amount(item)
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


def price_test(valuation, critique, price, cfg, sources):
    """Whether research supports buying at price, with every number behind the answer.

    limit = (base value - every deduction) x (1 - safety margin). An open question without a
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
        limit = (max(left, ZERO) * (1 - cfg.buy_margin_of_safety)).quantize(CENT, rounding=ROUND_DOWN)
        result.update(base_value=valuation["base_value"], deductions=rows, limit=str(limit))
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
