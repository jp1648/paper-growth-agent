"""A single fresh-report bridge preserves canceled prerequisite history and claims."""

import copy
import sqlite3
from datetime import timedelta

import pytest
from test_research_refresh_prerequisites import (  # noqa: F401
    canceled_refresh,
    completed,
    composed,
    parent,
    prerequisites,
    refresh,
    synthesis,
    twice_canceled,
)
from test_research_refresh_repeat import cancel_fixture
from test_research_team import Evidence

from trader.models import dec, dumps, now
from trader.paper_dispatch import fingerprint
from trader.research_bundle_validation import BundleValidator
from trader.research_continuation import (
    accounted_ancestry_cost,
    import_into_desk,
    validate_bundle,
    validate_parent_state,
)
from trader.research_continuation_authority import check_continuation
from trader.research_continuation_identity import ParentStateVerifier
from trader.research_manifest import run_directory, runtime_fingerprint
from trader.research_prerequisites import export_prerequisite_bundle
from trader.research_refresh import _historical_inputs, export_refresh_bundle, historical_inputs
from trader.research_team import Budget, ResearchDesk


@pytest.fixture
def bridge(prerequisites):  # noqa: F811
    store, root, cfg, tail_input, tail_context = prerequisites
    cfg.research_max_cost_usd = dec(10)
    canceled = cancel_fixture(
        (store, root, cfg, tail_input, tail_context), spend_key="tail-spend", cost="5.321385"
    )
    store, root, cfg, _, reference, delta = canceled
    bundle = export_refresh_bundle(root, reference, store, delta)
    context = copy.deepcopy(tail_context)
    context.update(
        run_key="one-bridge",
        current_timestamp=now().isoformat(),
        continuation={"mode": "current_refresh", "parent": reference, "bundle_sha256": fingerprint(bundle)},
    )
    return store, root, cfg, bundle, context, tail_input, delta


def validate(case, bundle=None, context=None, **kwargs):
    store, _root, cfg, b, c, *_ = case
    return validate_bundle(
        bundle or b,
        context or c,
        fingerprint(bundle or b),
        experiment_id=store.scope,
        cfg=cfg,
        current_snapshot=store.get("snapshot"),
        **kwargs,
    )


def test_bridge_preserves_history_cost_and_fresh_report_requirement(bridge):
    store, root, cfg, bundle, context, tail_input, _ = bridge
    claims = store.db.execute(
        "SELECT key,body FROM documents WHERE kind='research_continuation_consumed' ORDER BY key"
    ).fetchall()
    validate(bridge)
    validate_parent_state(store, root, bundle)
    parents = ParentStateVerifier()
    for _ in range(2):
        parents(store, root, bundle, binding={"context": fingerprint(context), "cfg": fingerprint(cfg)})
    old = historical_inputs(bundle)
    assert _historical_inputs(bundle)[1] == 2
    assert accounted_ancestry_cost(bundle) == accounted_ancestry_cost(tail_input) + dec("5.321385")
    desk = ResearchDesk(
        cfg,
        Evidence(),
        context,
        copy.deepcopy(old["snapshot"]["desk"]["companies"]["ACME"]),
        Budget(cfg),
        None,
    )
    import_into_desk(desk, bundle)
    assert desk.reports == {} and desk.report_times == {} and desk.budget.models == desk.budget.tools == 0
    assert desk.calculations == old["snapshot"]["desk"]["calculations"]
    assert desk.continuation["parent_lineage"]["historical_reports"] == old["snapshot"]["desk"]["reports"]
    assert desk.continuation["parent_lineage"]["canceled_partial_reports_reused"] is False
    assert (
        store.db.execute(
            "SELECT key,body FROM documents WHERE kind='research_continuation_consumed' ORDER BY key"
        ).fetchall()
        == claims
    )
    raw = dumps(bundle).encode()
    verifier = BundleValidator()
    at = now()
    kw = {
        "root": root,
        "experiment_id": store.scope,
        "cfg": cfg,
        "current_snapshot": store.get("snapshot"),
        "current": at,
    }
    verifier.validate(raw, context, fingerprint(bundle), **kw)
    assert verifier.validate(raw, context, fingerprint(bundle), **kw) == bundle
    for operation in [
        lambda: validate(bridge, current=at + timedelta(hours=cfg.research_cache_hours)),
        lambda: verifier.validate(
            raw,
            context,
            fingerprint(bundle),
            **{**kw, "current": at + timedelta(hours=cfg.research_cache_hours)},
        ),
    ]:
        with pytest.raises(ValueError):
            operation()


@pytest.mark.parametrize(
    "bad", ["remove_marker", "forge_marker", "duplicate_prerequisite", "nested_repeat", "second_bridge"]
)
def test_bridge_structural_tampering_refused(bridge, bad):
    bundle = copy.deepcopy(bridge[3])
    if bad == "remove_marker":
        del bundle["refresh_after_prerequisites"]
    elif bad == "forge_marker":
        bundle["refresh_after_prerequisites"]["parent"] = {"run_key": "other", "manifest_hash": "a" * 64}
    elif bad == "duplicate_prerequisite":
        bundle["ancestor_bundle"]["parent"] = copy.deepcopy(bundle["parent"])
    elif bad == "nested_repeat":
        bundle = {
            "parent": {"run_key": "extra"},
            "repeat_of": bundle["parent"],
            "ancestor_bundle": bundle,
            "terminal": {"reference": {"run_key": "extra"}, "status": "canceled"},
            "manifest": {
                "context": {
                    "continuation": {
                        "mode": "current_refresh",
                        "parent": bundle["parent"],
                        "bundle_sha256": fingerprint(bundle),
                    }
                }
            },
        }
    else:
        bundle["ancestor_bundle"]["ancestor_bundle"]["refresh_after_prerequisites"] = copy.deepcopy(
            bundle["refresh_after_prerequisites"]
        )
    with pytest.raises((ValueError, KeyError)):
        _historical_inputs(bundle)


@pytest.mark.parametrize("bad", ["unknown", "pending", "claim", "snapshot", "active", "missing_terminal"])
def test_bridge_authoritative_parent_tampering_refused(bridge, bad):
    store, root, _cfg, bundle, _context, tail_input, delta = bridge
    reference = bundle["parent"]
    if bad in {"active", "missing_terminal"}:
        if bad == "active":
            store.put(
                reference["run_key"],
                {"reference": reference, "status": "running"},
                "research_workflow_terminal",
            )
        else:
            with store.db:
                store.db.execute(
                    "DELETE FROM documents WHERE scope=? AND kind='research_workflow_terminal' AND key=?",
                    (store.scope, reference["run_key"]),
                )
    elif bad == "unknown":
        row = store.get("tail-spend", "research_spend", scope="global")
        row["unknown_total"] = True
        store.put("tail-spend", row, "research_spend", scope="global")
    elif bad == "claim":
        store.put(tail_input["parent"]["run_key"], {"claim": {}}, "research_continuation_consumed")
    else:
        with sqlite3.connect(run_directory(root, reference["run_key"]) / "operations.sqlite") as db:
            if bad == "snapshot":
                db.execute("UPDATE snapshot SET payload=?", (b"corrupt",))
            else:
                names = [r[1] for r in db.execute("PRAGMA table_info(provider_dispatches)")]
                db.execute(
                    "INSERT INTO provider_dispatches ("
                    + ",".join(names)
                    + ") VALUES ("
                    + ",".join("?" for _ in names)
                    + ")",
                    ["pending"] * len(names),
                )
    with pytest.raises((ValueError, TypeError, KeyError, RuntimeError)):
        export_refresh_bundle(root, reference, store, delta)


def test_bridge_claim_and_no_descendants(bridge):
    store, root, cfg, bundle, context, _, delta = bridge
    canceled = cancel_fixture((store, root, cfg, bundle, context), spend_key="bridge-spend", cost="1")
    reference = canceled[4]
    with pytest.raises(ValueError, match="descendants"):
        export_refresh_bundle(root, reference, store, delta)
    with pytest.raises(ValueError, match="descendants"):
        export_prerequisite_bundle(root, reference, store)
    second = copy.deepcopy(context)
    second["run_key"] = "duplicate-bridge"
    directory = run_directory(root, second["run_key"])
    directory.mkdir(mode=0o700)
    (directory / "continuation.json").write_text(dumps(bundle))
    (directory / "continuation.json").chmod(0o600)
    approval = copy.deepcopy(store.get(context["run_key"], "research_continuation_authorization"))
    approval.update(
        child_run_key=second["run_key"], context_sha256=fingerprint(second), code_sha256=runtime_fingerprint()
    )
    full_ceiling = approval["max_combined_cost_usd"]
    approval["max_combined_cost_usd"] = str(
        accounted_ancestry_cost(bundle) + cfg.research_max_cost_usd - dec("0.01")
    )
    store.put(second["run_key"], approval, "research_continuation_authorization")
    with pytest.raises(ValueError, match="bounded authority"):
        check_continuation(cfg, store, root, second, consume=True)
    approval["max_combined_cost_usd"] = full_ceiling
    store.put(second["run_key"], approval, "research_continuation_authorization")
    with pytest.raises(ValueError, match="another child"):
        check_continuation(cfg, store, root, second, consume=True)


def test_real_bridge_stages_fresh_all_roles_and_same_child_replay(bridge, monkeypatch):
    from test_research_refresh import test_actual_stages_replay_without_duplicate_models_and_keep_flags

    store, root, cfg, bundle, context, *_ = bridge
    before = store.db.execute(
        "SELECT count(*) FROM journal WHERE kind='research_continuation_consumed'"
    ).fetchone()[0]
    test_actual_stages_replay_without_duplicate_models_and_keep_flags(bridge[:5], monkeypatch)
    after = store.db.execute(
        "SELECT count(*) FROM journal WHERE kind='research_continuation_consumed'"
    ).fetchone()[0]
    assert after == before + 1
    for _ in range(2):
        assert check_continuation(cfg, store, root, context, consume=True) == bundle
    assert (
        store.db.execute(
            "SELECT count(*) FROM journal WHERE kind='research_continuation_consumed'"
        ).fetchone()[0]
        == after
    )
