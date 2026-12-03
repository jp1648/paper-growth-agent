"""Resolve accepted economic evidence without replaying paid research or its config."""

import json
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path

from .models import dt, dumps, now
from .paper_dispatch import fingerprint
from .research_continuation import _read, _require
from .research_manifest import run_directory


def resolve(service, descriptor, execution_key, *, claim=False, decision=None):
    from .research_client import TemporalResearchClient

    store, cfg = service.store, service.cfg
    fields = {
        "run_key",
        "result_sha256",
        "review_sha256",
        "reference_sha256",
        "thesis_sha256",
        "execution_config_sha256",
    }
    _require(
        isinstance(descriptor, dict) and set(descriptor) == fields,
        "Exact accepted research reference required",
    )
    key = descriptor["run_key"]
    _require(isinstance(key, str) and key != execution_key, "Execution needs a distinct identity")
    _require(descriptor["execution_config_sha256"] == fingerprint(cfg), "Execution limits changed")
    reference = store.get(key, "research_workflow")
    review = store.get(key, "acceptance_review")
    committed = store.get(key, "research_committed")
    _require(
        isinstance(review, dict)
        and review.get("verdict") == "accepted_complete_research"
        and review.get("research_complete") is True
        and review.get("independent") is True
        and isinstance(review.get("reviewed_by"), str)
        and bool(review["reviewed_by"].strip())
        and isinstance(review.get("rationale"), str)
        and bool(review["rationale"].strip())
        and review.get("experiment_id") == store.scope
        and review.get("run_key") == key
        and fingerprint(review) == descriptor["review_sha256"]
        and fingerprint(reference) == descriptor["reference_sha256"]
        and review.get("reference_sha256") == descriptor["reference_sha256"]
        and committed
        and committed.get("review") == review
        and committed.get("result_sha256") == descriptor["result_sha256"]
        and review.get("result_sha256") == descriptor["result_sha256"],
        "Accepted research publication differs",
    )
    root = Path(cfg.database).resolve().parent / "research-runs"
    manifest = json.loads(_read(run_directory(root, key) / "manifest.json"))
    binding, context = manifest["binding"], manifest["context"]
    _require(
        reference == {"run_key": key, "manifest_hash": fingerprint(binding)}
        and binding.get("run_key") == key
        and binding.get("experiment_id") == store.scope
        and binding.get("context_sha256") == fingerprint(context)
        and context.get("research_only") is True
        and not context.get("historical_revision_scope")
        and context.get("run_key") == key
        and context.get("symbol") == review.get("symbol"),
        "Original research manifest differs",
    )
    # Verification reads exact commit/journal/spending; it cannot start or poll a workflow.
    client = TemporalResearchClient(cfg, store, root=root, address=cfg.temporal_address or "unused")
    journal_path = run_directory(root, key) / "operations.sqlite"
    _require(journal_path.is_file() and not journal_path.is_symlink(), "Original research journal missing")
    result = client._verified_result(reference, manifest)
    with closing(sqlite3.connect(journal_path.as_uri() + "?mode=ro", uri=True)) as db:
        _require(
            not db.execute("SELECT 1 FROM operations WHERE status='pending' LIMIT 1").fetchone()
            and not db.execute("SELECT 1 FROM provider_exchanges WHERE response IS NULL LIMIT 1").fetchone(),
            "Accepted research has unresolved provider operations",
        )
    _require(decision is None or result["decision"] == decision, "Decision differs from accepted research")
    thesis = store.get(review["symbol"], "thesis")
    _require(
        fingerprint(result) == descriptor["result_sha256"]
        and thesis
        and fingerprint(thesis) == descriptor["thesis_sha256"]
        and thesis.get("run_key") == key
        and thesis.get("independent_review") == review
        and thesis.get("decision") == result["decision"]
        and thesis.get("reviewed_at") == result["research_completed_at"]
        and timedelta(0)
        <= now() - dt(result["research_completed_at"])
        < timedelta(hours=cfg.research_cache_hours)
        and dt(result["decision"]["next_review"]) > now()
        and dt(result["research_completed_at"]) <= dt(review["reviewed_at"]) <= now(),
        "Accepted thesis is changed, stale or due for review",
    )
    _require(
        store.get(service.client_order_id(key), "intent") is None,
        "Research identity already has an execution intent",
    )
    times = result.get("team_report_times", {})
    _require(
        set(times) == {"business", "catalysts", "valuation", "adversarial"}
        and all(
            timedelta(0) <= now() - dt(stamp) < timedelta(hours=cfg.research_cache_hours)
            for stamp in times.values()
        ),
        "Accepted specialist report is stale or missing",
    )
    continuation = context.get("continuation", {})
    if continuation.get("mode") in {"current_refresh", "refresh_prerequisites"}:
        bundle = json.loads(_read(run_directory(root, key) / "continuation.json"))
        _require(fingerprint(bundle) == continuation.get("bundle_sha256"), "Accepted source bundle changed")
        delta = (
            bundle["evidence_delta"]
            if continuation["mode"] == "current_refresh"
            else bundle["ancestor_bundle"]["evidence_delta"]
        )
        _require(
            timedelta(0) <= now() - dt(delta["as_of"]) < timedelta(hours=cfg.research_cache_hours),
            "Original current-evidence cutoff expired",
        )
    claimed = store.get(key, "accepted_research_execution")
    expected = {"execution_run_key": execution_key, "descriptor": descriptor}
    _require(
        claimed is None or claimed == expected, "Accepted decision already assigned to another execution"
    )
    if claim and claimed is None:
        with store.db:
            store.db.execute(
                "INSERT INTO documents(scope,kind,key,body) VALUES(?,?,?,?)",
                (
                    store.scope,
                    "accepted_research_execution",
                    key,
                    dumps(expected),
                ),
            )
            store.db.execute(
                "INSERT INTO journal(scope,at,kind,body) VALUES (?,?,?,?)",
                (
                    store.scope,
                    now().isoformat(),
                    "accepted_research_execution_claimed",
                    dumps({"research_run_key": key, **expected}),
                ),
            )
    return result
