import copy
import sqlite3

import pytest
from test_research_continuation import parent as parent_fixture

from trader.models import dumps
from trader.paper_dispatch import fingerprint
from trader.research_continuation_identity import ParentStateVerifier
from trader.research_manifest import run_directory


@pytest.fixture(name="parent")
def fixture_parent(tmp_path):
    case = parent_fixture.__wrapped__(tmp_path)
    case[1].put("active", case[1].experiment, scope="global")
    return case


def setup(parent):
    cfg, store, root, bundle, child = parent
    binding = {"context": fingerprint(child), "config": fingerprint(cfg), "descriptor": child["continuation"]}
    return store, root, bundle, binding


def test_full_first_validation_then_exact_content_rechecks(parent, monkeypatch):
    import trader.research_continuation as module

    store, root, bundle, binding = setup(parent)
    original = module.validate_parent_state
    calls = []

    def validate(*args):
        calls.append(1)
        return original(*args)

    monkeypatch.setattr(module, "validate_parent_state", validate)
    verifier = ParentStateVerifier()
    for _ in range(3):
        verifier(store, root, bundle, binding=binding)
    assert len(calls) == 1
    assert not store.db.in_transaction


@pytest.mark.parametrize(
    "mutation",
    [
        "manifest",
        "table",
        "new_table",
        "schema",
        "pending",
        "spend",
        "duplicate",
        "terminal",
        "result",
        "submission",
        "experiment",
    ],
)
def test_every_authoritative_mutation_refused(parent, mutation):
    store, root, bundle, binding = setup(parent)
    verifier = ParentStateVerifier()
    verifier(store, root, bundle, binding=binding)
    directory = run_directory(root, bundle["parent"]["run_key"])
    if mutation == "manifest":
        path = directory / "manifest.json"
        path.write_text(path.read_text() + " ")
    elif mutation in {"table", "new_table", "schema", "pending"}:
        with sqlite3.connect(directory / "operations.sqlite") as db:
            if mutation == "table":
                db.execute("UPDATE snapshot SET payload=?", (b"changed",))
            elif mutation == "new_table":
                db.execute("CREATE TABLE newly_inserted(value TEXT)")
            elif mutation == "schema":
                db.execute("CREATE INDEX new_index ON operations(status)")
            else:
                db.execute(
                    "INSERT INTO operations(key,request_hash,status,state_type,state) VALUES ('new','h','pending','json',?)",
                    (b"{}",),
                )
    elif mutation in {"spend", "duplicate"}:
        value = copy.deepcopy(bundle["spend"]["body"])
        value["usd"] = "0.01"
        store.put("second" if mutation == "duplicate" else "spend", value, "research_spend", scope="global")
    elif mutation == "experiment":
        store.experiment = {**store.experiment, "account_id": "other"}
    else:
        kind = {
            "terminal": "research_workflow_terminal",
            "result": "research_result",
            "submission": "research_workflow_submission",
        }[mutation]
        store.put("parent", {"changed": True}, kind)
    with pytest.raises(ValueError):
        verifier(store, root, bundle, binding=binding)
    assert verifier._proof is None


def test_mutation_during_first_validation_cannot_become_trusted(parent, monkeypatch):
    import trader.research_continuation as module

    store, root, bundle, binding = setup(parent)
    original = module.validate_parent_state

    def validate(*args):
        original(*args)
        # Separate writer commits while the first read transaction still exists.
        with sqlite3.connect(store.path) as db:
            db.execute(
                "UPDATE documents SET body=? WHERE scope=? AND kind='research_workflow_terminal' AND key='parent'",
                (dumps({"status": "changed"}), store.scope),
            )

    monkeypatch.setattr(module, "validate_parent_state", validate)
    verifier = ParentStateVerifier()
    with pytest.raises(ValueError, match="ledger changed"):
        verifier(store, root, bundle, binding=binding)
    assert verifier._proof is None
    assert not store.db.in_transaction


def test_wrong_binding_and_failed_validation_never_reuse_proof(parent, monkeypatch):
    import trader.research_continuation as module

    store, root, bundle, binding = setup(parent)
    verifier = ParentStateVerifier()
    original = module.validate_parent_state
    monkeypatch.setattr(
        module, "validate_parent_state", lambda *args: (_ for _ in ()).throw(ValueError("failure"))
    )
    with pytest.raises(ValueError, match="failure"):
        verifier(store, root, bundle, binding=binding)
    assert verifier._proof is None
    monkeypatch.setattr(module, "validate_parent_state", original)
    verifier(store, root, bundle, binding=binding)
    with pytest.raises(ValueError, match="different activity"):
        verifier(store, root, bundle, binding={**binding, "context": "other"})
    assert verifier._proof is None


def test_manifest_changed_during_validation_refused(parent, monkeypatch):
    import trader.research_continuation as module

    store, root, bundle, binding = setup(parent)
    original = module.validate_parent_state

    def validate(*args):
        original(*args)
        path = run_directory(root, "parent") / "manifest.json"
        path.write_text(path.read_text() + " ")

    monkeypatch.setattr(module, "validate_parent_state", validate)
    verifier = ParentStateVerifier()
    with pytest.raises(ValueError, match="file content"):
        verifier(store, root, bundle, binding=binding)
    assert verifier._proof is None


@pytest.mark.parametrize("target", ["document", "journal"])
def test_reconciliation_live_audit_is_never_cached(parent, target):
    from test_research_continuation import reconciled_case

    from trader.research_continuation import export_parent_bundle

    _, store, root, original, child = parent
    audit = reconciled_case(parent)
    bundle = export_parent_bundle(root, original["parent"], store)
    verifier = ParentStateVerifier()
    binding = {"bundle": fingerprint(bundle), "child": child["run_key"]}
    verifier(store, root, bundle, binding=binding)
    if target == "document":
        store.put("audit-one", {**audit, "retry_authorized": True}, "charge_reconciliation", scope="global")
    else:
        store.log("provider_charge_reconciled", audit)
    with pytest.raises(ValueError, match="ledger changed"):
        verifier(store, root, bundle, binding=binding)


def test_existing_ledger_transaction_is_not_a_fresh_proof(parent):
    store, root, bundle, binding = setup(parent)
    store.db.execute("BEGIN")
    try:
        with pytest.raises(ValueError, match="fresh ledger transaction"):
            ParentStateVerifier()(store, root, bundle, binding=binding)
    finally:
        store.db.rollback()


def test_invalid_file_aba_cannot_seed_semantic_proof(parent, monkeypatch):
    import trader.research_continuation as module

    store, root, bundle, binding = setup(parent)
    path = run_directory(root, "parent") / "manifest.json"
    valid = path.read_text()
    path.write_text(dumps({"invalid": True}))
    called = []
    original = module.validate_parent_state

    def validate(*args):
        called.append(1)
        path.write_text(valid)
        original(*args)
        path.write_text(dumps({"invalid": True}))

    monkeypatch.setattr(module, "validate_parent_state", validate)
    verifier = ParentStateVerifier()
    with pytest.raises(ValueError, match="manifest differs"):
        verifier(store, root, bundle, binding=binding)
    assert not called and verifier._proof is None


def test_active_experiment_must_match_store_before_capture(parent):
    store, root, bundle, binding = setup(parent)
    store.put("active", {**store.experiment, "account_id": "other"}, scope="global")
    with pytest.raises(ValueError, match="Active experiment"):
        ParentStateVerifier()(store, root, bundle, binding=binding)
