"""Prompt-cache reuse, shared evidence and per-specialist limits."""

import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from trader.config import Settings
from trader.models import dec
from trader.paper_dispatch import fingerprint
from trader.research_team import Budget, CachedPrefixChatOpenAI, Guard, ResearchDesk

READ = {"name": "read_source", "args": {}, "type": "tool_call"}
RATES = {"input_cost_per_million": "1", "output_cost_per_million": "5"}


def wire(messages):
    model = CachedPrefixChatOpenAI(
        model="gpt-6.1-terra", api_key="offline", use_responses_api=True, store=False
    )
    return model._get_request_payload(messages)["input"]


def note(number):
    return HumanMessage(content=f"Runtime budget: {number} tool calls remain")


def turn(*ids):
    return [
        AIMessage(content="", tool_calls=[{**READ, "id": i} for i in ids]),
        *[ToolMessage(content="passage " + i, tool_call_id=i, name="read_source") for i in ids],
    ]


def marked(item):
    body = item.get("content") if item.get("role") else item.get("output")
    return isinstance(body, list) and any("prompt_cache_breakpoint" in block for block in body)


def test_each_finished_step_is_cached_and_stays_identical_on_the_next_call():
    start = [SystemMessage(content="system"), HumanMessage(content="context")]
    first = wire([*start, *turn("a", "b"), note(9)])
    second = wire([*start, *turn("a", "b"), *turn("c"), note(8)])
    assert [marked(item) for item in first if item.get("type") == "function_call_output"] == [False, True]
    assert second[: len(first) - 1] == first[:-1]
    assert marked(second[-2]) and not marked(second[-1])


def request(messages, tools):
    schema = SimpleNamespace(json_schema={"type": "object"})
    return SimpleNamespace(
        messages=messages,
        tools=[{"name": name, "description": "", "schema": {}} for name in tools],
        system_message=None,
        response_format=SimpleNamespace(schema_spec=schema),
        tool_choice=None,
    )


TOOLS = ["read_source", "sum_cash_flows", "value_scenarios"]


def guard(role="valuation", **settings):
    budget = Budget(Settings(research_max_tool_calls=64, **RATES, **settings))
    return Guard(budget, role, set(TOOLS))


def names(tools):
    return [t["name"] for t in tools]


def use(g, name, count=1):
    req = SimpleNamespace(tool_call={"name": name, "id": "call", "args": {}})
    return [g.wrap_tool_call(req, lambda r: "ran") for _ in range(count)]


def test_tool_list_is_unchanged_when_the_final_report_is_due():
    g = guard()
    before = g._model_request(request([HumanMessage(content="x")], TOOLS))
    use(g, "read_source", g.specialist_allowance)
    _, tools, payload = g._model_request(request([HumanMessage(content="x")], TOOLS))
    assert tools == before[1] and names(tools) == TOOLS
    assert "tool_choice" not in before[2] and payload["tool_choice"] == "none"


def test_older_listings_are_not_rewritten_between_calls():
    listing = ToolMessage(content="d" * 9000, name="filing_documents", tool_call_id="a")
    messages = [HumanMessage(content="x"), AIMessage(content=""), listing, AIMessage(content="later")]
    assert Guard.bounded_messages(messages)[2].content == listing.content


def test_arithmetic_does_not_use_up_lookups_and_remains_available_after_them():
    g = guard(research_max_calculation_calls=3)
    use(g, "read_source", g.specialist_allowance)
    spent = g.budget.tools
    _, tools, payload = g._model_request(request([HumanMessage(content="x")], TOOLS))
    assert names(tools) == TOOLS
    assert payload["tool_choice"] == {
        "type": "allowed_tools",
        "mode": "auto",
        "tools": [{"type": "function", "name": n} for n in ("sum_cash_flows", "value_scenarios")],
    }
    assert use(g, "value_scenarios", 3) == ["ran"] * 3 and g.budget.tools == spent
    assert "allowance exhausted" in use(g, "value_scenarios")[0].content
    assert "allowance exhausted" in use(g, "read_source")[0].content
    assert g._model_request(request([HumanMessage(content="x")], TOOLS))[2]["tool_choice"] == "none"


def test_arithmetic_still_counts_as_a_tool_call_when_not_configured():
    g = guard()
    use(g, "value_scenarios", g.specialist_allowance)
    assert "allowance exhausted" in use(g, "read_source")[0].content


def usage(tokens):
    details = {"cache_creation": 0, "cache_read": 0}
    return [{"input_tokens": tokens, "output_tokens": 0, "input_token_details": details}]


def choice(g):
    return g._model_request(request([HumanMessage(content="x")], TOOLS))[2].get("tool_choice")


def test_specialist_must_finish_when_its_cost_limit_is_reached():
    g, other = guard(research_specialist_cost_usd="0.10"), None
    g.record_usage(usage(99_000), dec(0))
    assert choice(g) is None
    g.record_usage(usage(1_000), dec(0))
    assert choice(g) == "none" and not g.budget.failed
    assert "allowance exhausted" in use(g, "read_source")[0].content
    other = Guard(g.budget, "adversarial", set(TOOLS))
    assert choice(other) is None


def test_last_allowed_turn_must_be_the_report():
    g = guard(research_specialist_turns=3)
    g.record_usage(usage(1), dec(0))
    assert choice(g) is None
    g.record_usage(usage(1), dec(0))
    assert choice(g) == "none"


def test_correction_round_gets_its_own_limits():
    g = guard(research_specialist_turns=2, research_max_calculation_calls=1)
    g.record_usage(usage(1), dec(0))
    use(g, "value_scenarios")
    assert choice(g) == "none"
    g.budget.correction_tool_limits = {"valuation": 6}
    assert choice(g) is None
    assert use(g, "value_scenarios") == ["ran"]


def test_limits_survive_a_restart_and_old_checkpoints_still_load():
    g = guard(research_specialist_turns=2, research_max_calculation_calls=1)
    g.record_usage(usage(1), dec(0))
    use(g, "value_scenarios")
    saved = g.budget.checkpoint()
    again = Budget(g.budget.cfg)
    again.restore(saved)
    assert choice(Guard(again, "valuation", set(TOOLS))) == "none"
    for name in ("role_usage", "role_calculation_calls"):
        saved.pop(name)
    older = Budget(g.budget.cfg)
    older.restore(saved)
    assert older.role_usage == {}


def test_unset_limits_leave_the_configuration_identity_unchanged():
    dumped = Settings().model_dump(mode="json")
    assert not {k for k in dumped if k.startswith("research_specialist") or "calculation_calls" in k}
    assert fingerprint(Settings()) != fingerprint(Settings(research_specialist_turns=5))


@pytest.mark.parametrize("size,pages", [(7200, 1), (8000, 1), (8001, 2), (12400, 2)])
def test_a_small_remainder_is_returned_with_the_page(size, pages):
    source = {"content": "x" * (size - 2)}  # Two characters are the JSON quotes.
    offset, count = 0, 0
    while offset is not None:
        page = ResearchDesk.original_source_page("id", source, offset)
        offset, count = page["next_offset"], count + 1
    assert count == pages


def desk_with(sources, reports, correction=None):
    return SimpleNamespace(
        sources={s["id"]: s for s in sources},
        reports=reports,
        correction=correction,
        original_source_page=ResearchDesk.original_source_page,
    )


def passage(name, size=12000):
    return {"id": name, "source": "SEC EDGAR filing passage", "content": name[0] * size}


CONTRARY = {"id": "x-1", "source": "X API", "content": {"perspective": "contrary", "posts": ["bear"]}}


def test_cited_pages_are_handed_over_instead_of_fetched_again():
    sources = [passage("p1"), passage("p2"), CONTRARY, {"id": "n", "source": "News", "content": "n"}]
    reports = {"business": {"evidence_ids": ["p1", "n"]}, "valuation": {"evidence_ids": ["p2"]}}
    desk = desk_with(sources, reports)
    valuation = ResearchDesk.source_handoff(desk, "valuation")
    assert [p["id"] for p in valuation["pages"]] == ["p1"]
    assert valuation["pages"][0]["content"] == json.dumps("p" * 12000)
    critic = ResearchDesk.source_handoff(desk, "adversarial")
    assert [p["id"] for p in critic["pages"]] == ["x-1", "p2"]
    assert ResearchDesk.source_handoff(desk, "business") is None


def test_correction_handoff_uses_the_previous_report_and_critique():
    previous = {"valuation": {"evidence_ids": ["p1"]}, "adversarial": {"evidence_ids": ["p2", "p1"]}}
    desk = desk_with([passage("p1"), passage("p2")], {}, {"reports": previous})
    assert [p["id"] for p in ResearchDesk.source_handoff(desk, "valuation")["pages"]] == ["p1", "p2"]


def test_handoff_is_bounded_and_names_what_was_left_out():
    sources = [passage(f"p{i}") for i in range(9)]
    desk = desk_with(sources, {"business": {"evidence_ids": [s["id"] for s in sources]}})
    handoff = ResearchDesk.source_handoff(desk, "valuation")
    assert len(json.dumps(handoff["pages"])) < 65_000
    assert len(handoff["pages"]) + len(handoff["omitted_ids"]) == 9 and handoff["omitted_ids"]


@pytest.mark.parametrize(
    "choice",
    ["none", {"type": "allowed_tools", "mode": "auto", "tools": [{"type": "function", "name": "add"}]}],
)
def test_tool_restriction_reaches_the_provider_with_the_full_tool_list(choice):
    model = CachedPrefixChatOpenAI(
        model="gpt-6.1-terra", api_key="offline", use_responses_api=True, store=False
    )
    schema = {"name": "add", "description": "", "parameters": {"type": "object", "properties": {}}}
    bound = model.bind_tools([schema, {**schema, "name": "read"}], tool_choice=choice)
    sent = model._get_request_payload([HumanMessage(content="x")], **bound.kwargs)
    assert sent["tool_choice"] == choice and [t["name"] for t in sent["tools"]] == ["add", "read"]
