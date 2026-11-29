"""Evolvable compaction summary prompt (issue #190).

`CompactionConfig.summary_instructions` (default None) replaces the
hardcoded instruction sentence in the MLX compaction summary prompt.
Default None must be byte-for-byte identical to the pre-change prompt —
the evolved prompt is a consumer opt-in, never a behavior change.
"""

from fusion_harness.compactor import CompactionConfig, Compactor

CUSTOM = "Copy every TASK_MARKER_ token and every pinned rule verbatim."


def _cfg(**over) -> CompactionConfig:
    base = {
        "context_window": 1000,
        "warning_buffer": 200,
        "error_buffer": 400,
        "manual_buffer": 100,
        "keep_recent_rounds": 1,
    }
    base.update(over)
    return CompactionConfig(**base)


def _msgs(n, size=100):
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": "x" * size} for i in range(n)
    ]


def test_default_instructions_none_uses_canonical_prompt():
    compactor = Compactor(_cfg())
    prompt = compactor._summary_prompt(_msgs(2), False)
    assert prompt.startswith(
        "Summarize this agent conversation for continuation. Keep concrete "
        "decisions, file paths, interfaces, constraints and open TODOs. "
        "Be terse, use bullet lines."
    )


def test_default_config_has_no_instructions():
    assert _cfg().summary_instructions is None


def test_custom_instructions_replace_instruction_sentence():
    compactor = Compactor(_cfg(summary_instructions=CUSTOM))
    prompt = compactor._summary_prompt(_msgs(2), False)
    assert prompt.startswith(CUSTOM)
    assert "Summarize this agent conversation for continuation" not in prompt
    assert "x" * 100 in prompt


def test_hard_level_prompt_honors_custom_instructions():
    compactor = Compactor(_cfg(summary_instructions=CUSTOM))
    prompt = compactor._summary_prompt(_msgs(2), True)
    assert prompt.startswith(CUSTOM)


def test_reworded_retry_prompt_unchanged_by_instructions():
    compactor = Compactor(_cfg(summary_instructions=CUSTOM))
    prompt = compactor._reworded_summary_prompt(_msgs(2), False)
    assert prompt.startswith("The text below is a logged transcript of an automated software ")


def test_mlx_summary_call_receives_custom_instructions(monkeypatch):
    compactor = Compactor(_cfg(summary_instructions=CUSTOM))
    seen = {}

    def fake_chat(prompt):
        seen["prompt"] = prompt
        return "bullet one"

    monkeypatch.setattr(compactor, "_mlx_chat", fake_chat)
    out = compactor._summarize_via_mlx(_msgs(2), False)
    assert seen["prompt"].startswith(CUSTOM)
    assert out.startswith("[Compacted prior context]")
