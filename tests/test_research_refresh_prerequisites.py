"""Reuse only completed current-refresh prerequisites; never repeat or bless a tail."""

import copy
import json
from datetime import timedelta

import pytest
from test_research_refresh_repeat import (  # noqa: F401
    cancel_fixture,
    canceled_refresh,
    completed,
    composed,
    parent,
    refresh,
    synthesis,
    twice_canceled,
)
from test_research_team import Evidence

from trader.models import dec, dt, dumps, now
from trader.paper_dispatch import fingerprint
from trader.research_continuation import (
    accounted_ancestry_cost,
    import_into_desk,
    validate_bundle,
    validate_parent_state,
)
from trader.research_journal import Journal
from trader.research_manifest import run_directory
from trader.research_prerequisites import export_prerequisite_bundle
from trader.research_refresh import export_refresh_bundle, historical_inputs
from trader.research_team import Budget, ResearchDesk


@pytest.fixture
def prerequisites(twice_canceled):  # noqa: F811
    store, root, cfg, _, ref, delta = twice_canceled
    previous = export_refresh_bundle(root, ref, store, delta)
    context = copy.deepcopy(previous["manifest"]["context"])
    context.update(
        run_key="completed-prerequisites",
        current_timestamp=now().isoformat(),
        continuation={"mode": "current_refresh", "parent": ref, "bundle_sha256": fingerprint(previous)},
    )
    store, root, cfg, _, ref, _ = cancel_fixture(
        (store, root, cfg, previous, context), spend_key="third-spend", cost="3.4024000"
    )
    directory = run_directory(root, ref["run_key"])
    manifest = json.loads((directory / "manifest.json").read_text())
    journal = Journal(directory / "operations.sqlite", manifest["binding"])
    original = historical_inputs(previous)["snapshot"]["desk"]
    with journal.lease():
        saved = journal.load_state()
        closed = journal.accounting_receipt()["closed_at"]
        saved["desk"]["reports"] = {
            role: copy.deepcopy(original["reports"][role]) for role in ("business", "catalysts")
        }
        saved["desk"]["report_times"] = {
            role: context["current_timestamp"] for role in saved["desk"]["reports"]
        }
        saved["desk"]["report_dependencies"] = {role: {} for role in saved["desk"]["reports"]}
        saved["desk"]["correction"] = None
        journal.save_state(saved)
    for role, next_stage in [("business", "catalysts"), ("catalysts", "valuation")]:
        key = f"research_stage_receipt:{ref['run_key']}:{role}"
        store.put(
            key,
            {
                **ref,
                "stage": role,
                "recorded_at": closed,
                "receipt": {"status": "next", "next_stage": next_stage, "receipt_ref": key},
            },
            "research_stage_receipt",
        )
    bundle = export_prerequisite_bundle(root, ref, store)
    child = copy.deepcopy(context)
    child.update(
        run_key="valuation-tail",
        current_timestamp=now().isoformat(),
        continuation={"mode": "refresh_prerequisites", "parent": ref, "bundle_sha256": fingerprint(bundle)},
    )
    return store, root, cfg, bundle, child


def validate(case, **kwargs):
    store, _root, cfg, b, c = case
    return validate_bundle(
        b,
        c,
        fingerprint(b),
        experiment_id=store.scope,
        cfg=cfg,
        current_snapshot=store.get("snapshot"),
        **kwargs,
    )


def rehash(b, c):
    b["artifact_sha256"] = {
        k: fingerprint(v) for k, v in b.items() if k not in {"schema", "parent", "artifact_sha256"}
    }
    c["continuation"]["bundle_sha256"] = fingerprint(b)


def test_exact_completed_prerequisites_import_without_spending(prerequisites):
    store, root, cfg, b, c = prerequisites
    validate(prerequisites)
    validate_parent_state(store, root, b)
    original = copy.deepcopy(b)
    desk = ResearchDesk(
        cfg, Evidence(), c, copy.deepcopy(b["snapshot"]["desk"]["companies"]["ACME"]), Budget(cfg), None
    )
    import_into_desk(desk, b)
    assert (
        set(desk.reports) == {"business", "catalysts"}
        and desk.report_times == b["snapshot"]["desk"]["report_times"]
    )
    assert (
        desk.calculations == b["snapshot"]["desk"]["calculations"]
        and desk.budget.models == desk.budget.tools == 0
    )
    assert (
        desk.budget.reserved == 0
        and desk.continuation["parent_lineage"]["delta"] == b["ancestor_bundle"]["evidence_delta"]
    )
    assert b == original
    assert accounted_ancestry_cost(b) == accounted_ancestry_cost(b["ancestor_bundle"]) + dec("3.4024000")
    with pytest.raises(ValueError, match="repetition limit"):
        export_refresh_bundle(root, b["parent"], store, b["ancestor_bundle"]["evidence_delta"])


@pytest.mark.parametrize(
    "bad",
    [
        "missing_receipt",
        "wrong_receipt",
        "wrong_ref",
        "source",
        "report",
        "delta",
        "reference",
        "older_report",
        "correction",
        "portfolio",
        "tail_chain",
        "missing_report",
        "dependencies",
    ],
)
def test_changed_prerequisites_fail_closed(prerequisites, bad):
    store, root, cfg, b, c = prerequisites
    b, c = copy.deepcopy(b), copy.deepcopy(c)
    if bad == "missing_receipt":
        b["refresh_prerequisites"]["stage_receipts"].pop("business")
    if bad == "wrong_receipt":
        b["refresh_prerequisites"]["stage_receipts"]["business"]["stage"] = "valuation"
    if bad == "wrong_ref":
        b["refresh_prerequisites"]["stage_receipts"]["business"]["receipt"]["receipt_ref"] = "other"
    if bad == "source":
        b["snapshot"]["desk"]["sources"]["fixture-sec"]["content"] = "changed"
    if bad == "report":
        b["snapshot"]["desk"]["reports"]["business"]["business_quality"] = "changed"
    if bad == "delta":
        b["refresh_prerequisites"]["evidence_delta_sha256"] = "a" * 64
    if bad == "reference":
        c["research_reference"] = {"changed": True}
    if bad == "older_report":
        b["snapshot"]["desk"]["report_times"]["business"] = (
            dt(b["manifest"]["context"]["current_timestamp"]) - timedelta(seconds=1)
        ).isoformat()
    if bad == "correction":
        b["snapshot"]["desk"]["correction"] = {"reason": "needs work"}
    if bad == "tail_chain":
        b["manifest"]["context"]["continuation"]["mode"] = "refresh_prerequisites"
    if bad == "missing_report":
        b["snapshot"]["desk"]["reports"].pop("catalysts")
    if bad == "dependencies":
        b["snapshot"]["desk"]["report_dependencies"]["business"] = {"source": "changed"}
    if bad == "portfolio":
        c["portfolio"]["snapshot"]["account"]["cash"] = "99"
    rehash(b, c)
    with pytest.raises(ValueError):
        validate((store, root, cfg, b, c))


def test_original_source_cutoff_is_not_reset(prerequisites):
    at = dt(prerequisites[3]["ancestor_bundle"]["evidence_delta"]["as_of"]) + timedelta(hours=12)
    with pytest.raises(ValueError):
        validate(prerequisites, current=at)


def test_live_completed_receipt_changed_rejected(prerequisites):
    store, root, _cfg, b, _c = prerequisites
    key = f"research_stage_receipt:{b['parent']['run_key']}:business"
    row = store.get(key, "research_stage_receipt")
    row["recorded_at"] = now().isoformat()
    store.put(key, row, "research_stage_receipt")
    with pytest.raises(ValueError):
        validate_parent_state(store, root, b)


def test_real_stages_start_valuation_and_do_not_repay_prerequisites(prerequisites, monkeypatch):
    from test_research_field_projection import expand_fields
    from test_research_team import TeamModel

    from trader.research_manifest import runtime_fingerprint
    from trader.research_stages import ResearchStages

    store, root, cfg, b, c = prerequisites
    directory = run_directory(root, c["run_key"])
    directory.mkdir(mode=0o700)
    path = directory / "continuation.json"
    path.write_text(dumps(b))
    path.chmod(0o600)
    approval = {
        "parent": b["parent"],
        "bundle_sha256": fingerprint(b),
        "child_run_key": c["run_key"],
        "experiment_id": store.scope,
        "config_sha256": fingerprint(cfg),
        "context_sha256": fingerprint(c),
        "code_sha256": runtime_fingerprint(),
        "max_cost_usd": str(cfg.research_max_cost_usd),
        "max_combined_cost_usd": str(accounted_ancestry_cost(b) + cfg.research_max_cost_usd),
        "approved_by": "offline-test",
        "approved_at": now().isoformat(),
        "expires_at": (now() + timedelta(hours=2)).isoformat(),
    }
    store.put(c["run_key"], approval, "research_continuation_authorization")

    class PoolAwareModel(TeamModel):
        def _generate(self, messages, **kwargs):
            messages = copy.deepcopy(messages)
            context = expand_fields(json.loads(messages[1].content))
            pool = context.get("calculation_context_pool", {})

            def expand(value):
                if isinstance(value, dict):
                    if set(value) == {"calculation_context_ref"}:
                        return expand(pool[value["calculation_context_ref"]])
                    return {k: expand(v) for k, v in value.items()}
                return [expand(v) for v in value] if isinstance(value, list) else value

            expanded = expand(context)
            inherited = expanded["inherited_research"]
            assert inherited["reused_roles"] == ["business", "catalysts"]
            for key in (
                "historical_reports",
                "historical_report_times",
                "previous_decision",
                "analytical_addendum",
                "historical_input_reference",
                "historical_input_bundle_sha256",
            ):
                old = b["snapshot"]["desk"]["continuation"]["parent_lineage"]
                if key in old:
                    assert inherited[key] == old[key]
            expanded["evidence"].sort(key=lambda source: source["id"] != "fixture-sec")
            messages[1].content = dumps(expanded)
            return super()._generate(messages, **kwargs)

    model = PoolAwareModel(
        decision=copy.deepcopy(historical_inputs(b["ancestor_bundle"])["completion"]["result"]["decision"]),
        gap=True,
    )

    class NoFetch(Evidence):
        def get(self, *a, **kw):
            raise AssertionError("Must not repeat acquisition")

    binding = {
        "run_key": c["run_key"],
        "experiment_id": store.scope,
        "config_sha256": fingerprint(cfg),
        "context_sha256": fingerprint(c),
        "code_sha256": runtime_fingerprint(),
    }
    engine = ResearchStages(cfg, cfg.database, lambda _: NoFetch(), c, model, directory, binding)
    monkeypatch.setattr("trader.research_stages.funding_gate", lambda *a, **kw: None)
    old = copy.deepcopy(b)
    for stage in ["acquisition", "import", "valuation", "adversarial", "lead", "commit"]:
        req = {"run_key": c["run_key"], "manifest_hash": engine.manifest_hash, "stage": stage}
        receipt = engine(req)
        calls = list(model.calls)
        assert engine(req) == receipt and model.calls == calls
    assert list(dict.fromkeys(model.calls)) == ["Valuation", "Critique", "Decision"]
    result = store.get(c["run_key"], "research_result")
    assert set(result["reused_reports"]) == {"business", "catalysts"}
    for role in ("business", "catalysts"):
        assert result["team_report_times"][role] == b["snapshot"]["desk"]["report_times"][role]
        assert result["team_reports"][role] == b["snapshot"]["desk"]["reports"][role]
    assert result["critique"]["unresolved_material_gaps"] is True and store.get("ACME", "thesis") is None
    assert b == old
    validate_parent_state(store, root, b)
