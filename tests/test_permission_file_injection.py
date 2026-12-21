import json
from pathlib import Path

from fusion_harness import permissions as perms_mod
from fusion_harness.permissions import PermissionEngine, PermissionRule


def _write_rules_file(path: Path, action: str, tool: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "rules": [
            {
                "action": action,
                "tool": tool,
                "layer": "global",
                "description": "injected",
            }
        ]
    }
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_permission_file_none_disables_default_file_load(tmp_path, monkeypatch):
    sentinel = tmp_path / "agent-studio" / "permissions.json"
    _write_rules_file(sentinel, "deny", "bash")
    monkeypatch.setattr(perms_mod, "PERMISSIONS_FILE", sentinel)

    engine = PermissionEngine(mode="bypass", permission_file=None)

    assert engine.rules_snapshot() == [], (
        "permission_file=None must not read the agent-studio default file"
    )


def test_explicit_rules_are_not_augmented_by_default_file(tmp_path, monkeypatch):
    sentinel = tmp_path / "agent-studio" / "permissions.json"
    _write_rules_file(sentinel, "deny", "bash")
    monkeypatch.setattr(perms_mod, "PERMISSIONS_FILE", sentinel)

    explicit = PermissionRule(action="allow", tool="bash")
    engine = PermissionEngine(
        rules=[explicit],
        mode="bypass",
        permission_file=None,
    )

    assert [r.action for r in engine.rules_snapshot()] == ["allow"]


def test_custom_permission_file_path_is_injected(tmp_path, monkeypatch):
    custom = tmp_path / "custom" / "perm.json"
    _write_rules_file(custom, "deny", "bash")
    monkeypatch.setattr(perms_mod, "PERMISSIONS_FILE", tmp_path / "unused.json")

    engine = PermissionEngine(mode="bypass", permission_file=custom)

    assert [(r.action, r.tool) for r in engine.rules_snapshot()] == [("deny", "bash")]


def test_default_constructor_still_loads_legacy_file(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy" / "permissions.json"
    _write_rules_file(legacy, "allow", "web")
    monkeypatch.setattr(perms_mod, "PERMISSIONS_FILE", legacy)

    engine = PermissionEngine(mode="bypass")

    assert [(r.action, r.tool) for r in engine.rules_snapshot()] == [("allow", "web")]


def test_unreadable_permission_file_never_raises(tmp_path, monkeypatch):
    bad = tmp_path / "bad" / "permissions.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(perms_mod, "PERMISSIONS_FILE", bad)

    engine = PermissionEngine(mode="bypass", permission_file=bad)

    assert engine.rules_snapshot() == []
