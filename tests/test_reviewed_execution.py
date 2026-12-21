from datetime import timedelta
from pathlib import Path

import pytest
from conftest import AT
from test_reviewed_thesis import accepted  # noqa: F401

from trader.models import Decision, dec, dumps
from trader.paper_dispatch import fingerprint
from trader.research import build_graph, commit_research
from trader.research_client import TemporalResearchClient
from trader.research_journal import Journal
from trader.research_manifest import run_directory
from trader.reviewed_execution import resolve
from trader.service import Service


@pytest.fixture
def ready(accepted, monkeypatch, request):  # noqa: F811
    service, context, result, review = accepted
    monkeypatch.setattr(service, "reconcile", Service.reconcile.__get__(service))
    monkeypatch.setattr(service, "execute", Service.execute.__get__(service))
    monkeypatch.setattr("trader.reviewed_execution.now", lambda: AT)
    result["evidence"]["fetched_at"] = AT.isoformat()
    result["team_report_times"] = {role: AT.isoformat() for role in result["team_reports"]}
    result["decision"]["next_review"] = (AT + timedelta(hours=1)).isoformat()
    if getattr(request, "param", None) in {"SELL", "BUY"}:
        result["decision"].update(
            action=request.param, quantity="1", limit_price="99.99", exit_reason="valuation"
        )
        if request.param == "BUY":
            result["critique"]["unresolved_material_gaps"] = True
    result["decision"] = Decision.model_validate(result["decision"]).model_dump(mode="json")
    source_bundle = None
    if getattr(request, "param", None) == "old_report":
        result["team_report_times"]["business"] = (AT - timedelta(hours=13)).isoformat()
    if getattr(request, "param", None) == "old_delta":
        source_bundle = {
            "ancestor_bundle": {"evidence_delta": {"as_of": (AT - timedelta(hours=13)).isoformat()}}
        }
        context["continuation"] = {
            "mode": "refresh_prerequisites",
            "bundle_sha256": fingerprint(source_bundle),
        }
    binding = {
        "run_key": "new",
        "experiment_id": service.store.scope,
        "context_sha256": fingerprint(context),
        "config_sha256": "a" * 64,
        "code_sha256": "b" * 64,
    }
    ref = {"run_key": "new", "manifest_hash": fingerprint(binding)}
    review.update(result_sha256=fingerprint(result), reference_sha256=fingerprint(ref))
    store = service.store
    store.put("new", ref, "research_workflow")
    store.put("new", result, "research_result")
    audit = {"symbol": "ACME", "estimated_usd": "1"}
    store.put("new", audit, "research_audit")
    store.put(
        "spend",
        {
            "run_key": "new",
            "experiment_id": store.scope,
            "status": "settled",
            "unknown_total": False,
            "durable": True,
            "usd": "1",
            "config_sha256": binding["config_sha256"],
        },
        "research_spend",
        scope="global",
    )
    store.put(
        "research_stage_receipt:new:commit",
        {**ref, "stage": "commit", "receipt": {"status": "complete"}},
        "research_stage_receipt",
    )
    directory = run_directory(Path(service.cfg.database).resolve().parent / "research-runs", "new")
    directory.mkdir(parents=True, mode=0o700)
    (directory / "manifest.json").write_text(dumps({"binding": binding, "context": context}))
    (directory / "manifest.json").chmod(0o600)
    if source_bundle is not None:
        (directory / "continuation.json").write_text(dumps(source_bundle))
        (directory / "continuation.json").chmod(0o600)
    journal = Journal(directory / "operations.sqlite", binding)
    with journal.lease():
        journal.save_state(
            {
                "desk": {
                    "continuation": {
                        "commit_hashes": {"result": fingerprint(result), "audit": fingerprint(audit)}
                    }
                }
            }
        )
    commit_research(store, context, result, review=review)
    descriptor = {
        "run_key": "new",
        "result_sha256": fingerprint(result),
        "reference_sha256": fingerprint(ref),
        "review_sha256": fingerprint(review),
        "thesis_sha256": fingerprint(store.get("ACME", "thesis")),
        "execution_config_sha256": fingerprint(service.cfg),
    }
    service.kill_path.unlink()
    monkeypatch.setattr(TemporalResearchClient, "start", lambda *a: pytest.fail("Paid research forbidden"))
    monkeypatch.setattr(TemporalResearchClient, "poll", lambda *a: pytest.fail("No workflow polling"))
    return service, result, descriptor


def test_actual_graph_no_paid_work_no_republication_and_single_execution(ready):
    service, _result, d = ready
    store = service.store
    before = store.get("new", "research_committed")
    thesis = store.get("ACME", "thesis")
    graph = build_graph(service, None)
    payload = {"symbol": "ACME", "run_key": "execute-once", "accepted_research_reference": d}
    first = graph.invoke(payload)
    second = graph.invoke(payload)
    assert first["execution"]["status"] == second["execution"]["status"] == "no_order"
    assert store.get("new", "research_committed") == before and store.get("ACME", "thesis") == thesis
    assert store.get("execute-once", "research_result") is None
    assert len(store.items("intent")) == 1
    with pytest.raises(ValueError, match="another execution"):
        graph.invoke({**payload, "run_key": "duplicate"})


@pytest.mark.parametrize(
    "bad", ["review", "result", "thesis", "config", "unknown", "journal", "expired", "manifest", "pending"]
)
def test_changed_acceptance_or_runtime_refused_without_claim(ready, bad, monkeypatch):
    service, result, d = ready
    s = service.store
    if bad == "review":
        s.put("new", {}, "acceptance_review")
    if bad == "result":
        result["decision"]["confidence"] = "0.01"
        s.put("new", result, "research_result")
    if bad == "thesis":
        s.put("ACME", {}, "thesis")
    if bad == "config":
        service.cfg = service.cfg.model_copy(update={"max_position": dec("0.05")})
    if bad == "unknown":
        row = s.get("spend", "research_spend", scope="global")
        row["unknown_total"] = True
        s.put("spend", row, "research_spend", scope="global")
    if bad == "expired":
        monkeypatch.setattr("trader.reviewed_execution.now", lambda: AT + timedelta(hours=13))
    directory = run_directory(Path(service.cfg.database).resolve().parent / "research-runs", "new")
    if bad == "manifest":
        (directory / "manifest.json").write_text("{}")
    if bad == "pending":
        import sqlite3

        with sqlite3.connect(directory / "operations.sqlite") as db:
            db.execute(
                "INSERT INTO operations(key,request_hash,status,state_type,state) VALUES(?, ?, ?, ?, ?)",
                ("pending", "hash", "pending", "json", b"{}"),
            )
    if bad == "journal":
        import sqlite3

        with sqlite3.connect(directory / "operations.sqlite") as db:
            db.execute("DELETE FROM snapshot")
    with pytest.raises((ValueError, KeyError)):
        resolve(service, d, "execute-once")
    assert not s.items("accepted_research_execution") and not s.items("intent")


def test_existing_pause_and_study_graph_gates_unchanged(ready):
    service, _, d = ready
    graph = build_graph(service, None)
    p = {"symbol": "ACME", "run_key": "cycle", "accepted_research_reference": d}
    service.kill_path.write_text("pause")
    with pytest.raises(RuntimeError, match="Kill switch"):
        graph.invoke(p)
    service.kill_path.unlink()
    service.store.put("active", {"schedule": {"study_id": "study"}}, "paper_study")
    with pytest.raises(RuntimeError, match="study"):
        graph.invoke(p)


@pytest.mark.parametrize("ready", ["SELL"], indirect=True)
@pytest.mark.parametrize("trigger", ["news", "filings"])
def test_fresh_news_and_sec_checks_still_block_orders(ready, trigger, monkeypatch):
    service, _result, d = ready
    if trigger == "news":
        service.data.news_items = [{"created_at": (AT + timedelta(seconds=1)).isoformat()}]
        service.data.bid = dec("97")
    else:
        monkeypatch.setattr(service, "filings_since", lambda *a: [{"new": "filing"}])
    outcome = build_graph(service, None).invoke(
        {"symbol": "ACME", "run_key": "sell-cycle", "accepted_research_reference": d}
    )
    assert outcome["execution"]["status"] == "rejected"
    assert any(("news" if trigger == "news" else "SEC") in r for r in outcome["execution"]["reasons"])
    assert service.broker.submits == 0


def test_wrong_decision_does_not_consume_claim(ready):
    service, result, d = ready
    wrong = {**result["decision"], "confidence": "0.2"}
    with pytest.raises(ValueError, match="Decision differs"):
        service.execute(wrong, "cycle", {"accepted_research_reference": d})
    assert not service.store.items("accepted_research_execution")


def test_prior_source_intent_cannot_be_reexecuted_under_new_id(ready):
    service, result, d = ready
    service.store.put(
        service.client_order_id("new"), {"decision": result["decision"], "status": "filled"}, "intent"
    )
    with pytest.raises(ValueError, match="already has an execution intent"):
        resolve(service, d, "another-order")
    assert not service.store.items("accepted_research_execution")
    assert service.broker.submits == 0


@pytest.mark.parametrize("ready", ["BUY"], indirect=True)
def test_accepted_reference_never_suppresses_existing_buy_gap_veto(ready):
    service, _, d = ready
    outcome = build_graph(service, None).invoke(
        {"symbol": "ACME", "run_key": "buy-cycle", "accepted_research_reference": d}
    )
    assert outcome["execution"]["status"] == "rejected"
    assert any("earlier rules" in reason for reason in outcome["execution"]["reasons"])
    assert service.broker.submits == 0


@pytest.mark.parametrize("ready", ["SELL"], indirect=True)
def test_new_accepted_execution_partial_fill_replay_never_resubmits(ready, decision):
    service, _, descriptor = ready
    entry = service.execute(decision.model_copy(update={"quantity": dec("1")}), "fixture-entry")
    service.broker.fixture_fill(entry["client_order_id"], "1")
    service.reconcile()
    graph = build_graph(service, None)
    payload = {"symbol": "ACME", "run_key": "accepted-sale", "accepted_research_reference": descriptor}
    result = graph.invoke(payload)
    assert result["execution"]["status"] == "submitted", result["execution"].get("reasons")
    cid = result["execution"]["client_order_id"]
    service.broker.fixture_fill(cid, "0.4", status="partially_filled", price="99.99")
    graph.invoke(payload)
    graph.invoke(payload)
    assert service.broker.submits == 2
    assert service.store.get(cid, "order")["filled_qty"] == "0.4"
    service.broker.fixture_fill(cid, "0.6", price="99.99")
    graph.invoke(payload)
    assert service.broker.submits == 2 and service.store.get(cid, "intent")["status"] == "complete"
    assert len(service.store.items("accepted_research_execution")) == 1


@pytest.mark.parametrize("ready", ["old_report", "old_delta"], indirect=True)
def test_new_completion_cannot_renew_inherited_freshness(ready):
    service, _, descriptor = ready
    with pytest.raises(ValueError, match="stale|cutoff expired"):
        resolve(service, descriptor, "new-execution")
    assert not service.store.items("accepted_research_execution")


def test_legacy_reviewed_research_metadata_is_not_execution_authority(env, decision):
    service, broker, _ = env
    result = service.execute(
        decision, "legacy-smoke", {"reviewed_research": "legacy-source", "acceptance_run_key": "smoke"}
    )
    assert result["status"] == "submitted" and broker.submits == 1
    assert not service.store.items("accepted_research_execution")


def test_malformed_new_descriptor_remains_fail_closed(env, decision):
    service, broker, _ = env
    with pytest.raises(ValueError, match="Exact accepted research reference"):
        service.execute(decision, "new-descriptor", {"accepted_research_reference": "legacy-source"})
    assert broker.submits == 0 and not service.store.items("intent")
