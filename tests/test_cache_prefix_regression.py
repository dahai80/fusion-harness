"""Cache-discipline meta-test (issue #235, HarnessTax arXiv 2612.05657).

Replays a multi-turn session's provider-bound prefix (system prompt +
tool definitions + retained history) through the funnel-equivalent
stages and asserts byte-stable append-only growth. Any stage that
rewrites an earlier prefix byte must be flagged; tool definitions never
invoked across the sampled session are reported as tax candidates.
Deterministic, zero model calls.
"""

import logging

from fusion_harness.cache_discipline import prefix_regression_report

logging.getLogger().setLevel(logging.CRITICAL)

TOOLS = [
    {"name": "read_file", "schema_json": '{"path":"string"}'},
    {"name": "write_file", "schema_json": '{"path":"string","body":"string"}'},
    {"name": "grep", "schema_json": '{"pattern":"string"}'},
]


def _turn(system, history, tools=None):
    return {"system": system, "tools": tools or TOOLS, "history": history}


def _append_only_session():
    sys_prompt = "You are the fusion kernel. Tools follow."
    turn0 = _turn(sys_prompt, [{"role": "user", "content": "read the config"}])
    turn1 = _turn(
        sys_prompt,
        turn0["history"]
        + [{"role": "assistant", "content": "reading"}, {"role": "user", "content": "now grep"}],
    )
    turn2 = _turn(
        sys_prompt,
        turn1["history"] + [{"role": "assistant", "content": "grepped"}],
    )
    return [turn0, turn1, turn2]


def test_stable_append_only_session_passes():
    report = prefix_regression_report(_append_only_session(), TOOLS, ["read_file", "grep"])
    assert report["unstable_turns"] == []
    assert report["masked_ok"] is True


def test_rewritten_prefix_byte_is_flagged():
    session = _append_only_session()
    session[2]["system"] = "You are the fusion kernel v2. Tools follow."
    report = prefix_regression_report(session, TOOLS, ["read_file"])
    assert report["unstable_turns"] == [2]
    assert report["unstable_reasons"] and "rewrote prefix" in report["unstable_reasons"][0]


def test_mid_sequence_history_edit_is_flagged():
    session = _append_only_session()
    session[2]["history"][0] = {"role": "user", "content": "read the config NOW"}
    report = prefix_regression_report(session, TOOLS, ["read_file"])
    assert 2 in report["unstable_turns"]


def test_reordered_tool_list_is_flagged():
    session = _append_only_session()
    session[1]["tools"] = list(reversed(TOOLS))
    report = prefix_regression_report(session, TOOLS, ["read_file"])
    assert 1 in report["unstable_turns"]


def test_unused_tool_defs_reported_as_tax_candidates():
    report = prefix_regression_report(_append_only_session(), TOOLS, ["read_file"])
    assert sorted(report["unused_tool_defs"]) == ["grep", "write_file"]


def test_empty_session_is_neutral():
    report = prefix_regression_report([], TOOLS, [])
    assert report["unstable_turns"] == []
    assert sorted(report["unused_tool_defs"]) == sorted(t["name"] for t in TOOLS)


def test_openai_function_shape_mutation_is_flagged():
    openai_tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "grep",
                "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}}},
            },
        },
    ]
    session = _append_only_session()
    session[0]["tools"] = openai_tools
    session[1]["tools"] = openai_tools
    session[2]["tools"] = [
        openai_tools[0],
        {
            "type": "function",
            "function": {
                "name": "grep",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        },
    ]
    report = prefix_regression_report(session, openai_tools, ["read_file"])
    assert 2 in report["unstable_turns"], report


def test_mcp_input_schema_shape_mutation_is_flagged():
    mcp_tools = [
        {
            "name": "read_file",
            "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
        {
            "name": "grep",
            "inputSchema": {"type": "object", "properties": {"pattern": {"type": "string"}}},
        },
    ]
    session = _append_only_session()
    session[0]["tools"] = mcp_tools
    session[1]["tools"] = mcp_tools
    session[2]["tools"] = [
        mcp_tools[0],
        {
            "name": "grep",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}},
        },
    ]
    report = prefix_regression_report(session, mcp_tools, ["read_file"])
    assert 2 in report["unstable_turns"], report


def test_provider_shapes_stable_session_passes():
    openai_tools = [
        {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}},
    ]
    session = _append_only_session()
    for turn in session:
        turn["tools"] = openai_tools
    report = prefix_regression_report(session, openai_tools, ["read_file"])
    assert report["unstable_turns"] == [], report["unstable_reasons"]


def test_rewritten_tool_call_arguments_flagged():
    # #397: rewriting an earlier assistant tool_call's arguments changes
    # the provider-bound prefix — oracle must flag it.
    session = _append_only_session()
    history = list(session[0]["history"]) + [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "c1",
                    "function": {"name": "read_file", "arguments": '{"path": "/etc/hosts"}'},
                }
            ],
        }
    ]
    turn_a = _turn("sys", history)
    import copy

    rewritten = copy.deepcopy(history)
    rewritten[-1]["tool_calls"][0]["function"]["arguments"] = '{"path": "/etc/shadow"}'
    rewritten.append({"role": "tool", "content": "data"})
    turn_b = _turn("sys", rewritten)
    report = prefix_regression_report([turn_a, turn_b], [], ["read_file"])
    assert report["unstable_turns"] == [1], report
    assert report["masked_ok"] is False


def test_tool_calls_added_to_earlier_assistant_message_flagged():
    # #397: adding tool_calls where none existed must not pass masked_ok.
    history = [{"role": "assistant", "content": "reading"}]
    turn_a = _turn("sys", history)
    import copy

    extended = copy.deepcopy(history)
    extended[0]["tool_calls"] = [{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}]
    extended.append({"role": "tool", "content": "data"})
    turn_b = _turn("sys", extended)
    report = prefix_regression_report([turn_a, turn_b], [], ["read_file"])
    assert report["unstable_turns"] == [1], report


def test_reasoning_content_rewrite_flagged():
    # #397: provider-bound reasoning_content is part of request bytes.
    history = [{"role": "assistant", "content": "a", "reasoning_content": "old reasoning"}]
    turn_a = _turn("sys", history)
    import copy

    edited = copy.deepcopy(history)
    edited[0]["reasoning_content"] = "new reasoning"
    edited.append({"role": "user", "content": "next"})
    turn_b = _turn("sys", edited)
    report = prefix_regression_report([turn_a, turn_b], [], [])
    assert report["unstable_turns"] == [1], report
