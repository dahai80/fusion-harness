"""Quickstart example tests (issue #287): permission-gated tool and route
decision parsing work offline — no gateway, no openai import required."""

import importlib.util
import os

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "examples", "quickstart_agent.py")


def _load():
    spec = importlib.util.spec_from_file_location("quickstart_agent", EXAMPLE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_module_imports_without_openai():
    mod = _load()
    assert mod.BASE_URL.startswith("http://localhost:11432")
    assert mod.GATEWAY_LOG


def test_permission_engine_deny_first(tmp_path):
    mod = _load()
    mod.DEMO_DATA = str(tmp_path)
    mod.PERMISSIONS = mod.make_permission_engine()
    demo = mod.ensure_demo_file()
    allowed = mod.tool_read_file(demo)
    assert "PERMISSION DENIED" not in allowed
    assert "Fusion quickstart demo notes" in allowed
    outside = mod.tool_read_file("/etc/hosts")
    assert outside.startswith("PERMISSION DENIED"), "deny-first: unlisted path refused"


def test_route_decision_from_log_chunk():
    mod = _load()
    assert mod.read_route_decision(-1).startswith("unknown")
    # Header path wins when the gateway sets it.
    assert mod.read_route_decision(-1, header_value="local") == "local"


def test_route_decision_parses_json_slog_line(tmp_path):
    import json as _json

    mod = _load()
    log = tmp_path / "gateway-test.log"
    log.write_text(
        _json.dumps(
            {
                "time": "2026-12-08T16:56:40+08:00",
                "level": "INFO",
                "msg": "route decision",
                "backend": "local",
                "reason": "cloud_models_allowlist_miss",
            }
        )
        + "\n"
    )
    mod.GATEWAY_LOG = str(log)
    assert mod.read_route_decision(0) == "local (cloud_models_allowlist_miss)"


def test_tool_schema_single_tool():
    mod = _load()
    assert len(mod.TOOLS) == 1
    assert mod.TOOLS[0]["function"]["name"] == "read_file"


def test_answer_text_falls_back_to_reasoning_content():
    """Issue #301: Qwen3.x via fusion-mlx can return empty content with the
    answer in reasoning_content — the demo must not print a blank answer."""
    mod = _load()

    class Msg:
        content = None
        reasoning_content = "Local-first AI keeps data on-device."

    class PlainMsg:
        content = "plain answer"
        reasoning_content = "thinking..."

    class EmptyMsg:
        content = ""
        reasoning_content = ""

    assert mod.answer_text(Msg()) == "Local-first AI keeps data on-device."
    assert mod.answer_text(PlainMsg()) == "plain answer", "content wins when present"
    assert mod.answer_text(EmptyMsg()) == ""
