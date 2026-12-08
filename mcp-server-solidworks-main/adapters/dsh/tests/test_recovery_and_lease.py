"""Unit and integration tests for ExecutionLease, feature_equivalence, and repair_policy."""

import copy
import json
import os
import threading
import time

import pytest

import settings
from execution_lease import (
    DEFAULT_LEASE_FILENAME,
    ExecutionLease,
    ExecutionLeaseBusy,
    default_lease_path,
    inspect_lease,
)
from feature_equivalence import (
    apply_tail_patch,
    build_prefix_salvage,
    extract_graph_feature_snapshot,
    reconcile_planned_vs_built,
)
from repair_policy import (
    IdenticalReplayError,
    admit,
    design_contract,
    dimensions_equal,
    graph_fingerprints,
)


# =============================================================================
# 1. ExecutionLease tests
# =============================================================================


class TestExecutionLease:
    def test_acquire_and_release_lifecycle(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        with ExecutionLease(
            lease_path=lease_file,
            job_id="job-alpha",
            owner="worker-1",
            timeout_s=1.0,
            stale_after_s=60.0,
        ) as lease:
            assert lease.acquired is True
            assert lease_file.is_file()
            raw = json.loads(lease_file.read_text(encoding="utf-8"))
            assert set(raw.keys()) == {
                "lease_id",
                "job_id",
                "pid",
                "owner",
                "acquired_at",
                "expires_at",
            }
            assert raw["lease_id"] == lease.lease_id
            assert raw["job_id"] == "job-alpha"
            assert raw["pid"] == os.getpid()
            assert raw["owner"] == "worker-1"

            info = inspect_lease(lease_file)
            assert info is not None
            assert info["is_stale"] is False
            assert info["pid_alive"] is True
            assert info["expired"] is False
            assert info["holder"]["job_id"] == "job-alpha"

        assert lease.acquired is False
        assert not lease_file.exists()
        assert inspect_lease(lease_file) is None

    def test_default_lease_path_uses_state_root(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "STATE_ROOT", tmp_path)
        assert default_lease_path() == tmp_path / DEFAULT_LEASE_FILENAME
        with ExecutionLease(job_id="job-default", timeout_s=0.5) as lease:
            assert lease.lease_path == tmp_path / DEFAULT_LEASE_FILENAME
            assert lease.lease_path.is_file()
        assert not (tmp_path / DEFAULT_LEASE_FILENAME).exists()

    def test_contention_timeout_raises_busy_with_holder_details(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        future = time.time() + 120.0
        holder_payload = {
            "lease_id": "foreign-lease-1",
            "job_id": "job-square-to-round",
            "pid": 424242,
            "owner": "session-A",
            "acquired_at": time.time(),
            "expires_at": future,
        }
        lease_file.write_text(json.dumps(holder_payload), encoding="utf-8")

        contender = ExecutionLease(
            lease_path=lease_file,
            job_id="job-contender",
            owner="session-B",
            timeout_s=0.08,
            poll_interval_s=0.02,
            pid_alive_fn=lambda pid: pid == 424242 or pid == os.getpid(),
        )
        with pytest.raises(ExecutionLeaseBusy) as exc_info:
            contender.acquire()

        err = exc_info.value
        assert err.code == "SOLIDWORKS_BUSY"
        assert str(err).startswith("SOLIDWORKS_BUSY:")
        assert "job-square-to-round" in str(err)
        assert "424242" in str(err)
        assert "retry" in str(err).lower()
        assert err.holder["lease_id"] == "foreign-lease-1"
        # Contender must not have deleted holder's lock file
        assert json.loads(lease_file.read_text(encoding="utf-8"))["lease_id"] == "foreign-lease-1"

    def test_concurrent_thread_serialization(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        active_now = 0
        max_overlap = 0
        completed = []
        errors = []
        guard = threading.Lock()
        barrier = threading.Barrier(4)

        def worker(idx):
            nonlocal active_now, max_overlap
            try:
                barrier.wait(timeout=5.0)
                with ExecutionLease(
                    lease_path=lease_file,
                    job_id="job-t%d" % idx,
                    owner="thread-%d" % idx,
                    timeout_s=5.0,
                    stale_after_s=60.0,
                    poll_interval_s=0.01,
                ):
                    with guard:
                        active_now += 1
                        max_overlap = max(max_overlap, active_now)
                    time.sleep(0.03)
                    with guard:
                        completed.append(idx)
                        active_now -= 1
            except BaseException as exc:  # noqa: BLE001
                with guard:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert not errors, errors
        assert sorted(completed) == [0, 1, 2, 3]
        assert max_overlap == 1
        assert not lease_file.exists()

    def test_stale_dead_pid_lock_is_reclaimed_atomically(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        dead_payload = {
            "lease_id": "dead-holder",
            "job_id": "crashed-job",
            "pid": 99999999,
            "owner": "dead-session",
            "acquired_at": "2026-12-06T12:00:00+00:00",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
        lease_file.write_text(json.dumps(dead_payload), encoding="utf-8")

        with ExecutionLease(
            lease_path=lease_file,
            job_id="fresh-job",
            owner="live-session",
            timeout_s=0.0,
            pid_alive_fn=lambda pid: pid == os.getpid(),
        ) as lease:
            assert lease.acquired is True
            assert lease.reclaimed_stale_count == 1
            assert lease.lease_id != "dead-holder"
            on_disk = json.loads(lease_file.read_text(encoding="utf-8"))
            assert on_disk["job_id"] == "fresh-job"
            assert on_disk["lease_id"] == lease.lease_id

        assert not lease_file.exists()

    def test_expired_lock_from_live_pid_is_reclaimed(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        clock = [1_700_000_500.0]
        expired_payload = {
            "lease_id": "expired-holder",
            "job_id": "hung-job",
            "pid": 55555,
            "owner": "hung-session",
            "acquired_at": "2023-11-14T22:13:20+00:00",
            "expires_at": "2023-11-14T22:18:20+00:00",  # 1_700_000_300 < 1_700_000_500
        }
        lease_file.write_text(json.dumps(expired_payload), encoding="utf-8")

        with ExecutionLease(
            lease_path=lease_file,
            job_id="recovery-job",
            timeout_s=0.0,
            stale_after_s=120.0,
            pid_alive_fn=lambda pid: True,
            now_fn=lambda: clock[0],
        ) as lease:
            assert lease.acquired is True
            assert lease.reclaimed_stale_count == 1
            on_disk = json.loads(lease_file.read_text(encoding="utf-8"))
            assert on_disk["job_id"] == "recovery-job"

        assert not lease_file.exists()

    def test_reentrant_same_job_pid_thread_does_not_deadlock(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        with ExecutionLease(lease_path=lease_file, job_id="job-nested", timeout_s=0.5) as outer:
            assert outer.reentered is False
            with ExecutionLease(lease_path=lease_file, job_id="job-nested", timeout_s=0.0) as inner:
                assert inner.acquired is True
                assert inner.reentered is True
                assert inner.lease_id == outer.lease_id
                assert lease_file.is_file()
            # Inner exit must keep outer lease file alive
            assert lease_file.is_file()
            on_disk = json.loads(lease_file.read_text(encoding="utf-8"))
            assert on_disk["lease_id"] == outer.lease_id
        # Outer exit removes lock file
        assert not lease_file.exists()

    def test_same_instance_reentrant_and_non_reentrant_flag(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        lease = ExecutionLease(lease_path=lease_file, job_id="job-same-obj", timeout_s=0.1)
        with lease:
            with lease:
                assert lease_file.is_file()
                # Explicitly disabling reentrancy must NOT piggyback
                with pytest.raises(ExecutionLeaseBusy):
                    ExecutionLease(
                        lease_path=lease_file,
                        job_id="job-same-obj",
                        timeout_s=0.02,
                        poll_interval_s=0.01,
                        reentrant=False,
                    ).acquire()
            assert lease_file.is_file()
        assert not lease_file.exists()

    def test_same_job_different_thread_does_not_reenter(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        got_busy = []
        with ExecutionLease(lease_path=lease_file, job_id="job-shared-id", timeout_s=0.5):
            def other_thread():
                try:
                    ExecutionLease(
                        lease_path=lease_file,
                        job_id="job-shared-id",
                        timeout_s=0.05,
                        poll_interval_s=0.01,
                        reentrant=True,
                    ).acquire()
                except ExecutionLeaseBusy as exc:
                    got_busy.append(exc)

            t = threading.Thread(target=other_thread)
            t.start()
            t.join(timeout=5.0)

        assert len(got_busy) == 1
        assert got_busy[0].code == "SOLIDWORKS_BUSY"
        assert not lease_file.exists()

    def test_safe_release_never_deletes_foreign_lease(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        lease_a = ExecutionLease(lease_path=lease_file, job_id="job-A", timeout_s=0.5)
        lease_a.acquire()
        assert lease_a.lease_id is not None

        # Simulate lease_a expiring and lease_b replacing the file with its own lease_id
        foreign_payload = {
            "lease_id": "foreign-lease-B",
            "job_id": "job-B",
            "pid": os.getpid(),
            "owner": "session-B",
            "acquired_at": "2026-12-06T12:00:00+00:00",
            "expires_at": "2099-01-01T00:00:00+00:00",
        }
        lease_file.write_text(json.dumps(foreign_payload), encoding="utf-8")

        released = lease_a.release()
        assert released is False
        assert lease_file.is_file()
        remaining = json.loads(lease_file.read_text(encoding="utf-8"))
        assert remaining["lease_id"] == "foreign-lease-B"

    def test_renew_extends_expiry_and_rejects_lost_ownership(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        clock = [1_700_000_000.0]
        with ExecutionLease(
            lease_path=lease_file,
            job_id="job-renew",
            stale_after_s=10.0,
            now_fn=lambda: clock[0],
        ) as lease:
            first_exp = lease.payload["expires_at"]
            clock[0] += 5.0
            updated = lease.renew(extra_seconds=60.0)
            assert updated["expires_at"] != first_exp
            assert json.loads(lease_file.read_text(encoding="utf-8"))["expires_at"] == updated["expires_at"]

            # Externally replace lock -> renew must fail loudly
            lease_file.write_text(json.dumps({"lease_id": "stolen", "pid": os.getpid()}), encoding="utf-8")
            with pytest.raises(RuntimeError, match="ownership lost"):
                lease.renew(extra_seconds=60.0)

    def test_corrupt_stale_lock_reclaimed_and_no_reclaim_guard_left_behind(self, tmp_path):
        lease_file = tmp_path / "sw.lease.json"
        lease_file.write_text("{corrupt-json", encoding="utf-8")
        # Backdate mtime past grace window
        old_ts = time.time() - 10.0
        os.utime(lease_file, (old_ts, old_ts))

        with ExecutionLease(lease_path=lease_file, job_id="job-corrupt", timeout_s=0.0, stale_after_s=60.0) as lease:
            assert lease.acquired is True
            assert lease.reclaimed_stale_count == 1
        assert not lease_file.exists()
        assert not lease_file.with_name(lease_file.name + ".reclaim.lock").exists()


# =============================================================================
# 2. feature_equivalence — Equivalent Feature Accounting tests
# =============================================================================


class TestEquivalentFeatureAccounting:
    def test_box_satisfied_by_boss_extrude(self):
        built_graph = {
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
            ]
        }
        result = reconcile_planned_vs_built(
            {"box": 1},
            {"extrude": 1},
            built_graph=built_graph,
            planned_feature_ids={"box": ["b1"]},
        )
        assert result["missing"] == {}
        assert result["planned_ids"] == {}
        assert len(result["equivalences_used"]) == 1
        assert result["equivalences_used"][0]["planned_type"] == "box"
        assert result["equivalences_used"][0]["built_type"] == "extrude(boss)"
        assert result["equivalences_used"][0]["satisfied"] == 1
        assert result["equivalences_used"][0]["built_node_ids"] == ["e1"]

    def test_box_satisfied_by_extrude_with_default_boss_operation(self):
        built_graph = {
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "depth": 0.02},
            ]
        }
        result = reconcile_planned_vs_built({"box": 1}, {"extrude": 1}, built_graph=built_graph)
        assert result["missing"] == {}

    def test_boss_extrude_satisfied_by_surplus_box(self):
        built_graph = {
            "nodes": [{"id": "b1", "type": "box", "width": 0.04, "depth": 0.03, "height": 0.02}]
        }
        result = reconcile_planned_vs_built({"extrude": 1}, {"box": 1}, built_graph=built_graph)
        assert result["missing"] == {}
        assert result["equivalences_used"][0]["planned_type"] == "extrude"
        assert result["equivalences_used"][0]["built_type"] == "box"

    def test_single_and_multi_circle_cut_extrude_satisfies_holes(self):
        # Single circular-cut extrude with 3 bolt circles + 1 construction PCD circle
        built_graph = {
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.02},
                {
                    "id": "s_holes",
                    "type": "sketch",
                    "profile": [
                        {"kind": "circle", "diameter": 0.06, "construction": True},
                        {"kind": "circle", "cx": 0.03, "cy": 0.0, "diameter": 0.01},
                        {"kind": "circle", "cx": -0.015, "cy": 0.026, "diameter": 0.01},
                        {"kind": "circle", "cx": -0.015, "cy": -0.026, "diameter": 0.01},
                    ],
                },
                {"id": "e_holes", "type": "extrude", "sketch": "s_holes", "operation": "cut", "end": "through_all"},
            ]
        }
        result = reconcile_planned_vs_built(
            {"box": 1, "hole": 3},
            {"box": 1, "extrude": 1},
            built_graph=built_graph,
            planned_feature_ids={"box": ["b1"], "hole": ["h1", "h2", "h3"]},
        )
        assert result["missing"] == {}
        assert result["equivalences_used"][0]["planned_type"] == "hole"
        assert result["equivalences_used"][0]["satisfied"] == 3
        assert result["equivalences_used"][0]["built_node_ids"] == ["e_holes"]

        # If 4 holes were planned but only 3 circles cut -> 1 hole still missing!
        partial = reconcile_planned_vs_built(
            {"box": 1, "hole": 4},
            {"box": 1, "extrude": 1},
            built_graph=built_graph,
            planned_feature_ids={"hole": ["h1", "h2", "h3", "h4"]},
        )
        assert partial["missing"] == {"hole": 1}
        assert partial["planned_ids"] == {"hole": ["h1", "h2", "h3", "h4"]}

    def test_fillet_satisfied_by_rounded_rect(self):
        built_graph = {
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "profile": [{"kind": "rounded_rect", "width": 0.08, "height": 0.06, "radius": 0.005}],
                },
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
            ]
        }
        result = reconcile_planned_vs_built(
            {"box": 1, "fillet": 1},
            {"extrude": 1},
            built_graph=built_graph,
            planned_feature_ids={"box": ["b1"], "fillet": ["f1"]},
        )
        assert result["missing"] == {}
        kinds = {(eq["planned_type"], eq["built_type"]) for eq in result["equivalences_used"]}
        assert kinds == {("box", "extrude(boss)"), ("fillet", "sketch.rounded_rect")}

        # 5 planned fillets cannot all be satisfied by a single 4-corner rounded_rect
        five_fillets = reconcile_planned_vs_built(
            {"box": 1, "fillet": 5},
            {"extrude": 1},
            built_graph=built_graph,
        )
        assert five_fillets["missing"] == {"fillet": 1}

    def test_sketch_fillet_primitives_reconciled_without_double_counting(self):
        sketch_fillet_graph = {
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "profile": [
                        {"kind": "line", "x1": 0, "y1": 0, "x2": 0.04, "y2": 0},
                        {"kind": "fillet", "radius": 0.005},
                        {"kind": "line", "x1": 0.04, "y1": 0, "x2": 0.04, "y2": 0.04},
                        {"kind": "fillet", "radius": 0.005},
                        {"kind": "line", "x1": 0.04, "y1": 0.04, "x2": 0, "y2": 0.04},
                        {"kind": "line", "x1": 0, "y1": 0.04, "x2": 0, "y2": 0},
                    ],
                },
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
            ]
        }
        # When caller did NOT pre-count sketch fillets into built["fillet"]:
        uncounted = reconcile_planned_vs_built(
            {"extrude": 1, "fillet": 2},
            {"extrude": 1},
            built_graph=sketch_fillet_graph,
        )
        assert uncounted["missing"] == {}
        assert uncounted["equivalences_used"][0]["built_type"] == "sketch.fillet"
        assert uncounted["equivalences_used"][0]["satisfied"] == 2

        # When caller ALREADY counted them into built["fillet"]=2, must NOT double-count to satisfy 4!
        already_counted = reconcile_planned_vs_built(
            {"extrude": 1, "fillet": 4},
            {"extrude": 1, "fillet": 2},
            built_graph=sketch_fillet_graph,
        )
        assert already_counted["missing"] == {"fillet": 2}

    def test_negative_genuinely_dropped_features_always_reported(self):
        # 1. box_and_fillet rebuilt as box alone MUST STILL report missing={"fillet": 1}
        box_only = {"nodes": [{"id": "n1", "type": "box", "width": 0.02, "depth": 0.02, "height": 0.02}]}
        res = reconcile_planned_vs_built(
            {"box": 1, "fillet": 1},
            {"box": 1},
            built_graph=box_only,
            planned_feature_ids={"box": ["n1"], "fillet": ["r3"]},
        )
        assert res["missing"] == {"fillet": 1}
        assert res["planned_ids"] == {"fillet": ["r3"]}
        assert res["equivalences_used"] == []

        # 2. Genuinely dropped chamfer, hole, rib all remain missing
        res_multi = reconcile_planned_vs_built(
            {"box": 1, "fillet": 1, "chamfer": 1, "hole": 2, "rib": 1},
            {"box": 1},
            built_graph=box_only,
        )
        assert res_multi["missing"] == {"fillet": 1, "chamfer": 1, "hole": 2, "rib": 1}

        # 3. Rectangular cut extrude MUST NOT satisfy hole
        rect_cut = {
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.02},
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rectangle", "width": 0.01, "height": 0.01}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "cut", "end": "through_all"},
            ]
        }
        assert reconcile_planned_vs_built(
            {"box": 1, "hole": 1}, {"box": 1, "extrude": 1}, built_graph=rect_cut
        )["missing"] == {"hole": 1}

        # 4. Boss circle extrude MUST NOT satisfy hole; cut extrude MUST NOT satisfy box
        boss_circle = {
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.05, "depth": 0.05, "height": 0.02},
                {"id": "s1", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.01}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.01},
            ]
        }
        assert reconcile_planned_vs_built(
            {"box": 1, "hole": 1}, {"box": 1, "extrude": 1}, built_graph=boss_circle
        )["missing"] == {"hole": 1}
        assert reconcile_planned_vs_built(
            {"box": 2}, {"box": 1, "extrude": 1}, built_graph=rect_cut
        )["missing"] == {"box": 1}

        # 5. No surplus extrude -> genuine drop of box from (box + extrude) MUST be caught
        boss_only = {
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
            ]
        }
        assert reconcile_planned_vs_built(
            {"box": 1, "extrude": 1}, {"extrude": 1}, built_graph=boss_only
        )["missing"] == {"box": 1}

        # 6. linear_pattern / circular_pattern / mirror are NEVER auto-waived
        four_holes = {
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.1, "depth": 0.1, "height": 0.02},
                {"id": "h1", "type": "hole", "diameter": 0.01, "depth": "through_all"},
                {"id": "h2", "type": "hole", "diameter": 0.01, "depth": "through_all"},
                {"id": "h3", "type": "hole", "diameter": 0.01, "depth": "through_all"},
                {"id": "h4", "type": "hole", "diameter": 0.01, "depth": "through_all"},
            ]
        }
        assert reconcile_planned_vs_built(
            {"box": 1, "hole": 1, "linear_pattern": 1, "mirror": 1},
            {"box": 1, "hole": 4},
            built_graph=four_holes,
        )["missing"] == {"linear_pattern": 1, "mirror": 1}

    def test_planned_snapshots_handle_cross_attempt_replacement_without_hiding_drops(self):
        # Attempt 1: box + 2 holes + fillet
        attempt_1 = {
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.08, "depth": 0.06, "height": 0.02},
                {"id": "h1", "type": "hole", "diameter": 0.01, "depth": "through_all"},
                {"id": "h2", "type": "hole", "diameter": 0.01, "depth": "through_all"},
                {"id": "f1", "type": "fillet", "radius": 0.005, "edges": [{"near": [0.04, 0.03, 0.01]}]},
            ]
        }
        # Attempt 2: equivalent rounded_rect boss extrude + 2-circle cut extrude
        attempt_2 = {
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rounded_rect", "width": 0.08, "height": 0.06, "radius": 0.005}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
                {
                    "id": "s2",
                    "type": "sketch",
                    "profile": [
                        {"kind": "circle", "cx": -0.02, "cy": 0.0, "diameter": 0.01},
                        {"kind": "circle", "cx": 0.02, "cy": 0.0, "diameter": 0.01},
                    ],
                },
                {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
            ]
        }
        snaps = [extract_graph_feature_snapshot(attempt_1), extract_graph_feature_snapshot(attempt_2)]
        # Even when orchestrator's max-merged planned_feature_types has extrude=2, snapshots reconcile cleanly!
        merged_planned = {"box": 1, "hole": 2, "fillet": 1, "extrude": 2}
        res = reconcile_planned_vs_built(
            merged_planned,
            {"extrude": 2},
            built_graph=attempt_2,
            planned_snapshots=snaps,
        )
        assert res["missing"] == {}
        assert {eq["planned_type"] for eq in res["equivalences_used"]} == {"box", "hole", "fillet"}

        # If Attempt 1 already had a rounded_rect AND a separate fillet node, dropping the fillet is STILL caught!
        attempt_1_with_rr = {
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rounded_rect", "width": 0.08, "height": 0.06, "radius": 0.005}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
                {"id": "f_top", "type": "fillet", "radius": 0.002, "edges": [{"near": [0, 0, 0.02]}]},
            ]
        }
        attempt_2_dropped_fillet = {
            "nodes": copy.deepcopy(attempt_1_with_rr["nodes"][:2]),
        }
        snaps_drop = [
            extract_graph_feature_snapshot(attempt_1_with_rr),
            extract_graph_feature_snapshot(attempt_2_dropped_fillet),
        ]
        res_drop = reconcile_planned_vs_built(
            {"extrude": 1, "fillet": 1},
            {"extrude": 1},
            built_graph=attempt_2_dropped_fillet,
            planned_snapshots=snaps_drop,
        )
        assert res_drop["missing"] == {"fillet": 1}


# =============================================================================
# 3. feature_equivalence — Prefix-Replay Partial Salvage & Tail Patch tests
# =============================================================================


class TestPrefixSalvageAndTailPatch:
    @staticmethod
    def _six_node_graph():
        return {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "expect": {"bbox_mm": [80, 60, 20]},
            "material": {"name": "AISI 1020"},
            "nodes": [
                {"id": "n1", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "rectangle", "width": 0.08, "height": 0.06}]},
                {"id": "n2", "type": "extrude", "sketch": "n1", "operation": "boss", "depth": 0.02},
                {"id": "n3", "type": "sketch", "ref": {"datum": "top", "offset": 0.02}, "profile": [{"kind": "circle", "diameter": 0.01}]},
                {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "through_all"},
                {"id": "n5", "type": "fillet", "radius": 0.003, "edges": [{"near": [0.04, 0.03, 0.01]}]},
                {"id": "n6", "type": "chamfer", "distance": 0.001, "edges": [{"near": [0, 0, 0.02]}]},
            ],
        }

    def test_partial_failure_on_node_4_of_6_produces_exact_salvage(self):
        graph = self._six_node_graph()
        compiler_result = {
            "status": "FAILED",
            "nodes_total": 6,
            "nodes_completed": 3,
            "error": {"code": "EXTRUSION_FAILED", "message": "cut missed body", "node_id": "n4", "node_type": "extrude"},
            "node_log": [
                {"id": "n1", "type": "sketch", "status": "COMPLETED"},
                {"id": "n2", "type": "extrude", "status": "COMPLETED"},
                {"id": "n3", "type": "sketch", "status": "COMPLETED"},
                {"id": "n4", "type": "extrude", "status": "FAILED"},
            ],
        }
        salvage = build_prefix_salvage(graph, compiler_result, live_analysis={"bodies": 1})
        assert salvage is not None
        assert salvage["completed_prefix_ids"] == ["n1", "n2", "n3"]
        assert salvage["failed_node_id"] == "n4"
        assert salvage["failed_node_type"] == "extrude"
        assert salvage["remaining_node_ids"] == ["n5", "n6"]
        assert salvage["nodes_completed"] == 3
        assert salvage["nodes_total"] == 6
        assert salvage["preserved_prefix_ratio"] == 0.5
        assert salvage["failed_node_dependencies"] == ["n3"]
        assert salvage["live_analysis"] == {"bodies": 1}
        assert "前 3 个节点" in salvage["repair_guidance"]
        assert "n1..n3" in salvage["repair_guidance"]
        assert "n4" in salvage["repair_guidance"]
        assert "原样保留这 3 个已验证前置节点" in salvage["repair_guidance"]

    def test_prefix_salvage_returns_none_when_completed_or_zero_nodes(self):
        graph = self._six_node_graph()
        assert build_prefix_salvage(graph, {"status": "COMPLETED", "nodes_completed": 6}) is None
        assert build_prefix_salvage(graph, {"status": "FAILED", "nodes_completed": 0, "node_log": []}) is None
        assert build_prefix_salvage(graph, {"status": "FAILED", "node_log": [{"id": "n1", "status": "FAILED"}]}) is None

    def test_apply_tail_patch_merges_prefix_and_tail_deterministically(self):
        graph = self._six_node_graph()
        original_copy = copy.deepcopy(graph)
        patch = [
            {"id": "n4", "type": "extrude", "sketch": "n3", "operation": "cut", "end": "through_all", "reversed": True},
            {"id": "n5", "type": "fillet", "radius": 0.003, "edges": [{"near": [0.04, 0.03, 0.01]}]},
            {"id": "n6", "type": "chamfer", "distance": 0.001, "edges": [{"near": [0, 0, 0.02]}]},
        ]
        merged = apply_tail_patch(graph, patch, "n4")
        # Inputs are never mutated
        assert graph == original_copy
        assert [n["id"] for n in merged["nodes"]] == ["n1", "n2", "n3", "n4", "n5", "n6"]
        assert merged["nodes"][:3] == graph["nodes"][:3]
        assert merged["nodes"][3]["reversed"] is True
        assert merged["expect"] == graph["expect"]
        assert merged["material"] == graph["material"]

        # Error cases
        with pytest.raises(ValueError, match="not found"):
            apply_tail_patch(graph, patch, "nonexistent")
        with pytest.raises(ValueError, match="duplicates"):
            apply_tail_patch(graph, [{"id": "n1", "type": "box"}], "n4")
        with pytest.raises(ValueError, match="duplicates"):
            apply_tail_patch(graph, [{"id": "n4", "type": "box"}, {"id": "n4", "type": "box"}], "n4")


# =============================================================================
# 4. repair_policy — Equivalent Canonicalization & Admission tests
# =============================================================================


def _discarded_chain_for(graph, error_code="EXTRUSION_FAILED"):
    design, representation = graph_fingerprints(graph)
    return {
        "chain_id": "chain-1",
        "design": design,
        "design_contract": design_contract(graph),
        "attempts": [
            {
                "attempt_id": "a1",
                "representation": representation,
                "error_code": error_code,
                "recovery_status": "discarded",
                "evidence_hash": "prior-ev",
            }
        ],
    }


def _repair_ev(error_code="EXTRUSION_FAILED"):
    return {
        "error_code": error_code,
        "cause": "box/hole convenience node failed on face resolution",
        "readback": "node_log showed failure at convenience feature",
        "change": "expand convenience node into explicit sketch+extrude with identical dimensions",
    }


class TestRepairPolicyEquivalence:
    def test_box_and_rect_extrude_same_design_different_representation(self):
        box_graph = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.04, "depth": 0.03, "height": 0.02},
            ],
        }
        extrude_graph = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {
                    "id": "s1",
                    "type": "sketch",
                    "ref": {"datum": "top"},
                    "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}],
                },
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
            ],
        }
        d1, r1 = graph_fingerprints(box_graph)
        d2, r2 = graph_fingerprints(extrude_graph)
        assert d1 == d2
        assert r1 != r2
        assert dimensions_equal(design_contract(box_graph), design_contract(extrude_graph))

        # Swapped width/height (90 deg rotation) + translated center is still the same rigid design
        rotated_graph = copy.deepcopy(extrude_graph)
        rotated_graph["nodes"][0]["profile"][0] = {
            "kind": "rectangle",
            "width": 0.03,
            "height": 0.04,
            "cx": 0.05,
            "cy": -0.02,
        }
        assert dimensions_equal(design_contract(box_graph), design_contract(rotated_graph))

        chain = _discarded_chain_for(box_graph)
        admitted_design, admitted_repr = admit(chain, extrude_graph, _repair_ev())
        assert admitted_design == d1
        assert admitted_repr == r2

        # Identical replay of box_graph itself is STILL rejected
        with pytest.raises(IdenticalReplayError):
            admit(chain, box_graph, _repair_ev())

    def test_hole_and_circle_cut_extrude_admitted_for_through_and_blind(self):
        for hole_depth, extrude_kwargs in (
            ("through_all", {"end": "through_all"}),
            (0.015, {"end": "blind", "depth": 0.015}),
        ):
            hole_graph = {
                "schema_version": "0.8.0-draft",
                "units": "meters",
                "nodes": [
                    {"id": "b1", "type": "box", "width": 0.06, "depth": 0.06, "height": 0.02},
                    {
                        "id": "h1",
                        "type": "hole",
                        "ref": {"node_face": {"node": "b1", "selector": "top"}, "position": "center"},
                        "diameter": 0.01,
                        "depth": hole_depth,
                    },
                    {
                        "id": "p1",
                        "type": "circular_pattern",
                        "feature": "h1",
                        "axis": {"datums": ["front", "right"]},
                        "count": 4,
                        "angle_deg": 360,
                    },
                ],
            }
            cut_graph = {
                "schema_version": "0.8.0-draft",
                "units": "meters",
                "nodes": [
                    {"id": "s1", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "rectangle", "width": 0.06, "height": 0.06}]},
                    {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
                    {"id": "s2", "type": "sketch", "ref": {"datum": "top", "offset": 0.02}, "profile": [{"kind": "circle", "diameter": 0.01, "cx": 0.01, "cy": 0.0}]},
                    {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", **extrude_kwargs},
                    {
                        "id": "p1",
                        "type": "circular_pattern",
                        "feature": "e2",
                        "axis": {"datums": ["front", "right"]},
                        "count": 4,
                        "angle_deg": 360,
                    },
                ],
            }
            chain = _discarded_chain_for(hole_graph)
            _, rep = admit(chain, cut_graph, _repair_ev())
            assert rep != chain["attempts"][0]["representation"]

    def test_dimension_changes_or_dropped_fillet_still_fail_admit(self):
        base = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.04, "depth": 0.03, "height": 0.02},
                {"id": "h1", "type": "hole", "ref": {"node_face": {"node": "b1", "selector": "top"}, "position": "center"}, "diameter": 0.01, "depth": "through_all"},
                {"id": "f1", "type": "fillet", "radius": 0.002, "edges": [{"near": [0.02, 0.015, 0.01]}]},
            ],
        }
        chain = _discarded_chain_for(base)

        # 1. Width changed from 0.04 to 0.05 in equivalent extrude
        wider = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rectangle", "width": 0.05, "height": 0.03}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
                {"id": "s2", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.01}]},
                {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
                {"id": "f1", "type": "fillet", "radius": 0.002, "edges": [{"near": [0.025, 0.015, 0.01]}]},
            ],
        }
        with pytest.raises(RuntimeError, match="REPAIR_DESIGN_CHANGED"):
            admit(chain, wider, _repair_ev())

        # 2. Hole diameter changed from 0.01 to 0.012
        bigger_hole = copy.deepcopy(wider)
        bigger_hole["nodes"][0]["profile"][0]["width"] = 0.04
        bigger_hole["nodes"][2]["profile"][0]["diameter"] = 0.012
        with pytest.raises(RuntimeError, match="REPAIR_DESIGN_CHANGED"):
            admit(chain, bigger_hole, _repair_ev())

        # 3. Hole converted to boss instead of cut
        wrong_op = copy.deepcopy(wider)
        wrong_op["nodes"][0]["profile"][0]["width"] = 0.04
        wrong_op["nodes"][3]["operation"] = "boss"
        with pytest.raises(RuntimeError, match="REPAIR_DESIGN_CHANGED"):
            admit(chain, wrong_op, _repair_ev())

        # 4. Fillet dropped during equivalent conversion
        dropped_fillet = copy.deepcopy(wider)
        dropped_fillet["nodes"][0]["profile"][0]["width"] = 0.04
        dropped_fillet["nodes"].pop()
        with pytest.raises(RuntimeError, match="REPAIR_DESIGN_CHANGED"):
            admit(chain, dropped_fillet, _repair_ev())

        # 5. Counterbored hole must NOT be silently stripped into a plain circular cut
        cb_graph = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "width": 0.04, "depth": 0.03, "height": 0.02},
                {
                    "id": "h1",
                    "type": "hole",
                    "ref": {"node_face": {"node": "b1", "selector": "top"}, "position": "center"},
                    "diameter": 0.006,
                    "depth": "through_all",
                    "counterbore": {"diameter": 0.011, "depth": 0.006},
                },
            ],
        }
        plain_cut = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "s1", "type": "sketch", "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
                {"id": "s2", "type": "sketch", "profile": [{"kind": "circle", "diameter": 0.006}]},
                {"id": "e2", "type": "extrude", "sketch": "s2", "operation": "cut", "end": "through_all"},
            ],
        }
        with pytest.raises(RuntimeError, match="REPAIR_DESIGN_CHANGED"):
            admit(_discarded_chain_for(cb_graph), plain_cut, _repair_ev())

    def test_orchestrator_auto_admits_box_to_rect_extrude_repair(self, cad_env):
        box_graph = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "b1", "type": "box", "ref": {"datum": "top"}, "width": 0.04, "depth": 0.03, "height": 0.02},
            ],
        }
        extrude_graph = {
            "schema_version": "0.8.0-draft",
            "units": "meters",
            "nodes": [
                {"id": "s1", "type": "sketch", "ref": {"datum": "top"}, "profile": [{"kind": "rectangle", "width": 0.04, "height": 0.03}]},
                {"id": "e1", "type": "extrude", "sketch": "s1", "operation": "boss", "depth": 0.02},
            ],
        }
        cad_env.backend.feature_graph_handler = lambda *_: {
            "status": "FAILED",
            "error": {"code": "EXTRUSION_FAILED", "message": "box probe"},
            "compiler": {"node_log": []},
        }
        first = cad_env.orchestrator.feature_graph("job-1", cad_env.token, json.dumps(box_graph), True)
        assert first["recovery_status"] == "discarded"

        cad_env.backend.feature_graph_handler = None
        repaired = cad_env.orchestrator.feature_graph(
            "job-1",
            cad_env.token,
            json.dumps(extrude_graph),
            True,
            json.dumps(_repair_ev()),
        )
        assert repaired["status"] == "completed", repaired
        assert repaired["repair_attempts_used"] == 1
