"""The price test every purchase must pass, applied when research ends and again before an order."""

from decimal import ROUND_DOWN

from .claims import claim_gaps
from .financials import normalization_supported
from .models import dec

# Someone looked and could not settle these, so a stated worst case is meaningful.
BOUNDABLE = {"not_disclosed_in_inspected_sources", "unsupported_treatment"}


def purchase_limit(valuation, margin):
    """Most that may be paid: base value, less every open item's worst case, less the safety margin."""
    worst = sum((dec(item["worst_case_usd_per_share"]) for item in valuation.get("open_items") or []), dec(0))
    return ((dec(valuation["base_value"]) - worst) * (1 - margin)).quantize(dec("0.01"), rounding=ROUND_DOWN)


def unbounded_claims(valuation):
    """Ownership claims that are neither settled nor covered by a stated worst case."""
    covered = {item.get("claim") for item in valuation.get("open_items") or []}
    return [
        gap for gap in claim_gaps(valuation) if gap["status"] not in BOUNDABLE or gap["claim"] not in covered
    ]


def review_complete(critique, sources):
    """A critique with nothing unresolved, citing only evidence we kept."""
    refs = critique.get("evidence_ids") if isinstance(critique, dict) else None
    return (
        isinstance(refs, list)
        and bool(refs)
        and all(isinstance(ref, str) and ref in sources for ref in refs)
        and critique.get("unresolved_material_gaps") is False
    )


def purchase_objections(valuation, critique, limit_price, margin, sources):
    """Reasons this research does not support buying at limit_price. Empty means it does."""
    reasons = []
    if not valuation.get("calculation_id") or not valuation.get("base_value"):
        reasons.append("Research has no calculated valuation")
    if not normalization_supported(valuation):
        reasons.append("Valuation normalization review is missing or unresolved")
    if unbounded_claims(valuation):
        reasons.append("Valuation claim coverage is unreviewed or unresolved")
    if any(item["worst_case_usd_per_share"] is None for item in valuation.get("open_items") or []):
        reasons.append("An open valuation item has no worst-case amount")
    if not review_complete(critique, sources):
        reasons.append("Adversarial review is missing, unresolved or lacks retained evidence")
    if not reasons:
        limit = purchase_limit(valuation, margin)
        if dec(limit_price) > limit:
            reasons.append(f"Price is above the research purchase limit of ${limit}")
    return reasons
