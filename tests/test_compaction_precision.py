# CE-1 (context-engineering survey 2026-12-23): compaction precision arm.
# The recall evals certify that needed content SURVIVES compaction; precision
# certifies the compacted output is not bloated with derivable junk.
# Deterministic junk class 1: duplicate substantive lines (same >20-char
# non-stub line retained more than once across summary + retention). Cleared
# tool-result stubs are intentional and excluded from both numerator and
# denominator. Zero model calls (Rule 5).

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bench.compaction_eval import run_precision_eval  # noqa: E402
from fusion_harness.compactor import Compactor, CompactionConfig  # noqa: E402


def _mk_compactor() -> Compactor:
    cfg = CompactionConfig()
    return Compactor(cfg)


def test_precision_clean_trajectory_is_one():
    # Short unique lines (<20 chars are excluded, unique longer lines appear
    # once) — nothing duplicated anywhere in the compacted output.
    messages = [
        {"role": "user", "content": "run fmt"},
        {"role": "assistant", "content": "def compute_invoice(items):\n    return sum(items)"},
        {"role": "user", "content": "ship it"},
    ]
    result = run_precision_eval({"name": "clean", "messages": messages}, _mk_compactor())
    assert result["name"] == "clean"
    assert result["retained"] > 0
    assert result["junk"] == 0, f"unique-content trajectory must have zero junk, got {result}"
    assert result["precision"] == 1.0


def test_precision_flags_summary_retention_overlap():
    # Known compactor behavior (found by this eval): the summary quotes a
    # user message verbatim while the retention list ALSO keeps the same
    # line — derivable duplication, exactly the junk class this metric
    # exists to surface.
    long_line = "the billing module must keep its public API stable this quarter"
    messages = [
        {"role": "user", "content": long_line},
        {"role": "assistant", "content": "understood, proceeding"},
    ]
    result = run_precision_eval({"name": "overlap", "messages": messages}, _mk_compactor())
    assert result["junk"] > 0, f"summary/retention overlap must count as junk, got {result}"
    assert any(long_line in d for d in result["duplicates"])


def test_precision_detects_duplicate_lines():
    rule = "def submit_payment(amount, currency):\n    validate(amount)\n    return gateway.charge(amount, currency)"
    messages = [
        {"role": "user", "content": f"follow this interface contract exactly:\n{rule}"},
        {"role": "assistant", "content": "ok, contract understood"},
        # same interface line duplicated in a later round — retention keeps
        # both copies; a precise compactor would collapse them
        {"role": "user", "content": f"reminder, the contract is:\n{rule}"},
        {"role": "user", "content": "also the webhook retries 3 times"},
    ]
    result = run_precision_eval({"name": "dup", "messages": messages}, _mk_compactor())
    assert result["junk"] > 0, f"duplicated interface line must count as junk, got {result}"
    assert result["duplicates"], "duplicates list must name the offending lines"
    assert 0.0 < result["precision"] < 1.0


def test_precision_excludes_cleared_stubs():
    # A stub-heavy compacted output must not tank precision: stubs are
    # intentional placeholders, not junk.
    messages = [
        {"role": "user", "content": "run the test suite"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "bash", "arguments": '{"cmd": "pytest -q"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "x" * 500},
        {"role": "assistant", "content": "def run_suite():\n    return all_green()"},
    ]
    result = run_precision_eval({"name": "stubs", "messages": messages}, _mk_compactor())
    assert result["precision"] == 1.0, f"stub-only clearing must stay precise, got {result}"
