"""Issue #442: Playbook.trace must index adds by global op position (match apply/render)."""

from fusion_harness.playbook import Playbook, PlaybookOp


def test_trace_after_intervening_delete():
    book = Playbook("p")
    book.apply(PlaybookOp(op="add", section="s", content="first", episodes=["ep1"]))
    book.apply(PlaybookOp(op="delete", section="s", content="", episodes=["del"], target_id="p-e1"))
    second = book.apply(PlaybookOp(op="add", section="s", content="second", episodes=["ep3"]))

    assert second.entry_id == "p-e3"
    assert "(p-e3) second" in book.render()
    assert book.trace("p-e3") == ["ep3"]


def test_trace_after_intervending_update():
    book = Playbook("p")
    book.apply(PlaybookOp(op="add", section="s", content="first", episodes=["ep1"]))
    book.apply(
        PlaybookOp(op="update", section="s", content="rev", episodes=["ep2"], target_id="p-e1")
    )
    second = book.apply(PlaybookOp(op="add", section="s", content="second", episodes=["ep3"]))

    assert second.entry_id == "p-e3"
    assert book.trace("p-e3") == ["ep3"]


def test_trace_controls_unchanged():
    book = Playbook("p")
    book.apply(PlaybookOp(op="add", section="s", content="first", episodes=["ep1"]))
    book.apply(PlaybookOp(op="add", section="s", content="second", episodes=["ep2", "ep2b"]))
    book.apply(
        PlaybookOp(op="update", section="s", content="rev", episodes=["ep3"], target_id="p-e1")
    )
    assert book.trace("p-e1") == ["ep1", "ep3"]
    assert book.trace("p-e2") == ["ep2", "ep2b"]
    assert book.trace("p-e9") == []
