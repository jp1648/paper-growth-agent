"""Exact-byte reuse keeps current predicates equivalent to full nested validation."""

import copy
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

from trader.models import dumps, now
from trader.paper_dispatch import fingerprint
from trader.research_bundle_validation import BundleValidator
from trader.research_continuation import validate_bundle


@pytest.mark.parametrize("fixture", ["refresh", "prerequisites"])
@pytest.mark.parametrize(
    "change", ["none", "cash", "duplicate", "order", "malformed", "missing", "expired", "future"]
)
def test_full_and_reused_current_predicates_agree(request, fixture, change):
    store, root, cfg, bundle, context = request.getfixturevalue(fixture)
    snapshot = copy.deepcopy(store.get("snapshot"))
    at = now()
    expected = fingerprint(bundle)
    raw = dumps(bundle).encode()
    verifier = BundleValidator()
    kwargs = {
        "root": root,
        "experiment_id": store.scope,
        "cfg": cfg,
        "current_snapshot": snapshot,
        "current": at,
    }
    verifier.validate(raw, context, expected, **kwargs)
    if change == "cash":
        snapshot["account"]["cash"] = "123"
    if change == "duplicate":
        snapshot["positions"] = [{"symbol": "ACME", "qty": "1"}] * 2
    if change == "order":
        snapshot["orders"] = [{"status": "new"}]
    if change == "malformed":
        snapshot["orders"] = [None]
    if change == "missing":
        kwargs["current_snapshot"] = None
    if change == "expired":
        kwargs["current"] += timedelta(hours=cfg.research_cache_hours)
    if change == "future":
        kwargs["current"] -= timedelta(days=1)

    def outcome(call):
        try:
            call()
            return True
        except (ValueError, TypeError, KeyError, AttributeError):
            return False

    full_kwargs = {k: v for k, v in kwargs.items() if k != "root"}
    full = outcome(lambda: validate_bundle(bundle, context, expected, **full_kwargs))
    fast = outcome(lambda: verifier.validate(raw, context, expected, **kwargs))
    assert fast == full
    assert fast == (change == "none")


def test_exact_raw_and_scope_changes_require_full_validation(prerequisites, monkeypatch):  # noqa: F811
    import trader.research_continuation as module

    store, root, cfg, bundle, context = prerequisites
    verifier = BundleValidator()
    raw, expected = dumps(bundle).encode(), fingerprint(bundle)
    kwargs = {
        "root": root,
        "experiment_id": store.scope,
        "cfg": cfg,
        "current_snapshot": store.get("snapshot"),
        "current": now(),
    }
    original = module.validate_bundle
    calls = []

    def checked(*args, **kw):
        calls.append(1)
        return original(*args, **kw)

    monkeypatch.setattr(module, "validate_bundle", checked)
    returned = verifier.validate(raw, context, expected, **kwargs)
    returned["snapshot"]["desk"]["reports"].clear()
    assert verifier.validate(raw, context, expected, **kwargs)["snapshot"]["desk"]["reports"]
    assert len(calls) == 1
    # Equal semantics but different bytes still undergo full validation.
    verifier.validate(raw + b"\n", context, expected, **kwargs)
    assert len(calls) == 2
    changed = copy.deepcopy(bundle)
    changed["snapshot"]["desk"]["reports"].clear()
    with pytest.raises(ValueError):
        verifier.validate(dumps(changed).encode(), context, expected, **kwargs)
    assert verifier._proof is None
    verifier.validate(raw, context, expected, **kwargs)
    assert len(calls) == 4
    for key, value in [("experiment_id", "other"), ("root", root / "other")]:
        before = len(calls)
        try:
            verifier.validate(raw, context, expected, **{**kwargs, key: value})
        except ValueError:
            pass
        assert len(calls) == before + 1


def test_clock_monotonicity_and_failure_reset(refresh):  # noqa: F811
    store, root, cfg, bundle, context = refresh
    verifier = BundleValidator()
    raw, expected = dumps(bundle).encode(), fingerprint(bundle)
    kwargs = {
        "root": root,
        "experiment_id": store.scope,
        "cfg": cfg,
        "current_snapshot": store.get("snapshot"),
        "current": now(),
    }
    verifier.validate(raw, context, expected, **kwargs)
    verifier.validate(
        raw, context, expected, **{**kwargs, "current": kwargs["current"] + timedelta(seconds=2)}
    )
    with pytest.raises(ValueError, match="backward"):
        verifier.validate(
            raw, context, expected, **{**kwargs, "current": kwargs["current"] + timedelta(seconds=1)}
        )
    assert verifier._proof is None


def test_failed_full_validation_never_publishes_proof(monkeypatch, tmp_path):
    import trader.research_continuation as module

    verifier = BundleValidator()
    calls = []

    def reject(*args, **kwargs):
        calls.append(1)
        raise ValueError("invalid static evidence")

    monkeypatch.setattr(module, "validate_bundle", reject)
    for _ in range(2):
        with pytest.raises(ValueError, match="invalid static"):
            verifier.validate(
                b'{"schema":"research-current-refresh-v1"}',
                {},
                "a" * 64,
                root=tmp_path,
                experiment_id="one",
                cfg={},
                current_snapshot={},
            )
        assert verifier._proof is None
    assert len(calls) == 2


def test_other_modes_never_reuse_static_validation(monkeypatch, tmp_path):
    import trader.research_continuation as module

    calls = []
    monkeypatch.setattr(module, "validate_bundle", lambda *args, **kwargs: calls.append(1))
    verifier = BundleValidator()
    for _ in range(2):
        verifier.validate(
            b'{"schema":"research-synthesis-v1"}',
            {},
            "a" * 64,
            root=tmp_path,
            experiment_id="one",
            cfg={},
            current_snapshot={},
        )
        assert verifier._proof is None
    assert len(calls) == 2


@pytest.mark.parametrize("expired", ["delta", "closed", "business", "catalysts"])
def test_each_dynamic_expiry_independently_blocks_reuse(monkeypatch, tmp_path, expired):
    """Isolate predicates; synthetic dates are not a valid static provenance claim."""
    import trader.research_continuation as continuation
    from trader.research_refresh import validate_current_refresh

    at = now()
    stamp = at.isoformat()
    old = (at - timedelta(hours=1) + timedelta(seconds=1)).isoformat()
    snapshot = {"account": {"id": "a", "cash": "10"}, "positions": [], "orders": []}
    context = {
        "current_timestamp": stamp,
        "portfolio": {"snapshot": snapshot},
        "runtime_control": {"account_id": "a"},
    }
    ancestor = {
        "parent": {"run_key": "historical"},
        "manifest": {"context": context},
        "evidence_delta": {"since": old, "as_of": old if expired == "delta" else stamp},
        "completion": {"result": {"evidence": {"fetched_at": old}}},
    }
    bundle = {
        "schema": "research-continuation-v1",
        "refresh_prerequisites": {},
        "manifest": {"context": context},
        "ancestor_bundle": ancestor,
        "receipt": {"closed_at": old if expired == "closed" else stamp},
        "snapshot": {
            "desk": {
                "reports": {"business": {}, "catalysts": {}},
                "report_times": {
                    role: old if role == expired else stamp for role in ["business", "catalysts"]
                },
            }
        },
    }

    def dynamic_full(value, child, expected, *, cfg, current, current_snapshot, **kwargs):
        continuation.validate_current_bundle(value, child, cfg, current, current_snapshot)
        validate_current_refresh(
            value["ancestor_bundle"], value["manifest"]["context"], cfg, current, current_snapshot
        )

    monkeypatch.setattr(continuation, "validate_bundle", dynamic_full)

    # fingerprint uses supported JSON; a plain dict with attribute access supplies the config.
    class Config(dict):
        research_cache_hours = 1

    cfg = Config(research_cache_hours=1)
    verifier = BundleValidator()
    raw = dumps(bundle).encode()
    kwargs = {
        "root": tmp_path,
        "experiment_id": "one",
        "cfg": cfg,
        "current": at,
        "current_snapshot": snapshot,
    }
    verifier.validate(raw, context, "a" * 64, **kwargs)
    kwargs["current"] = at + timedelta(seconds=1)
    for call in [
        lambda: dynamic_full(bundle, context, "a" * 64, **kwargs),
        lambda: verifier.validate(raw, context, "a" * 64, **kwargs),
    ]:
        with pytest.raises(ValueError, match="expired|stale"):
            call()
    assert verifier._proof is None


@pytest.mark.parametrize("field", ["cfg", "context", "root", "experiment_id"])
def test_binding_change_revalidates_even_with_identical_bytes(monkeypatch, tmp_path, field):
    import trader.research_continuation as module

    calls = []
    monkeypatch.setattr(module, "validate_bundle", lambda *a, **k: calls.append(1))
    verifier = BundleValidator()
    context = {"run_key": "one"}
    kwargs = {"root": tmp_path, "experiment_id": "one", "cfg": {}, "current_snapshot": {}}
    raw = b'{"schema":"research-current-refresh-v1"}'
    verifier.validate(raw, context, "a" * 64, **kwargs)
    if field == "context":
        context = {"run_key": "two"}
    else:
        kwargs[field] = (
            tmp_path / "other" if field == "root" else {"changed": True} if field == "cfg" else "other"
        )
    verifier.validate(raw, context, "a" * 64, **kwargs)
    assert len(calls) == 2


@pytest.mark.parametrize("boundary", ["authority", "settings", "store", "funding", "emit"])
def test_outer_failures_clear_successful_static_proof(monkeypatch, tmp_path, boundary):
    from types import SimpleNamespace

    import trader.research_continuation as continuation
    import trader.research_continuation_authority as authority
    import trader.research_runtime as runtime

    monkeypatch.setattr(continuation, "validate_bundle", lambda *a, **k: None)
    verifier = BundleValidator()
    verifier.validate(
        b'{"schema":"research-current-refresh-v1"}',
        {},
        "a" * 64,
        root=tmp_path,
        experiment_id="one",
        cfg={},
        current_snapshot={},
    )
    assert verifier._proof is not None

    def fail(*args, **kwargs):
        raise RuntimeError("fixture failure")

    if boundary == "authority":
        monkeypatch.setattr(authority, "_check_continuation", fail)
        operation = lambda: authority.check_continuation(None, None, tmp_path, {}, bundle_validator=verifier)
    else:
        db = SimpleNamespace(
            execute=lambda *a: SimpleNamespace(fetchall=lambda: [("reservation",)]), close=lambda: None
        )
        store = SimpleNamespace(db=db, scope="one")
        monkeypatch.setattr(
            runtime.Settings,
            "load",
            fail if boundary == "settings" else lambda _: SimpleNamespace(database="fixture"),
        )
        monkeypatch.setattr(runtime, "Store", fail if boundary == "store" else lambda _: store)
        monkeypatch.setattr(runtime, "load_manifest", lambda *a: {"context": {"runtime_control": {}}})
        monkeypatch.setattr(runtime, "control_snapshot", lambda *a: {})
        monkeypatch.setattr(runtime, "funding_gate", fail if boundary == "funding" else lambda *a, **k: None)
        monkeypatch.setattr(runtime, "emit", fail)
        operation = lambda: runtime.check_runtime(
            "fixture", tmp_path, {"run_key": "one"}, bundle_validator=verifier
        )
    with pytest.raises(RuntimeError, match="fixture failure"):
        operation()
    assert verifier._proof is None
