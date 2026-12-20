"""Genealogy DAG tests (digest res_2026-12-14 item 11)."""

import pytest

from fusion_harness.genealogy import GenealogyDAG, genealogy_node_id


def test_node_id_deterministic():
    a = genealogy_node_id("comp", None, "fp1")
    b = genealogy_node_id("comp", None, "fp1")
    c = genealogy_node_id("comp", "fp0", "fp1")
    assert a == b
    assert a != c
    assert len(a) == 64


def test_add_root_and_child():
    dag = GenealogyDAG()
    root = dag.add("comp", "fp1", None, "anchor_violation")
    child = dag.add("comp", "fp2", "fp1", "cost_violation")
    assert root != child
    assert len(dag.nodes) == 2
    assert dag.children(root)[0]["node_id"] == child
    assert dag.children(child) == []


def test_lineage():
    dag = GenealogyDAG()
    root = dag.add("comp", "fp1", None, "r1")
    mid = dag.add("comp", "fp2", "fp1", "r2")
    leaf = dag.add("comp", "fp3", "fp2", "r3")
    path = dag.lineage(leaf)
    assert [n["node_id"] for n in path] == [root, mid, leaf]
    assert [n["reason"] for n in path] == ["r1", "r2", "r3"]


def test_lineage_unknown_raises():
    dag = GenealogyDAG()
    with pytest.raises(KeyError):
        dag.lineage("nonexistent")


def test_idempotent_add():
    dag = GenealogyDAG()
    a = dag.add("comp", "fp1", None, "r1")
    b = dag.add("comp", "fp1", None, "r1")
    assert a == b
    assert len(dag.nodes) == 1


def test_persistence_roundtrip(tmp_path):
    path = str(tmp_path / "dag.jsonl")
    dag = GenealogyDAG(path)
    root = dag.add("comp", "fp1", None, "r1")
    child = dag.add("comp", "fp2", "fp1", "r2")
    reloaded = GenealogyDAG(path)
    assert len(reloaded.nodes) == 2
    assert reloaded.children(root)[0]["node_id"] == child


class TestLineageIntegrity:
    # Issue #409: silent orphans, ambiguous parent resolution, and
    # corrupt-line load failure all break the lineage contract.

    def test_out_of_order_add_rejected_not_orphaned(self, tmp_path):
        dag = GenealogyDAG(str(tmp_path / "g.jsonl"))
        with pytest.raises(ValueError):
            dag.add("c", "fp_child", "fp_missing_parent", "reason")
        assert dag.nodes == [], "no silent orphan stored"
        parent = dag.add("c", "fp_parent", None, "root falsified")
        child = dag.add("c", "fp_child", "fp_parent", "derived")
        assert dag.children(parent)[0]["node_id"] == child
        assert [n["fingerprint"] for n in dag.lineage(child)] == ["fp_parent", "fp_child"]

    def test_duplicate_fingerprint_parent_resolution_is_rejected(self, tmp_path):
        dag = GenealogyDAG(str(tmp_path / "g.jsonl"))
        dag.add("c", "fp_p1", None, "root A")
        dag.add("c", "fp_p2", None, "root B")
        dag.add("c", "fp_dup", "fp_p1", "mutation of A")
        dag.add("c", "fp_dup", "fp_p2", "mutation of B")
        assert len(dag.nodes) == 4, "two nodes legitimately share the fingerprint"
        # two nodes now share (component, fingerprint) — referencing that
        # fingerprint as a parent is ambiguous and must fail loudly.
        with pytest.raises(ValueError):
            dag.add("c", "fp_grandchild", "fp_dup", "derived from ambiguous parent")

    def test_corrupt_line_does_not_unload_history(self, tmp_path):
        path = tmp_path / "g.jsonl"
        dag = GenealogyDAG(str(path))
        root = dag.add("c", "fp_root", None, "root falsified")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("{not valid json\n")
        loaded = GenealogyDAG(str(path))
        assert len(loaded.nodes) == 1, "valid history still available"
        assert loaded.nodes[0]["node_id"] == root
