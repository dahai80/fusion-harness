"""rsi/redline-manifest: L0 freeze manifest for Bounded-RSI (digest
res_2026-12-14 item 9, placed in fusion-harness — the loops are the
consumers; placement deviation from the digest recorded in the roadmap).
RSI_REDLINE_MANIFEST.toml pins SHA-256 of frozen verification-core
artifacts; verify fails loudly on drift, missing files, or malformed
manifest. Pure stdlib (tomllib + hashlib)."""

import os

import pytest

from fusion_harness.redline_manifest import ManifestError, build_manifest, verify_manifest


def _write(tmp, name, content):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return path


def test_build_and_verify_clean(tmp_path):
    a = _write(str(tmp_path), "holdout.jsonl", '{"name": "f0"}\n')
    b = _write(str(tmp_path), "policy.toml", 'deny = ["rm -rf"]\n')
    manifest = build_manifest(str(tmp_path / "RSI_REDLINE_MANIFEST.toml"), [a, b])
    assert os.path.exists(manifest)
    report = verify_manifest(manifest)
    assert report["ok"] is True
    assert [e["status"] for e in report["entries"]] == ["match", "match"]
    assert all(len(e["expected_sha256"]) == 64 for e in report["entries"])


def test_verify_detects_drift(tmp_path):
    a = _write(str(tmp_path), "holdout.jsonl", "v1\n")
    manifest = build_manifest(str(tmp_path / "m.toml"), [a])
    with open(a, "w", encoding="utf-8") as fh:
        fh.write("v2 tampered\n")
    report = verify_manifest(manifest)
    assert report["ok"] is False
    assert report["entries"][0]["status"] == "drift"


def test_verify_detects_missing(tmp_path):
    a = _write(str(tmp_path), "holdout.jsonl", "v1\n")
    manifest = build_manifest(str(tmp_path / "m.toml"), [a])
    os.remove(a)
    report = verify_manifest(manifest)
    assert report["ok"] is False
    assert report["entries"][0]["status"] == "missing"


def test_build_rejects_duplicate_paths(tmp_path):
    a = _write(str(tmp_path), "a.txt", "x")
    with pytest.raises(ManifestError):
        build_manifest(str(tmp_path / "m.toml"), [a, a])


def test_verify_rejects_malformed_manifest(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("not [ valid toml {{{", encoding="utf-8")
    with pytest.raises(ManifestError):
        verify_manifest(str(bad))


def test_manifest_paths_relative_to_root(tmp_path):
    os.makedirs(tmp_path / "sub" / "dir")
    a = _write(str(tmp_path), "sub/dir/holdout.jsonl", "v1\n")
    manifest = build_manifest(str(tmp_path / "m.toml"), [a])
    with open(manifest, encoding="utf-8") as fh:
        text = fh.read()
    assert "sub/dir/holdout.jsonl" in text
    report = verify_manifest(manifest)
    assert report["ok"] is True
