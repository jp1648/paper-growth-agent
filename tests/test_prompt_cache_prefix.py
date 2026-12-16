import copy

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from trader.research_team import CachedPrefixChatOpenAI, mark_cacheable_prefix

MARKED = {"mode": "explicit"}


def model():
    return CachedPrefixChatOpenAI(
        model="gpt-6.1-terra", api_key="offline", use_responses_api=True, store=False
    )


def wire(messages):
    return model()._get_request_payload(messages)["input"]


def test_stable_context_is_marked_on_the_wire_and_budget_note_is_not():
    # The provider caches at the latest message by default. The budget note is the
    # latest message and changes every call, so the stable context needs its own marker.
    context = HumanMessage(content="stable research context")
    first = [SystemMessage(content="system"), context, HumanMessage(content="Runtime budget: 5 tool calls")]
    saved = copy.deepcopy(first)
    sent = wire(first)

    assert sent[1]["content"] == [
        {"type": "input_text", "text": "stable research context", "prompt_cache_breakpoint": MARKED}
    ]
    assert sent[2]["content"] == "Runtime budget: 5 tool calls"
    assert first == saved

    call = {"name": "read_source", "args": {}, "id": "one", "type": "tool_call"}
    later = [
        *first[:2],
        AIMessage(content="", tool_calls=[call]),
        ToolMessage(content="x", tool_call_id="one"),
        HumanMessage(content="Runtime budget: 4 tool calls"),
    ]
    again = wire(later)

    # Everything up to and including the marked message is identical on the next call.
    assert again[:2] == sent[:2]
    assert str(again).count("prompt_cache_breakpoint") == 2  # The context and the finished tool step.
    assert again[-1]["content"] == "Runtime budget: 4 tool calls"


def test_budget_note_alone_and_structured_content_are_left_alone():
    note = [{"role": "user", "content": "Runtime budget: 5 tool calls"}]
    assert mark_cacheable_prefix({"input": copy.deepcopy(note)})["input"] == note
    blocks = [{"role": "user", "content": [{"type": "input_text", "text": "already structured"}]}]
    assert mark_cacheable_prefix({"input": copy.deepcopy(blocks)})["input"] == blocks
    assert mark_cacheable_prefix({"input": "plain"}) == {"input": "plain"}
