"""One source-bound valuation tail from completed current-refresh prerequisites.

This is ordinary prerequisite continuation, not another full refresh or renewed
acceptance. The immediate canceled parent's reports retain their original dates.
"""

import copy
import json
from datetime import timedelta

from .models import dt, now
from .paper_dispatch import fingerprint
from .research_manifest import run_directory

MODE = "refresh_prerequisites"
ROLES = ("business", "catalysts")


def report_bindings(data):
    from .research_continuation import _require

    bound = {}
    for role in ROLES:
        report = data["reports"].get(role)
        _require(
            isinstance(report, dict) and isinstance(report.get("evidence_ids"), list),
            "Prerequisite citation list missing",
        )
        citations = {}
        for identifier in report["evidence_ids"]:
            _require(
                isinstance(identifier, str) and identifier in data["sources"], "Prerequisite source missing"
            )
            citations[identifier] = fingerprint(data["sources"][identifier])
        bound[role] = {
            "report_sha256": fingerprint(report),
            "dependencies_sha256": fingerprint(data["report_dependencies"].get(role)),
            "source_sha256": citations,
        }
    return bound


def export_prerequisite_bundle(root, reference, store):
    from .research_continuation import (
        _export_parent_bundle,
        _read,
        _require,
        _verify_ancestor_claim,
        validate_parent_state,
    )
    from .research_refresh import SCHEMA, historical_inputs

    core = _export_parent_bundle(root, reference, store, allow_continuation=True)
    context = core["manifest"]["context"]
    descriptor = context.get("continuation", {})
    _require(descriptor.get("mode") == "current_refresh", "Tail requires a canceled current refresh")
    ancestor = json.loads(_read(run_directory(root, reference["run_key"]) / "continuation.json"))
    _require(ancestor.get("schema") == SCHEMA, "Tail cannot chain another prerequisite tail")
    _require("refresh_after_prerequisites" not in ancestor, "A refresh bridge cannot have descendants")
    historical_inputs(ancestor)  # Existing bounded refresh ancestry; no extra repeat.
    validate_parent_state(store, root, ancestor)
    _require(
        descriptor
        == {"mode": "current_refresh", "parent": ancestor["parent"], "bundle_sha256": fingerprint(ancestor)},
        "Prerequisite parent source bundle differs",
    )
    authorization, claim = _verify_ancestor_claim(store, reference, core, ancestor)
    receipts = {
        role: store.get(f"research_stage_receipt:{reference['run_key']}:{role}", "research_stage_receipt")
        for role in ROLES
    }
    core.update(
        ancestor_bundle=ancestor,
        ancestor_authorization=authorization,
        ancestor_claim=claim,
        refresh_prerequisites={
            "stage_receipts": receipts,
            "evidence_delta_sha256": fingerprint(ancestor["evidence_delta"]),
            "report_bindings": report_bindings(core["snapshot"]["desk"]),
        },
    )
    core["artifact_sha256"] = {
        k: fingerprint(v) for k, v in core.items() if k not in {"schema", "parent", "artifact_sha256"}
    }
    validate_prerequisites(core)
    return core


def validate_prerequisites(bundle, context=None, cfg=None, current=None, current_snapshot=None):
    from .research_continuation import SCHEMA, _require
    from .research_refresh import SCHEMA as REFRESH_SCHEMA
    from .research_refresh import historical_inputs, validate_refresh_bundle

    current = current or now()
    parent, reference = bundle["manifest"]["context"], bundle["parent"]
    ancestor = bundle["ancestor_bundle"]
    marker = bundle["refresh_prerequisites"]
    required = {
        "schema",
        "parent",
        "manifest",
        "snapshot",
        "receipt",
        "spend",
        "terminal",
        "journal_tables_sha256",
        "artifact_sha256",
        "ancestor_bundle",
        "ancestor_claim",
        "ancestor_authorization",
        "refresh_prerequisites",
    }
    _require(
        set(bundle) == required | ({"reconciliation"} if "reconciliation" in bundle else set()),
        "Unexpected prerequisite bundle fields",
    )
    _require(
        bundle["schema"] == SCHEMA and ancestor.get("schema") == REFRESH_SCHEMA, "Wrong prerequisite schema"
    )
    historical_inputs(ancestor)
    _require(
        parent.get("continuation")
        == {"mode": "current_refresh", "parent": ancestor["parent"], "bundle_sha256": fingerprint(ancestor)}
        and bundle["terminal"] == {"reference": reference, "status": "canceled"},
        "Only one canceled current-refresh prerequisite tail is permitted",
    )
    _require(
        set(marker) == {"stage_receipts", "evidence_delta_sha256", "report_bindings"}
        and set(marker["stage_receipts"]) == set(ROLES),
        "Exact completed prerequisite receipts required",
    )
    _require(
        marker["evidence_delta_sha256"] == fingerprint(ancestor["evidence_delta"]),
        "Prerequisite evidence delta changed",
    )
    data = bundle["snapshot"]["desk"]
    _require(
        marker["report_bindings"] == report_bindings(data), "Prerequisite report/source bindings changed"
    )
    _require(not data.get("correction"), "Correcting prerequisites cannot be reused")
    for role, next_stage in zip(ROLES, ("catalysts", "valuation"), strict=True):
        receipt = marker["stage_receipts"][role]
        key = f"research_stage_receipt:{reference['run_key']}:{role}"
        _require(
            isinstance(receipt, dict)
            and receipt.get("run_key") == reference["run_key"]
            and receipt.get("manifest_hash") == reference["manifest_hash"]
            and receipt.get("stage") == role
            and receipt.get("receipt") == {"status": "next", "next_stage": next_stage, "receipt_ref": key},
            "Completed prerequisite receipt differs",
        )
        _require(
            role in data["reports"] and role in data["report_times"] and role in data["report_dependencies"],
            "Completed prerequisite report missing",
        )
        _require(
            dt(parent["current_timestamp"])
            <= dt(data["report_times"][role])
            <= dt(receipt["recorded_at"])
            <= dt(bundle["receipt"]["closed_at"]),
            "Prerequisite report was not completed in this refresh",
        )
    if context is not None:
        _require(
            context.get("quote") == parent.get("quote")
            and context.get("research_reference") == parent.get("research_reference"),
            "Prerequisite reference changed",
        )
        # Revalidate the original refresh's exact evidence cutoff, provenance and
        # live portfolio; this does not relabel historical evidence as new.
        validate_refresh_bundle(
            ancestor,
            parent,
            fingerprint(ancestor),
            experiment_id=bundle["manifest"]["binding"]["experiment_id"],
            cfg=cfg,
            current=current,
            current_snapshot=current_snapshot,
        )
        _require(
            all(
                timedelta(0)
                <= current - dt(data["report_times"][role])
                < timedelta(hours=cfg.research_cache_hours)
                for role in ROLES
            ),
            "Prerequisite report stale or future",
        )


def imported_lineage(bundle):
    """Retain exact historical indexing and delta labels, without prior acceptance."""
    old = bundle["snapshot"]["desk"]["continuation"]["parent_lineage"]
    return {
        **{
            key: copy.deepcopy(old[key])
            for key in (
                "historical_reports",
                "historical_report_times",
                "previous_decision",
                "analytical_addendum",
                "historical_input_reference",
                "historical_input_bundle_sha256",
            )
            if key in old
        },
        "historical_calculation_ids": copy.deepcopy(old["historical_calculation_ids"]),
        "delta": copy.deepcopy(bundle["ancestor_bundle"]["evidence_delta"]),
        "prerequisite_receipts": copy.deepcopy(bundle["refresh_prerequisites"]["stage_receipts"]),
        "status": "completed_current_refresh_prerequisites_unaccepted_tail_required",
        "instruction": "Business and catalyst reports completed in the immediate canceled refresh are reused with unchanged dates, citations and gaps. They are not investment acceptance. Complete fresh valuation, independent critique and final lead; preserve the original evidence cutoff and reassess material contradictory evidence. No order or publication authority.",
    }
