import asyncio
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from trader.research_checkpoint import ResearchCancelled, ResearchCheckpoint
from trader.research_deadline import StageDeadline
from trader.research_journal import Journal
from trader.research_transport import ResearchTransport
from trader.research_workflow import ResearchActivities, stage_deadline_check


class Desk:
    def checkpoint(self):
        return {"calls": 0}

    def restore(self, saved):
        pass


@pytest.fixture
def clock():
    current = [datetime(2026, 12, 1, 14, tzinfo=UTC)]
    stop = Event()
    guard = StageDeadline(
        SimpleNamespace(started_time=current[0], start_to_close_timeout=timedelta(seconds=2)),
        stop,
        clock=lambda: current[0],
    )
    return current, stop, guard


def test_exact_temporal_deadline_boundary_and_cancellation(clock):
    current, stop, guard = clock
    guard()
    current[0] = guard.deadline - timedelta(microseconds=1)
    guard()
    current[0] = guard.deadline
    with pytest.raises(ResearchCancelled):
        guard()
    assert stop.is_set()
    current[0] -= timedelta(seconds=1)
    with pytest.raises(ResearchCancelled):
        guard()


@pytest.mark.parametrize("where", ["before_dispatch", "preflight", "after_begin"])
def test_late_guard_or_journal_admission_never_calls_tool(tmp_path, clock, where, monkeypatch):
    current, _, guard = clock
    path = tmp_path / "private" / "operations.sqlite"
    called = []
    with Journal(path, {"run": "one"}).lease() as journal:

        def expire():
            current[0] = guard.deadline

        checkpoint = ResearchCheckpoint(
            journal,
            path.parent / "graph.sqlite",
            phase="initial",
            role="valuation",
            thread_id="one",
            deadline_check=guard,
            before_dispatch=expire if where == "before_dispatch" else None,
        )
        checkpoint.attach_desk(Desk())
        if where == "after_begin":
            begin = journal.begin

            def late_begin(*args, **kwargs):
                result = begin(*args, **kwargs)
                expire()
                return result

            monkeypatch.setattr(journal, "begin", late_begin)
        try:
            with pytest.raises(ResearchCancelled):
                checkpoint.call(
                    "tool",
                    "valuation",
                    "one",
                    {},
                    lambda: called.append(True),
                    preflight=expire if where == "preflight" else None,
                )
            assert not called
            count = journal._connection().execute("SELECT count(*) FROM operations").fetchone()[0]
            assert count == (1 if where == "after_begin" else 0)
        finally:
            checkpoint.close()


@pytest.mark.parametrize("expire_before_send", [False, True, "exchange"])
def test_provider_deadline_blocks_new_send_but_preserves_inflight_response(
    tmp_path, clock, expire_before_send, monkeypatch
):
    current, _, guard = clock
    sends = []

    def server(request):
        sends.append(1)
        current[0] = guard.deadline + timedelta(seconds=1)
        return httpx.Response(200, json={"id": "received-after-deadline"})

    path = tmp_path / "private" / "operations.sqlite"
    with Journal(path, {"run": "one"}).lease() as journal:
        checkpoint = ResearchCheckpoint(
            journal,
            path.parent / "graph.sqlite",
            phase="initial",
            role="valuation",
            thread_id="one",
            deadline_check=guard,
        )
        checkpoint.attach_desk(Desk())
        if expire_before_send == "exchange":
            exchange = journal.exchange

            def slow_exchange(key, request_hash, identifier, request, send, **kwargs):
                def delayed_send():
                    current[0] = guard.deadline
                    return send()

                return exchange(key, request_hash, identifier, request, delayed_send, **kwargs)

            monkeypatch.setattr(journal, "exchange", slow_exchange)

        def handler():
            identifier = checkpoint.record_dispatch({"fixture": "exact"})
            if expire_before_send is True:
                current[0] = guard.deadline
            with httpx.Client(transport=ResearchTransport(httpx.MockTransport(server))) as client:
                return client.post(
                    "https://api.openai.com/v1/responses",
                    json={"model": "fixture"},
                    headers={"X-Client-Request-Id": identifier},
                ).json()

        try:
            if expire_before_send:
                with pytest.raises(ResearchCancelled):
                    checkpoint.call("model", "valuation", "one", {}, handler)
                assert not sends
                assert journal._connection().execute("SELECT count(*)FROM provider_exchanges").fetchone()[
                    0
                ] == (1 if expire_before_send == "exchange" else 0)
                assert (
                    journal._connection().execute("SELECT status FROM operations").fetchone()[0] == "pending"
                )
                assert (
                    journal._connection()
                    .execute("SELECT count(*) FROM provider_exchanges WHERE response IS NOT NULL")
                    .fetchone()[0]
                    == 0
                )
            else:
                assert checkpoint.call("model", "valuation", "one", {}, handler) == {
                    "id": "received-after-deadline"
                }
                assert sends == [1]
                assert (
                    journal._connection().execute("SELECT status FROM operations").fetchone()[0] == "complete"
                )
                assert (
                    journal._connection()
                    .execute("SELECT response IS NOT NULL FROM provider_exchanges")
                    .fetchone()[0]
                    == 1
                )
                with pytest.raises(ResearchCancelled):
                    checkpoint.call("model", "valuation", "two", {}, handler)
                assert sends == [1]
        finally:
            checkpoint.close()


def test_activity_propagates_actual_started_time_and_configured_timeout(monkeypatch, clock):
    import trader.research_workflow as module

    current, _, _ = clock
    expected = current[0] + timedelta(minutes=30)
    monkeypatch.setattr(module.activity, "in_activity", lambda: True)
    monkeypatch.setattr(
        module.activity,
        "info",
        lambda: SimpleNamespace(started_time=current[0], start_to_close_timeout=timedelta(minutes=30)),
    )
    monkeypatch.setattr(module.activity, "heartbeat", lambda: None)
    seen = []

    def handler(request):
        seen.append(stage_deadline_check().deadline)
        return {"status": "complete", "receipt_ref": "complete:one"}

    asyncio.run(
        ResearchActivities(handler).research_stage(
            {"run_key": "one", "manifest_hash": "a" * 64, "stage": "commit"}
        )
    )
    assert seen == [expected]
    assert stage_deadline_check() is None


def test_cached_replay_obeys_deadline_without_new_dispatch(tmp_path, clock):
    current, _, guard = clock
    path = tmp_path / "private" / "operations.sqlite"
    calls = []
    with Journal(path, {"run": "one"}).lease() as journal:
        checkpoint = ResearchCheckpoint(
            journal,
            path.parent / "graph.sqlite",
            phase="initial",
            role="valuation",
            thread_id="one",
            deadline_check=guard,
        )
        checkpoint.attach_desk(Desk())
        try:

            def handler():
                calls.append(1)
                return {"saved": True}

            for _ in range(2):
                assert checkpoint.call("tool", "valuation", "one", {}, handler) == {"saved": True}
            assert calls == [1]
            current[0] = guard.deadline
            with pytest.raises(ResearchCancelled):
                checkpoint.call("tool", "valuation", "one", {}, handler)
            assert calls == [1]
            assert journal._connection().execute("SELECT status FROM operations").fetchall() == [
                ("complete",)
            ]
        finally:
            checkpoint.close()


def test_missing_timeout_or_naive_started_time_refuses(clock):
    current, stop, _ = clock
    with pytest.raises(ValueError, match="timeout"):
        StageDeadline(SimpleNamespace(started_time=current[0], start_to_close_timeout=None), stop)
    with pytest.raises(ValueError, match="timezone"):
        StageDeadline(
            SimpleNamespace(
                started_time=current[0].replace(tzinfo=None), start_to_close_timeout=timedelta(seconds=1)
            ),
            stop,
        )


def test_acquisition_checks_deadline_after_slow_preflight(tmp_path, clock):
    from trader.research_stages import ResearchStages

    current, stop, guard = clock
    stage = ResearchStages.__new__(ResearchStages)
    stage.deadline_check = guard

    def slow_guard():
        current[0] = guard.deadline

    stage.before_dispatch = slow_guard
    budget = SimpleNamespace(checkpoint=dict, check=lambda: None)
    called = []
    with Journal(tmp_path / "private" / "operations.sqlite", {"run": "one"}).lease() as journal:
        with pytest.raises(ResearchCancelled):
            stage._acquire_call(journal, "source", {}, lambda: called.append(True), budget, stop)
        assert not called
        assert journal._connection().execute("SELECT count(*)FROM operations").fetchone()[0] == 0
