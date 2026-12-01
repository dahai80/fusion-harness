# Source-guard + side-constraint retention tests (arXiv 2610.20927 SJC /
# arXiv 2608.11242 CONPact adoptions).

from fusion_harness.compactor import CompactionConfig, Compactor, RetentionList


def _compactor():
    return Compactor(config=CompactionConfig(summary_source_guard=True))


HISTORY = [
    {
        "role": "user",
        "content": "Fix the login bug in auth/session.py. Never delete the fixture files.",
    },
    {"role": "assistant", "content": "Reading auth/session.py", "tool_calls": []},
    {"role": "tool", "content": "def login(user, password): ...  # 42 lines"},
    {"role": "assistant", "content": "Edited auth/session.py, tests pass"},
]


def test_source_guard_keeps_grounded_summary():
    c = _compactor()
    summary = (
        "User asked: fix the login bug in auth/session.py\n"
        "- edited auth/session.py, tests pass\n"
        "- tool login(user, password) inspected"
    )
    out = c._source_guard(summary, HISTORY)
    assert out == summary
    assert c.failure_stats.get("source_guard_dropped", 0) == 0


def test_source_guard_drops_unsupported_lines():
    c = _compactor()
    summary = (
        "- edited auth/session.py, tests pass\n"
        "- deleted database/prod_users.sql and emailed the board\n"
        "- rewrote quantum_module.py from scratch"
    )
    out = c._source_guard(summary, HISTORY)
    assert "edited auth/session.py" in out
    assert "prod_users.sql" not in out
    assert "quantum_module.py" not in out
    assert c.failure_stats["source_guard_dropped"] == 2


def test_source_guard_off_passthrough():
    c = Compactor(config=CompactionConfig(summary_source_guard=False))
    summary = "- deleted database/prod_users.sql and emailed the board"
    assert c._source_guard(summary, HISTORY) == summary


def test_source_guard_keeps_nonword_lines():
    # Structural lines (no scorable tokens) must survive the guard.
    c = _compactor()
    out = c._source_guard("---\n\n- 1. done", HISTORY)
    assert "---" in out


def test_retention_captures_user_imperatives():
    rl = RetentionList.from_messages(
        HISTORY
        + [
            {"role": "user", "content": "Do not deploy on Friday after 5pm."},
            {"role": "user", "content": "必须保留 backup/ 目录，禁止删除日志。"},
            {"role": "assistant", "content": "Understood."},
        ]
    )
    joined = "; ".join(rl.constraints)
    assert "Do not deploy on Friday" in joined
    assert "backup/" in joined


def test_retention_keyword_still_works():
    rl = RetentionList.from_messages([{"role": "system", "content": "constraint: ascii only"}])
    assert any("ascii only" in c for c in rl.constraints)


def test_retention_assistant_imperatives_not_captured():
    # Only user-issued rules are side constraints; assistant prose mentioning
    # "must" would flood the verbatim bucket.
    rl = RetentionList.from_messages(
        [{"role": "assistant", "content": "The caller must handle timeouts."}]
    )
    assert not any("timeouts" in c for c in rl.constraints)
