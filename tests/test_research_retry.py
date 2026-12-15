"""Retries of one durable model call: what is resent, what it is charged, and what never is."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain.agents.structured_output import StructuredOutputValidationError
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from trader.config import Settings
from trader.models import dec
from trader.research_accounting import AccountingEvidenceError, _prior_cost
from trader.research_checkpoint import PausedOperation, ResearchCancelled, ResearchCheckpoint
from trader.research_journal import Journal
from trader.research_team import Budget, Guard, ResearchLimit
from trader.research_transport import ResearchTransport
from trader.research_workflow import ResearchActivities, ResearchWorkflow, start_research_workflow

CFG = Settings(model="fixture", input_cost_per_million="1", output_cost_per_million="1")
CALL = dec("0.000017")


class Desk:
    def __init__(self, cfg=CFG):
        self.budget = Budget(cfg)

    def checkpoint(self):
        return {"budget": self.budget.checkpoint()}

    def restore(self, state):
        self.budget.restore(state["budget"])


def research_request(**kwargs):
    values = {
        "messages": [HumanMessage(content="Investigate")],
        "tools": [],
        "system_message": None,
        "model_settings": {},
        "response_format": SimpleNamespace(schema_spec=SimpleNamespace(json_schema={})),
        **kwargs,
    }
    return SimpleNamespace(**values, override=lambda **new: research_request(**{**values, **new}))


def reply(text='{"answer": 1}', *, incomplete=None, refusal=False):
    part = (
        {"type": "refusal", "refusal": text}
        if refusal
        else {"type": "output_text", "text": text, "annotations": []}
    )
    return httpx.Response(
        200,
        json={
            "id": "resp_fixture",
            "object": "response",
            "created_at": 1,
            "model": "fixture",
            "status": "incomplete" if incomplete else "completed",
            "error": None,
            "incomplete_details": {"reason": incomplete} if incomplete else None,
            "output": [
                {
                    "type": "message",
                    "id": "msg_fixture",
                    "role": "assistant",
                    "status": "completed",
                    "content": [part],
                }
            ],
            "usage": {
                "input_tokens": 12,
                "output_tokens": 5,
                "total_tokens": 17,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        },
    )


def refused(status, code="overloaded", headers=None):
    return httpx.Response(status, json={"error": {"message": code, "code": code}}, headers=headers)


class Run:
    """One leased research role whose provider replies come from a script."""

    def __init__(self, tmp_path, script, *, cfg=CFG, stop=None):
        self.path = tmp_path / "private" / "operations.sqlite"
        self.script, self.cfg, self.stop = list(script), cfg, stop
        self.sent, self.waits = [], []

    def server(self, request):
        self.sent.append(json.loads(request.read()))
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def __call__(self):
        with Journal(self.path, {"run": "retry"}).lease() as journal:
            checkpoint = ResearchCheckpoint(
                journal,
                self.path.parent / "graph.sqlite",
                phase="initial",
                role="business",
                thread_id="retry",
                stop_event=self.stop,
            )
            checkpoint.pause = self.waits.append
            desk = self.desk = Desk(self.cfg)
            checkpoint.attach_desk(desk)
            guard = Guard(desk.budget, "business", set(), checkpoint=checkpoint)
            with httpx.Client(transport=ResearchTransport(httpx.MockTransport(self.server))) as client:
                model = ChatOpenAI(
                    model="fixture",
                    api_key="fixture-only",
                    use_responses_api=True,
                    store=False,
                    max_retries=0,
                    http_client=client,
                )

                def handler(updated):
                    message = model.invoke(updated.messages, **updated.model_settings)
                    try:
                        json.loads(message.text)
                    except ValueError as error:
                        raise StructuredOutputValidationError("Decision", error, message) from error
                    return ModelResponse(result=[message])

                try:
                    return guard.wrap_model_call(research_request(), handler)
                finally:
                    self.evidence = journal.accounting_evidence()
                    checkpoint.close()

    def charges(self):
        return [body for kind, body in self.desk.budget.events if kind == "model_cost"]

    def settled(self):
        """What closing the run now would charge, using only its saved evidence."""
        budget = self.evidence["prestate"]["budget"]
        return _prior_cost(budget, self.cfg, {"day": budget["day"], "durable_allowance": budget["limit"]})


@pytest.mark.parametrize("status", [429])
def test_rejected_call_is_retried_after_increasing_waits_at_no_charge(tmp_path, status):
    run = Run(tmp_path, [refused(status), refused(status), reply()])
    assert "answer" in run().result[0].text
    assert len(run.sent) == 3 and run.sent[0] == run.sent[1] == run.sent[2]
    assert len(run.waits) == 2 and 0 < run.waits[0] < run.waits[1]
    assert run.desk.budget.reserved == CALL and run.desk.budget.models == 3
    assert run.settled() == (CALL, True)


def test_provider_requested_wait_is_honoured_within_a_bound(tmp_path):
    script = [
        refused(429, headers={"retry-after": "30"}),
        refused(429, headers={"retry-after": "9999"}),
        reply(),
    ]
    run = Run(tmp_path, script)
    run()
    assert run.waits == [30, 60]


@pytest.mark.parametrize("error", [httpx.ConnectError("down"), httpx.ConnectTimeout("down")])
def test_call_that_never_left_is_retried_at_no_charge(tmp_path, error):
    run = Run(tmp_path, [error, reply()])
    run()
    assert len(run.sent) == 2 and run.desk.budget.reserved == CALL


@pytest.mark.parametrize(
    "failure",
    [refused(500), refused(503), httpx.ReadTimeout("lost"), httpx.ReadError("lost")],
    ids=["500", "503", "read-timeout", "read-error"],
)
def test_call_that_may_have_been_charged_costs_its_full_reservation(tmp_path, failure):
    run = Run(tmp_path, [failure, reply()])
    run()
    lost, answered = run.charges()
    assert lost["charge_basis"] == "reserved_upper_bound"
    assert lost["estimated_usd"] > answered["estimated_usd"] == CALL
    assert run.desk.budget.reserved == lost["estimated_usd"] + CALL
    assert run.settled() == (run.desk.budget.reserved, True)


def test_tampered_upper_bound_charge_is_rejected(tmp_path):
    run = Run(tmp_path, [refused(503), reply()])
    run()
    budget = run.evidence["prestate"]["budget"]
    record = {"day": budget["day"], "durable_allowance": budget["limit"]}
    charge = next(body for kind, body in budget["events"] if kind == "model_cost")
    charge["estimated_usd"] = dec("0.000001")
    with pytest.raises(AccountingEvidenceError):
        _prior_cost(budget, CFG, record)


@pytest.mark.parametrize(
    "bad",
    [reply("I will stop here"), reply("I will stop", incomplete="max_output_tokens")],
    ids=["prose", "cut-off"],
)
def test_unreadable_answer_is_asked_for_once_more_with_a_correction(tmp_path, bad):
    run = Run(tmp_path, [bad, reply()])
    assert "answer" in run().result[0].text
    first, second = (json.dumps(body["input"]) for body in run.sent)
    assert "could not be read" not in first and "could not be read" in second
    assert "Investigate" in second
    assert run.desk.budget.reserved == 2 * CALL
    assert run.settled() == (2 * CALL, True)


def test_second_unreadable_answer_stops_with_both_calls_charged(tmp_path):
    run = Run(tmp_path, [reply("no"), reply("no")])
    with pytest.raises(ResearchLimit, match="unreadable"):
        run()
    assert len(run.sent) == 2
    assert run.evidence["key"] is None and run.settled() == (2 * CALL, True)


def test_complete_but_cut_off_answer_is_also_retried(tmp_path):
    run = Run(tmp_path, [reply(incomplete="max_output_tokens"), reply()])
    run()
    assert len(run.sent) == 2 and run.desk.budget.reserved == 2 * CALL


@pytest.mark.parametrize(
    "answer", [reply("no", refusal=True), reply("no", incomplete="content_filter")], ids=["refusal", "filter"]
)
def test_refusals_are_not_retried(tmp_path, answer):
    run = Run(tmp_path, [answer])
    with pytest.raises(Exception):  # noqa: B017 - any stop is acceptable; a second call is not
        run()
    assert len(run.sent) == 1


@pytest.mark.parametrize(
    "answer",
    [refused(429, "insufficient_quota"), refused(429, "billing_not_active"), refused(401), refused(400)],
)
def test_account_and_request_problems_stop_at_once_at_a_known_zero_cost(tmp_path, answer):
    run = Run(tmp_path, [answer])
    with pytest.raises(ResearchLimit):
        run()
    assert len(run.sent) == 1 and run.waits == []
    assert run.evidence["key"] is None and run.settled() == (dec(0), True)


def test_retries_stop_after_three_attempts_and_replay_sends_nothing(tmp_path):
    run = Run(tmp_path, [refused(429)] * 3)
    for _ in range(2):
        with pytest.raises(ResearchLimit, match="3 attempts"):
            run()
        assert len(run.sent) == 3


def test_retry_cannot_exceed_the_run_limit(tmp_path):
    cfg = CFG.model_copy(update={"research_max_cost_usd": dec("0.0078"), "research_max_output_tokens": 5000})
    run = Run(tmp_path, [refused(503), reply()], cfg=cfg)
    with pytest.raises(ResearchLimit, match="cost limit"):
        run()
    assert len(run.sent) == 1 and run.settled()[0] <= cfg.research_max_cost_usd


def test_crash_between_attempts_does_not_repeat_the_failed_call(tmp_path):
    run = Run(tmp_path, [refused(503), SystemExit("killed mid-call"), reply()])
    with pytest.raises(SystemExit):
        run()
    run()
    assert len(run.sent) == 3 and not run.script
    assert [c.get("charge_basis") for c in run.charges()] == ["reserved_upper_bound"] * 2 + [None]
    assert run.settled() == (run.desk.budget.reserved, True)


def test_crash_after_the_answer_was_saved_reuses_it(tmp_path, monkeypatch):
    run = Run(tmp_path, [reply()])
    with monkeypatch.context() as patch:
        patch.setattr(Guard, "record_usage", lambda *a, **k: (_ for _ in ()).throw(SystemExit()))
        with pytest.raises(SystemExit):
            run()
    run()
    assert len(run.sent) == 1 and run.desk.budget.reserved == CALL


def test_interrupted_tool_call_still_needs_review(tmp_path):
    path = tmp_path / "private" / "operations.sqlite"
    with Journal(path, {"run": "tool"}).lease() as journal:
        checkpoint = ResearchCheckpoint(
            journal, path.parent / "graph.sqlite", phase="initial", role="business", thread_id="tool"
        )
        checkpoint.attach_desk(Desk())

        def killed():
            raise SystemExit

        with pytest.raises(SystemExit):
            checkpoint.call("tool", "business", "one", {}, killed)
        with pytest.raises(PausedOperation):
            checkpoint.call("tool", "business", "one", {}, killed, lost=lambda: pytest.fail("repeated"))
        checkpoint.close()


def test_waiting_to_retry_ends_at_once_when_research_is_cancelled(tmp_path):
    from threading import Event

    stop = Event()
    stop.set()
    path = tmp_path / "private" / "operations.sqlite"
    checkpoint = ResearchCheckpoint(
        Journal(path, {"run": "stop"}),
        path.parent / "graph.sqlite",
        phase="initial",
        role="business",
        thread_id="stop",
        stop_event=stop,
    )
    with pytest.raises(ResearchCancelled):
        checkpoint.pause(3600)
    checkpoint.close()


def test_temporal_retries_a_lost_worker_but_not_a_failed_stage(monkeypatch):
    from datetime import timedelta

    from temporalio import activity

    from trader import research_workflow

    monkeypatch.setattr(research_workflow.RECOVERY_POLICY, "initial_interval", timedelta(milliseconds=50))

    async def exercise():
        calls = []

        @activity.defn(name="research_stage")
        async def flaky(request):
            calls.append(request["stage"])
            if request["stage"] == "business" and calls.count("business") == 1:
                await asyncio.sleep(60)  # No heartbeat: the same signal as a killed worker.
            return {"status": "complete", "receipt_ref": f"journal:{request['stage']}"}

        async with await WorkflowEnvironment.start_local() as env:
            async with Worker(
                env.client, task_queue="lost", workflows=[ResearchWorkflow], activities=[flaky]
            ):
                handle = await start_research_workflow(env.client, "paper:PG:lost", "a" * 64, "lost")
                assert (await asyncio.wait_for(handle.result(), 45))["state"] == "complete"
                assert calls.count("business") == 2 and calls.count("acquisition") == 1
                history = await handle.fetch_history()
            await Replayer(workflows=[ResearchWorkflow]).replay_workflow(history)

            failed = []

            def broken(request):
                failed.append(request["stage"])
                raise RuntimeError("stage bug")

            activities = ResearchActivities(broken)
            async with Worker(
                env.client,
                task_queue="failed",
                workflows=[ResearchWorkflow],
                activities=[activities.research_stage],
            ):
                handle = await start_research_workflow(env.client, "paper:PG:failed", "a" * 64, "failed")
                for _ in range(100):
                    if (await handle.query(ResearchWorkflow.status))["state"] == "blocked":
                        break
                    await asyncio.sleep(0.05)
                await asyncio.sleep(0.5)
                assert failed == ["acquisition"]

    asyncio.run(exercise())
