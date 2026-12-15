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
