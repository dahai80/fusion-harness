"""Cleanup-ownership tests (issue #239, arXiv 2612.04803). Lifetime-class
table + the id-unknown trap: cancel between backend acceptance and ID
delivery must still reclaim."""

import logging

import pytest

from fusion_harness.resource_lifetime import (
    FINITE,
    LIFETIME_CLASSES,
    MANUAL,
    LifetimeError,
    ResourceRegistry,
)

logging.getLogger().setLevel(logging.CRITICAL)


def test_lifetime_class_table_complete():
    assert set(LIFETIME_CLASSES) == {"finite", "manual", "default"}


def test_finite_requires_expiry():
    with pytest.raises(LifetimeError):
        ResourceRegistry().register(FINITE)
    with pytest.raises(LifetimeError):
        ResourceRegistry().register("eternal")


def test_default_cancel_reclaims_now():
    reg = ResourceRegistry()
    rec = reg.register("default", resource_id="tok-1")
    d = reg.cancel("tok-1")
    assert d.owner == "registry"
    assert d.reclaimed_now is True
    assert rec.reclaimed is True


def test_manual_cancel_without_owner_raises():
    reg = ResourceRegistry()
    reg.register(MANUAL, resource_id="db-1")
    with pytest.raises(LifetimeError):
        reg.cancel("db-1")
    d = reg.cancel("db-1", handoff_to="ops-queue")
    assert d.owner == "handoff"
    assert "ops-queue" in d.detail


def test_id_unknown_cancel_still_reclaims():
    """Paper's trap: create accepted, ID not yet delivered, cancel fires.
    Pending-labeled row keeps an owner through every lifetime class."""
    reg = ResourceRegistry()
    reg.register("default", pending_label="create-job-7")
    d = reg.cancel_pending("create-job-7")
    assert d.owner == "registry"
    assert d.reclaimed_now is True

    reg2 = ResourceRegistry()
    reg2.register(FINITE, pending_label="create-job-8", expiry_at=100.0)
    d2 = reg2.cancel_pending("create-job-8")
    assert d2.owner == "expiry"

    reg3 = ResourceRegistry()
    reg3.register(MANUAL, pending_label="create-job-9")
    with pytest.raises(LifetimeError):
        reg3.cancel_pending("create-job-9")
    d3 = reg3.cancel_pending("create-job-9", handoff_to="admin")
    assert d3.owner == "handoff"


def test_pending_id_delivery_binds_record():
    reg = ResourceRegistry()
    rec = reg.register("default", pending_label="job-a")
    delivered = reg.resolve_pending("job-a", "res-42")
    assert delivered is rec
    assert rec.resource_id == "res-42"
    d = reg.cancel("res-42")
    assert d.owner == "registry"
    with pytest.raises(LifetimeError):
        reg.resolve_pending("job-a", "res-43")


def test_expiry_sweep_reclaims_finite():
    clock = {"t": 0.0}
    reg = ResourceRegistry(now_fn=lambda: clock["t"])
    rec = reg.register(FINITE, resource_id="lease-1", expiry_at=10.0)
    assert reg.sweep_expired() == []
    clock["t"] = 11.0
    assert reg.sweep_expired() == ["lease-1"]
    assert rec.reclaimed is True
    with pytest.raises(LifetimeError):
        reg.cancel("lease-1")


def test_duplicate_live_pending_label_rejected():
    # #395: overwriting a live pending row orphans the first create.
    reg = ResourceRegistry()
    first = reg.register("default", pending_label="job-a")
    with pytest.raises(LifetimeError, match="duplicate live pending_label"):
        reg.register("default", pending_label="job-a")
    assert reg._pending["job-a"] is first
    reg.cancel_pending("job-a")
    second = reg.register("default", pending_label="job-a")
    assert second is not first


def test_finite_cancel_before_expiry_is_advisory_not_reclaimed():
    # #395: cancel before expiry must not fabricate a terminal transition.
    clock = {"t": 0.0}
    reg = ResourceRegistry(now_fn=lambda: clock["t"])
    rec = reg.register(FINITE, resource_id="lease-1", expiry_at=10.0)
    d = reg.cancel("lease-1")
    assert d.owner == "expiry"
    assert d.reclaimed_now is False
    assert rec.reclaimed is False
    assert rec.advisory_cancelled is True
    assert reg.sweep_expired() == []
    clock["t"] = 11.0
    assert reg.sweep_expired() == ["lease-1"]
    assert rec.reclaimed is True


def test_finite_cancel_after_expiry_reclaims_now():
    clock = {"t": 20.0}
    reg = ResourceRegistry(now_fn=lambda: clock["t"])
    rec = reg.register(FINITE, resource_id="lease-2", expiry_at=10.0)
    d = reg.cancel("lease-2")
    assert d.reclaimed_now is True
    assert rec.reclaimed is True
    assert reg.sweep_expired() == []


def test_finite_pending_cancel_before_expiry_stays_sweepable():
    clock = {"t": 0.0}
    reg = ResourceRegistry(now_fn=lambda: clock["t"])
    rec = reg.register(FINITE, expiry_at=10.0, pending_label="job-f")
    d = reg.cancel_pending("job-f")
    assert d.reclaimed_now is False
    assert rec.reclaimed is False
    clock["t"] = 11.0
    assert reg.sweep_expired() == [rec.resource_id]
    assert rec.reclaimed is True
