"""Stage setup timing is diagnostic only and is reported before the first dispatch."""

from test_research_continuation import parent  # noqa: F401
from test_research_continuation_integration import composed, invoke  # noqa: F401


def test_first_dispatch_reports_setup_seconds_without_changing_the_stage(composed, monkeypatch):  # noqa: F811
    _, _, _, engine, model, _, _ = composed
    events = []
    monkeypatch.setattr(
        "trader.research_stages.emit",
        lambda name, payload, **context: events.append((name, payload, context)),
    )
    checks = []
    engine.before_dispatch = lambda: checks.append(len(model.calls))
    for stage in ("acquisition", "import"):
        invoke(engine, stage)
    assert events == []  # no specialist dispatch yet
    receipt = invoke(engine, "valuation")
    name, payload, context = events[0]
    assert name == "research_stage_timing" and context == {"run_key": "child"}
    assert payload["phase"] == "initial" and payload["role"] == "valuation"
    assert {
        "entry_continuation_check",
        "delegation_dispatch_check",
        "activity_start_to_first_dispatch",
    } <= set(payload["seconds"])
    assert all(isinstance(v, float) and v >= 0 for v in payload["seconds"].values())
    assert checks[0] == 0  # timing was captured before any model call
    assert invoke(engine, "valuation") == receipt
    assert len(events) == 1  # cached replay performs no new dispatch


def test_lost_timing_event_cannot_block_research(composed, monkeypatch):  # noqa: F811
    _, _, _, engine, model, _, _ = composed

    class TimingOnlyFailure:
        def emit(self, name, phase, payload, context):
            if name == "research_stage_timing":
                raise OSError("outbox unavailable")

    monkeypatch.setattr("trader.observability._sink", TimingOnlyFailure())
    for stage in ("acquisition", "import", "valuation"):
        invoke(engine, stage)
    assert "Valuation" in model.calls
