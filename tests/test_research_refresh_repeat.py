"""A canceled refresh can fund one new identity without reusing partial reports."""

import copy
import sqlite3
from datetime import timedelta

import pytest
from test_research_refresh import completed, composed, parent, refresh, synthesis  # noqa: F401
from test_research_team import Evidence

from trader.models import dec, dumps, now
from trader.paper_dispatch import fingerprint
from trader.research_continuation import (
    accounted_ancestry_cost,
    import_into_desk,
    validate_bundle,
    validate_parent_state,
)
from trader.research_continuation_authority import check_continuation
from trader.research_journal import Journal
from trader.research_manifest import run_directory, runtime_fingerprint
from trader.research_refresh import export_refresh_bundle
from trader.research_team import Budget, ResearchDesk


@pytest.fixture
def canceled_refresh(refresh):  # noqa: F811
    store, root, cfg, historical, context = refresh
    binding = {
        "run_key": context["run_key"],
        "experiment_id": store.scope,
        "config_sha256": fingerprint(cfg),
        "context_sha256": fingerprint(context),
        "code_sha256": runtime_fingerprint(),
    }
    reference = {"run_key": context["run_key"], "manifest_hash": fingerprint(binding)}
    directory = run_directory(root, context["run_key"])
    directory.mkdir(mode=0o700)
    (directory / "manifest.json").write_text(dumps({"binding": binding, "context": context}))
    (directory / "continuation.json").write_text(dumps(historical))
    (directory / "continuation.json").chmod(0o600)
    authority = {
        "parent": historical["parent"],
        "bundle_sha256": fingerprint(historical),
        "child_run_key": context["run_key"],
        "experiment_id": store.scope,
        "config_sha256": fingerprint(cfg),
        "context_sha256": fingerprint(context),
        "code_sha256": runtime_fingerprint(),
        "max_cost_usd": str(cfg.research_max_cost_usd),
        "max_combined_cost_usd": str(accounted_ancestry_cost(historical) + cfg.research_max_cost_usd),
        "approved_by": "fixture",
        "approved_at": now().isoformat(),
        "expires_at": (now() + timedelta(hours=1)).isoformat(),
    }
    store.put(context["run_key"], authority, "research_continuation_authorization")
    check_continuation(cfg, store, root, context, consume=True)
    desk = ResearchDesk(
        cfg,
        Evidence(),
        context,
        copy.deepcopy(historical["snapshot"]["desk"]["companies"]["ACME"]),
        Budget(cfg),
        None,
    )
    import_into_desk(desk, historical)
    desk.reports = {"business": {"partial": "NOT accepted or reusable"}}
    snapshot = desk.checkpoint()
    snapshot["budget"]["models"] = 1
    snapshot["budget"]["reserved"] = "0.212275"
    snapshot["budget"]["events"].append(["model_cost", {"estimated_usd": "0.212275"}])
    receipt = {
        "status": "settled",
        "unknown_total": False,
        "outcome": "aborted_accounted",
        "run_key": context["run_key"],
        "manifest_hash": reference["manifest_hash"],
        "spend_key": "refresh-spend",
        "known_usd": "0.212275",
        "settlement_usd": "0.212275",
        "operation_key": None,
        "closed_at": now().isoformat(),
    }
    journal = Journal(directory / "operations.sqlite", binding)
    with journal.lease():
        journal.save_state(snapshot)
        journal.record_accounting_receipt(receipt)
    store.put(
        "refresh-spend",
        {
            "status": "settled",
            "unknown_total": False,
            "outcome": "aborted_accounted",
            "run_key": context["run_key"],
            "experiment_id": store.scope,
            "usd": "0.212275",
            "config_sha256": binding["config_sha256"],
            "accounting_receipt_sha256": fingerprint(receipt),
        },
        "research_spend",
        scope="global",
    )
    store.put(
        context["run_key"], {"reference": reference, "status": "canceled"}, "research_workflow_terminal"
    )
    for kind in ("research_workflow", "research_workflow_submission"):
        store.put(context["run_key"], reference, kind)
    delta = copy.deepcopy(historical["evidence_delta"])
    delta["as_of"] = now().isoformat()
    return store, root, cfg, historical, reference, delta


def test_repeat_preserves_claim_cost_and_imports_only_completed_inputs(canceled_refresh):
    store, root, cfg, historical, reference, delta = canceled_refresh
    oldclaim = copy.deepcopy(store.get(historical["parent"]["run_key"], "research_continuation_consumed"))
    bundle = export_refresh_bundle(root, reference, store, delta)
    assert "completion" not in bundle and bundle["repeat_of"] == historical["parent"]
    assert accounted_ancestry_cost(bundle) == accounted_ancestry_cost(historical) + dec("0.212275")
    validate_parent_state(store, root, bundle)
    context = copy.deepcopy(bundle["manifest"]["context"])
    context.update(
        run_key="one-repeat",
        current_timestamp=now().isoformat(),
        continuation={"mode": "current_refresh", "parent": reference, "bundle_sha256": fingerprint(bundle)},
    )
    validate_bundle(
        bundle,
        context,
        fingerprint(bundle),
        experiment_id=store.scope,
        cfg=cfg,
        current_snapshot=store.get("snapshot"),
    )
    desk = ResearchDesk(
        cfg,
        Evidence(),
        context,
        copy.deepcopy(historical["snapshot"]["desk"]["companies"]["ACME"]),
        Budget(cfg),
        None,
    )
    import_into_desk(desk, bundle)
    assert desk.reports == {} and desk.report_times == {} and desk.budget.models == 0
    assert desk.calculations == historical["snapshot"]["desk"]["calculations"]
    lineage = desk.continuation["parent_lineage"]
    assert lineage["historical_reports"] == historical["snapshot"]["desk"]["reports"]
    assert lineage["previous_decision"] == historical["completion"]["result"]["decision"]
    assert lineage["canceled_partial_reports_reused"] is False
    assert store.get(historical["parent"]["run_key"], "research_continuation_consumed") == oldclaim


@pytest.mark.parametrize("bad", ["unknown", "not_canceled", "claim", "completed", "pending"])
def test_repeat_rejects_unaccounted_or_changed_parent(canceled_refresh, bad):
    store, root, _cfg, historical, reference, delta = canceled_refresh
    if bad == "unknown":
        row = store.get("refresh-spend", "research_spend", scope="global")
        row["unknown_total"] = True
        store.put("refresh-spend", row, "research_spend", scope="global")
    elif bad == "not_canceled":
        store.put(
            reference["run_key"], {"reference": reference, "status": "failed"}, "research_workflow_terminal"
        )
    elif bad == "claim":
        store.put(historical["parent"]["run_key"], {"claim": {}}, "research_continuation_consumed")
    elif bad == "completed":
        store.put(reference["run_key"], {"decision": "fabricated"}, "research_result")
    else:
        with sqlite3.connect(run_directory(root, reference["run_key"]) / "operations.sqlite") as db:
            db.execute("UPDATE operations SET status='pending'")
            # A missing-response dispatch is independently rejected even without operation rows.
            cols = db.execute("PRAGMA table_info(provider_dispatches)").fetchall()
            names = [row[1] for row in cols]
            db.execute(
                "INSERT INTO provider_dispatches ("
                + ",".join(names)
                + ") VALUES ("
                + ",".join("?" for _ in names)
                + ")",
                ["pending"] * len(names),
            )
    with pytest.raises((ValueError, RuntimeError)):
        export_refresh_bundle(root, reference, store, delta)


def test_repeat_single_new_claim_cannot_be_reused(canceled_refresh):
    store, root, cfg, _historical, reference, delta = canceled_refresh
    bundle = export_refresh_bundle(root, reference, store, delta)
    context = copy.deepcopy(bundle["manifest"]["context"])
    context.update(
        run_key="repeat-one",
        current_timestamp=now().isoformat(),
        continuation={"mode": "current_refresh", "parent": reference, "bundle_sha256": fingerprint(bundle)},
    )

    def authorize(ctx):
        directory = run_directory(root, ctx["run_key"])
        directory.mkdir(mode=0o700)
        path = directory / "continuation.json"
        path.write_text(dumps(bundle))
        path.chmod(0o600)
        authority = {
            "parent": reference,
            "bundle_sha256": fingerprint(bundle),
            "child_run_key": ctx["run_key"],
            "experiment_id": store.scope,
            "config_sha256": fingerprint(cfg),
            "context_sha256": fingerprint(ctx),
            "code_sha256": runtime_fingerprint(),
            "max_cost_usd": str(cfg.research_max_cost_usd),
            "max_combined_cost_usd": str(accounted_ancestry_cost(bundle) + cfg.research_max_cost_usd),
            "approved_by": "fixture",
            "approved_at": now().isoformat(),
            "expires_at": (now() + timedelta(hours=1)).isoformat(),
        }
        store.put(ctx["run_key"], authority, "research_continuation_authorization")

    authorize(context)
    check_continuation(cfg, store, root, context, consume=True)
    claim = store.get(reference["run_key"], "research_continuation_consumed")
    check_continuation(cfg, store, root, context, consume=True)
    assert store.get(reference["run_key"], "research_continuation_consumed") == claim
    other = copy.deepcopy(context)
    other["run_key"] = "repeat-two"
    authorize(other)
    with pytest.raises(ValueError, match="another child"):
        check_continuation(cfg, store, root, other, consume=True)


def test_repeated_or_fabricated_completion_chain_is_refused(canceled_refresh):
    from trader.research_refresh import historical_inputs

    store, root, _cfg, _historical, reference, delta = canceled_refresh
    bundle = export_refresh_bundle(root, reference, store, delta)
    fake = copy.deepcopy(bundle)
    fake["completion"] = {"result": {}}
    with pytest.raises(ValueError, match="lineage"):
        historical_inputs(fake)
    fake = copy.deepcopy(bundle)
    fake["ancestor_bundle"]["repeat_of"] = {}
    with pytest.raises(ValueError, match="lineage"):
        historical_inputs(fake)
