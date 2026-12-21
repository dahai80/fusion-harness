# HARN-003 residual: hook configuration injection. HookEngine must not
# implicitly bind to the agent-studio config path; a caller injects the
# file explicitly, passes None to disable the legacy default entirely, or
# keeps the legacy behavior via the sentinel.

import json
from pathlib import Path

from fusion_harness import hooks as hooks_mod
from fusion_harness.hooks import HookEngine


def _write_hooks_file(path: Path, event: str = "PRE_TOOL_USE") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "hooks": [
            {"event": event, "matcher": "*", "type": "command", "command": "true"}
        ]
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_none_disables_legacy_default_load(tmp_path, monkeypatch):
    config = tmp_path / "hooks.json"
    _write_hooks_file(config)
    monkeypatch.setattr(hooks_mod, "HOOKS_CONFIG_PATH", config)
    engine = HookEngine(hooks_config=None, auto_register_decorators=False)
    engine.load_from_config()
    assert engine.list_hooks() == [], (
        "hooks_config=None must not fall back to the legacy default path"
    )


def test_explicit_config_path_injected(tmp_path):
    config = tmp_path / "cfg" / "hooks.json"
    _write_hooks_file(config, event="SESSION_START")
    engine = HookEngine(hooks_config=config, auto_register_decorators=False)
    engine.load_from_config()
    assert [h["event"] for h in engine.list_hooks()] == ["SESSION_START"]


def test_legacy_default_still_loads(tmp_path, monkeypatch):
    config = tmp_path / "legacy" / "hooks.json"
    _write_hooks_file(config, event="STOP")
    monkeypatch.setattr(hooks_mod, "HOOKS_CONFIG_PATH", config)
    engine = HookEngine(auto_register_decorators=False)
    engine.load_from_config()
    assert [h["event"] for h in engine.list_hooks()] == ["STOP"]


def test_explicit_path_argument_wins_over_injected_default(tmp_path):
    injected = tmp_path / "injected.json"
    explicit = tmp_path / "explicit.json"
    _write_hooks_file(injected, event="PRE_TOOL_USE")
    _write_hooks_file(explicit, event="SESSION_END")
    engine = HookEngine(hooks_config=injected, auto_register_decorators=False)
    engine.load_from_config(explicit)
    assert [h["event"] for h in engine.list_hooks()] == ["SESSION_END"]


def test_broken_injected_file_never_raises(tmp_path):
    config = tmp_path / "broken.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("{not json", encoding="utf-8")
    engine = HookEngine(hooks_config=config, auto_register_decorators=False)
    engine.load_from_config()
    assert engine.list_hooks() == []


def test_missing_injected_file_is_noop(tmp_path):
    engine = HookEngine(
        hooks_config=tmp_path / "absent" / "hooks.json",
        auto_register_decorators=False,
    )
    engine.load_from_config()
    assert engine.list_hooks() == []
