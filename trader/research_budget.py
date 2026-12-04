"""Standing research budget: one operator approval that later runs draw down.

Writes the same funding record the existing funding gate reads. It adds no new
admission path: every run still passes the gate, the per-run cap and the daily
cap. The budget ends when it is spent or reaches its end date.
"""

import json
import re
from datetime import timedelta
from decimal import DecimalException

from .models import dec, dt, dumps, now
from .paper_dispatch import _funding_gate, fingerprint

MAX_DAYS = 31
FIELDS = {
    "usd",
    "valid_until",
    "available_usd",
    "buffer_usd",
    "observed_at",
    "evidence_sha256",
    "exclusive_account_use_evidence_sha256",
    "verified_by",
    "approved_by",
    "account_id",
    "project_id",
}
# The daily cap is a separate control; reaching it today does not make a budget invalid.
DAILY = "daily allowance cannot fund full capped run"


class _Proposed:
    """Read-only view of the ledger with a proposed funding record in place of the saved one."""

    def __init__(self, store, funding):
        self._store, self._funding = store, funding

    def get(self, key, kind="state", scope=None):
        if (key, kind, scope) == ("confirmed", "research_funding", "global"):
            return self._funding
        return self._store.get(key, kind, scope)

    def __getattr__(self, name):
        return getattr(self._store, name)


def _amount(request, name):
    try:
        value = dec(request[name])
    except (DecimalException, TypeError, ValueError) as exc:
        raise ValueError(f"{name} is not a valid amount") from exc
    if isinstance(request[name], bool) or not value.is_finite():
        raise ValueError(f"{name} is not a valid amount")
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def approve_budget(store, cfg, request, *, current=None):
    """Record an operator-approved research budget, replacing any earlier one."""
    current = current or now()
    if not isinstance(request, dict) or set(request) != FIELDS:
        raise ValueError("Budget request must have exactly these fields: " + ", ".join(sorted(FIELDS)))
    for name in ("verified_by", "approved_by", "account_id", "project_id"):
        if not isinstance(request[name], str) or not request[name].strip():
            raise ValueError(f"{name} must be a non-empty string")
    for name in ("evidence_sha256", "exclusive_account_use_evidence_sha256"):
        if not isinstance(request[name], str) or re.fullmatch(r"[0-9a-f]{64}", request[name]) is None:
            raise ValueError(f"{name} must be a sha256 hex digest")
    usd, available, buffer = (_amount(request, n) for n in ("usd", "available_usd", "buffer_usd"))
    if buffer < 10:
        raise ValueError("buffer_usd is below the reviewed minimum of 10")
    if usd > available - buffer:
        raise ValueError("Budget exceeds confirmed credit after the buffer")
    if usd < cfg.research_max_cost_usd:
        raise ValueError("Budget cannot fund one full run at the per-run cap")
    observed, valid_until = dt(request["observed_at"]), dt(request["valid_until"])
    if not timedelta(0) <= current - observed <= timedelta(minutes=30):
        raise ValueError("Credit must have been observed within the last 30 minutes")
    if valid_until <= current + timedelta(seconds=cfg.research_max_seconds):
        raise ValueError("valid_until is too soon to fund a run")
    if valid_until > current + timedelta(days=MAX_DAYS):
        raise ValueError(f"valid_until may be at most {MAX_DAYS} days ahead")
    baseline = dict(
        store.db.execute(
            "SELECT key,body FROM documents WHERE scope='global' AND kind='research_spend' ORDER BY key"
        )
    )
    funding = {
        "basis": "provider_confirmed_available_credit",
        "available_usd": available,
        "buffer_usd": buffer,
        "account_id": request["account_id"],
        "project_id": request["project_id"],
        "verified_by": request["verified_by"],
        "observed_at": observed,
        "expires_at": valid_until,
        "spending_sha256": fingerprint(sorted(baseline.items())),
        "evidence_sha256": request["evidence_sha256"],
        "allocation": {
            "id": "standing-" + current.date().isoformat(),
            "status": "operator_approved",
            "usd": usd,
            "approved_at": current,
            "approved_by": request["approved_by"],
            "valid_until": valid_until,
            "account_id": request["account_id"],
            "project_id": request["project_id"],
            "funding_evidence_sha256": request["evidence_sha256"],
            "spending_baseline": baseline,
            "exclusive_account_use_evidence_sha256": request["exclusive_account_use_evidence_sha256"],
        },
    }
    # Round-trip through storage form so the gate judges exactly what would be saved.
    saved = json.loads(dumps(funding))
    reason = _funding_gate(_Proposed(store, saved), cfg, current)
    if reason == "unresolved model charge":
        raise ValueError("Every earlier research charge must be settled before a budget is approved")
    if reason not in (None, DAILY):
        raise ValueError("Funding gate refuses this budget: " + reason)
    previous = store.get("confirmed", "research_funding", scope="global") or {}
    store.put("confirmed", funding, "research_funding", scope="global")
    store.log(
        "research_budget_approved",
        {
            "allocation_id": funding["allocation"]["id"],
            "usd": usd,
            "valid_until": valid_until,
            "available_usd": available,
            "buffer_usd": buffer,
            "approved_by": request["approved_by"],
            "evidence_sha256": request["evidence_sha256"],
            "baseline_rows": len(baseline),
            "replaced_allocation_id": (previous.get("allocation") or {}).get("id"),
        },
    )
    return saved


def budget_status(store, current=None):
    """What is left of the approved budget, or None when there is none."""
    current = current or now()
    funding = store.get("confirmed", "research_funding", scope="global")
    allocation = (funding or {}).get("allocation")
    if not allocation:
        return None
    baseline = allocation["spending_baseline"]
    spent = sum(
        (
            dec(json.loads(body)["usd"])
            for key, body in store.db.execute(
                "SELECT key,body FROM documents WHERE scope='global' AND kind='research_spend'"
            )
            if key not in baseline
        ),
        dec(0),
    )
    approved = dec(allocation["usd"])
    return {
        "allocation_id": allocation["id"],
        "approved_usd": approved,
        "spent_usd": spent,
        "remaining_usd": approved - spent,
        "valid_until": allocation["valid_until"],
        "expired": dt(allocation["valid_until"]) <= current,
    }
