"""Calculation provenance is mandatory; one bounded correction never fabricates it."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_claim_coverage import desk, valuation

from trader.research_team import (
    MissingCalculationEvidence,
    ResearchLimit,
    Valuation,
    calculation_evidence,
)


def scenario():
    worker = desk()
    refs = ["tax", "shares", "working-capital"]
    for ref in refs:
        worker.sources[ref] = {
            "id": ref,
            "source": "SEC EDGAR filing passage",
            "content": "Original disclosure",
        }
    calculation = {
        "financial_provenance": {"source_id": "filing"},
        "normalization_bridge": {"evidence_ids": ["filing", *refs]},
        "bear_value": "90.15",
        "base_value": "142.77",
        "bull_value": "200.90",
    }
    worker.calculations["calculation-selected"] = calculation
    report = valuation()
    report.update(
        calculation_id="calculation-selected",
        **{k: calculation[k] for k in ("bear_value", "base_value", "bull_value")},
    )
    return worker, report, refs


def test_selected_dependency_omission_is_typed_and_original_report_is_preserved():
    worker, report, refs = scenario()
    original = copy.deepcopy(report)
    with pytest.raises(MissingCalculationEvidence) as caught:
        worker.validate(Valuation, report)
    assert caught.value.missing == {"normalization_bridge": sorted(refs)}
    assert report == original
    assert worker.budget.events[-1][1]["report"] == original


def test_dependency_contract_includes_every_existing_group_without_calculation_ids():
    calculation = {
        "financial_provenance": {
            "source_id": "facts",
            "capital_expenditure_source": {"evidence_ids": ["capex"]},
        },
        "inputs": {"finite_cash_adjustments": [{"evidence_ids": ["finite"]}]},
    }
    for name in (
        "normalization_bridge",
        "operating_forecast",
        "annual_operating_forecast",
        "variation_provenance",
    ):
        calculation[name] = {"evidence_ids": [name, name]}
    result = calculation_evidence(calculation)
    assert result == {
        "financial_input": ["facts"],
        "capital_expenditure": ["capex"],
        "finite_cash_adjustments": ["finite"],
        **{
            name: [name]
            for name in (
                "normalization_bridge",
                "operating_forecast",
                "annual_operating_forecast",
                "variation_provenance",
            )
        },
    }


@pytest.mark.parametrize("outcome", ["correct", "withdraw", "repeat", "budget", "synthesis", "mismatch"])
def test_correction_is_one_bounded_attempt_and_never_changes_report_itself(outcome):
    worker, report, refs = scenario()
    repaired = copy.deepcopy(report)
    repaired["evidence_ids"] += refs
    if outcome == "withdraw":
        repaired.update(calculation_id=None, bear_value=None, base_value=None, bull_value=None)
        repaired["evidence_ids"] = ["filing"]
        repaired["normalization_review"]["unresolved_material_gaps"] = True
    if outcome == "budget":
        worker.budget.failed = True
    if outcome == "synthesis":
        worker.continuation["reviewed_synthesis"] = {}
    if outcome == "mismatch":
        report["base_value"] = "999"
    agent = Mock()
    agent.invoke.side_effect = [
        {"structured_response": report, "messages": []},
        {"structured_response": report if outcome == "repeat" else repaired, "messages": []},
    ]
    if outcome in {"repeat", "synthesis", "mismatch", "budget"}:
        with pytest.raises(ResearchLimit if outcome == "budget" else ValueError):
            worker.invoke_report(agent, Valuation, {}, {})
    else:
        assert worker.invoke_report(agent, Valuation, {}, {})["structured_response"] == repaired
    assert agent.invoke.call_count == (1 if outcome in {"budget", "synthesis", "mismatch"} else 2)
    assert report["evidence_ids"] == ["filing"]
    if agent.invoke.call_count == 2:
        prompt = json.loads(agent.invoke.call_args.args[0]["messages"][-1]["content"])
        assert prompt["missing_calculation_evidence"] == {"normalization_bridge": sorted(refs)}
        assert "Do not automatically append IDs" in prompt["validation_error"]


def test_durable_missing_dependency_correction_cannot_repeat_after_restart(tmp_path):
    from trader.research_checkpoint import ResearchCheckpoint
    from trader.research_journal import Journal

    worker, report, _ = scenario()
    agent = Mock()
    agent.name = "valuation"
    agent.get_state.return_value = SimpleNamespace(config={})
    agent.invoke.side_effect = [{"structured_response": report, "messages": []}, SystemExit("crash")]
    path = tmp_path / "private" / "operations.sqlite"
    with Journal(path, {"run": "dependency-correction"}).lease() as journal:
        checkpoint = ResearchCheckpoint(
            journal, path.parent / "graph.sqlite", phase="initial", role="valuation", thread_id="one"
        )
        checkpoint.attach_desk(worker)
        worker.checkpoints["valuation"] = checkpoint
        with pytest.raises(SystemExit):
            worker.invoke_report(agent, Valuation, {}, {})
        saved = journal.load_state()
        assert any(kind == "research_rejected_report" for kind, _ in saved["budget"]["events"])
        resumed, _, _ = scenario()
        resumed.restore(saved)
        checkpoint.attach_desk(resumed, restore=False)
        resumed.checkpoints["valuation"] = checkpoint
        agent.invoke.side_effect = [{"structured_response": report, "messages": []}]
        before = agent.invoke.call_count
        with pytest.raises(MissingCalculationEvidence):
            resumed.invoke_report(agent, Valuation, {}, {})
        assert agent.invoke.call_count == before + 1
        checkpoint.close()
