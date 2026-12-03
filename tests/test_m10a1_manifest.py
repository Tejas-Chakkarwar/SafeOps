"""Milestone 10A-1: the external pilot manifest (decision 0031 §5-§12, both 2026-12-01
amendments). Temporary directories and fabricated container IDs only: no cluster, no Docker,
no cluster-down or cluster-up."""

from __future__ import annotations

import json
import os
import uuid

import pytest

from safeops import bootstrap
from safeops.analysis import manifest as mf
from safeops.analysis.manifest import ManifestError, PilotManifest
from safeops.kind_identity import OwnershipError, identity_path
from tests.m10a1_fakes import (
    edit,
    injection_failed,
    pre_run_dirty,
    provider_failure,
    reset_failed,
    unit_of,
    valid_action,
    validated,
)

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

A, B, C = "a" * 64, "b" * 64, "c" * 64


@pytest.fixture(scope="module")
def bases(tmp_path_factory) -> dict:
    t = tmp_path_factory.mktemp
    return {
        "valid": valid_action(t("v")),
        "reset_failed": reset_failed(t("r")),
        "provider_failure": provider_failure(t("p")),
        "provider_failure_dirty": provider_failure(t("pd"), reset_dirty=True),
        "pre_run_dirty": pre_run_dirty(t("d")),
        "injection_failed": injection_failed(t("i")),
    }


class Pilot:
    """A manifest in a temporary directory, driven like the operator would."""

    def __init__(self, path, bases) -> None:
        self.m = PilotManifest.create(path)
        self.bases = bases

    def record(self, kind: str, label: int, **edits):
        d = edit(unit_of(self.bases[kind], label), ("run_id",), str(uuid.uuid4()))
        for path, value in edits.items():
            d = edit(d, tuple(path.split(".")), value)
        return validated(d)

    def unit(self, role: str, kind: str | None, observed=A, *, post=A, no_record=None, **edits):
        label = self.m.reserve(role, observed)
        rec = None if kind is None else self.record(kind, label, **edits)
        self.m.record_result(
            label, record=rec, no_record_reason=no_record, control_plane_container_id=post
        )
        return label

    def qualify(self, observed=A) -> None:
        self.unit("qualification", "valid", observed, post=observed)

    def batch(self, observed=A, completed: int = 0) -> int:
        number = self.m.start_batch()
        for _ in range(completed):
            self.unit("measurement", "valid", observed, post=observed)
        return number


@pytest.fixture
def pilot(tmp_path, bases) -> Pilot:
    p = Pilot(tmp_path / ".safeops" / mf.PILOT_MANIFEST_FILE, bases)
    p.m.observe_identity(A)  # the first baseline
    return p


def _units(p: Pilot) -> list[dict]:
    return p.m.summary()["units"]


def _check_identity_rule(p: Pilot) -> None:
    """rebuilt is true exactly when the unit's identity changed, and never while unresolved."""
    for u in _units(p):
        if u["cluster_rebuilt"]:
            assert u["control_plane_container_id"] != u["previous_control_plane_container_id"]
        if u["identity_observation"] == "unresolved":
            assert u["cluster_rebuilt"] is None


# --- the nominal path --------------------------------------------------------------------------


def test_nominal_qualification_then_five_and_selection(pilot) -> None:
    pilot.qualify()
    assert pilot.batch(completed=5) == 1
    five = pilot.m.select_final_five()
    s = pilot.m.summary()
    assert [u["trial_index"] for u in s["units"]] == [0, 1, 2, 3, 4, 5]
    assert s["selected_run_ids"] == five and len(five) == 5
    qualification = s["units"][0]["run_id"]
    assert qualification not in five and s["qualified_by_run_id"] == qualification
    assert all(u["cluster_rebuilt"] is False for u in s["units"])
    with pytest.raises(ManifestError, match="selected"):
        pilot.m.reserve("measurement", A)


def test_the_manifest_round_trips_through_its_file(pilot) -> None:
    pilot.qualify()
    pilot.batch(completed=2)
    again = PilotManifest.load(pilot.m.path)
    assert again.summary() == pilot.m.summary()


def test_create_never_overwrites(pilot) -> None:
    with pytest.raises(ManifestError, match="already exists"):
        PilotManifest.create(pilot.m.path)


def test_the_pilot_condition_is_fixed(pilot) -> None:
    events = [{**pilot.m.events[0], "fault_seed": 7}]
    with pytest.raises(ManifestError, match="fixed"):
        mf.replay(events)


# --- write-forward, labels, one unit at a time ---------------------------------------------------


def test_a_reservation_is_durable_before_the_unit_launches(pilot) -> None:
    seen = {}

    def start(label):
        seen["on_disk"] = PilotManifest.load(pilot.m.path).summary()["active_trial_index"]
        return "launched"

    label, result = pilot.m.launch("qualification", A, start)
    assert result == "launched" and seen["on_disk"] == label == 0


def test_labels_are_monotonic_and_burned_whatever_happened(pilot) -> None:
    pilot.unit("qualification", None, no_record="r1_no_record")  # 0: no record
    pilot.unit("qualification", "injection_failed")  # 1: discarded
    pilot.qualify()  # 2
    assert [u["trial_index"] for u in _units(pilot)] == [0, 1, 2]
    events = [*pilot.m.events, {"type": "reserve", "trial_index": 1, "role": "qualification"}]
    with pytest.raises(ManifestError, match="next unused label"):
        mf.replay(events)


def test_one_active_attempt_at_a_time(pilot) -> None:
    pilot.m.reserve("qualification", A)
    with pytest.raises(ManifestError, match="still active"):
        pilot.m.reserve("qualification", A)
    with pytest.raises(ManifestError, match="not the active attempt"):
        pilot.m.record_result(5, no_record_reason="r1_no_record", control_plane_container_id=A)


def test_a_record_must_be_the_pilot_unit_it_claims(pilot) -> None:
    label = pilot.m.reserve("qualification", A)
    wrong_label = pilot.record("valid", label + 1)
    wrong_seed = validated(edit(unit_of(pilot.bases["valid"], label), ("unit", "fault_seed"), 0))
    for rec in (wrong_label, wrong_seed):
        with pytest.raises(ManifestError, match="the pilot expects"):
            pilot.m.record_result(label, record=rec, control_plane_container_id=A)


def test_a_qualification_never_runs_inside_a_batch(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    with pytest.raises(ManifestError, match="qualification precedes"):
        pilot.m.reserve("qualification", A)


def test_a_pre_replace_write_failure_leaves_the_previous_manifest(pilot, monkeypatch) -> None:
    """Phase one fails (os.replace never happened): disk and memory keep the previous log."""
    before = pilot.m.path.read_text()

    def broken(*a, **k):
        raise OSError("disk full")

    with monkeypatch.context() as mp:  # only this patch; the offline guards stay in place
        mp.setattr(os, "replace", broken)
        with pytest.raises(OSError):
            pilot.m.reserve("qualification", A)
    assert pilot.m.path.read_text() == before
    assert PilotManifest.load(pilot.m.path).summary()["next_trial_index"] == 0
    assert pilot.m.summary()["next_trial_index"] == 0  # memory not advanced either
    assert pilot.m.durability_uncertain is None  # nothing was published: no uncertainty
    assert not list(pilot.m.path.parent.glob(".*.tmp"))
    assert pilot.m.reserve("qualification", A) == 0  # the append simply didn't happen


def _fail_directory_fsync_after_replace(mp) -> list:
    """os.replace really happens; the first fsync after it (the directory's) raises."""
    replaced: list = []
    real_replace, real_fsync = os.replace, os.fsync

    def replace(src, dst):
        real_replace(src, dst)
        replaced.append(dst)

    def fsync(fd):
        if replaced:
            raise OSError("EIO: directory fsync failed")
        return real_fsync(fd)

    mp.setattr(os, "replace", replace)
    mp.setattr(os, "fsync", fsync)
    return replaced


def test_a_post_replace_durability_failure_fails_stop(pilot, monkeypatch) -> None:
    """Phase two fails after the new log is visible: never rolled back, never reusable."""
    with monkeypatch.context() as mp:
        replaced = _fail_directory_fsync_after_replace(mp)
        with pytest.raises(mf.ManifestDurabilityUncertain, match="Reload and reconcile"):
            pilot.m.reserve("qualification", A)
    assert replaced == [pilot.m.path]  # the replacement phase did happen
    on_disk = PilotManifest.load(pilot.m.path).summary()  # still parseable: the new log
    assert on_disk["active_trial_index"] == 0
    s = pilot.m.summary()  # memory follows what was published, not the old log
    assert s["active_trial_index"] == 0 and s["next_trial_index"] == 1
    assert pilot.m.durability_uncertain is not None


def test_an_uncertain_manifest_refuses_every_further_append(pilot, monkeypatch) -> None:
    with monkeypatch.context() as mp:
        _fail_directory_fsync_after_replace(mp)
        with pytest.raises(mf.ManifestDurabilityUncertain):
            pilot.m.reserve("qualification", A)
    events = len(pilot.m.events)
    for operation in (
        lambda: pilot.m.reserve("qualification", A),
        lambda: pilot.m.launch("qualification", A, lambda label: label),
        lambda: pilot.m.observe_identity(A),
        lambda: pilot.m.record_result(
            0, no_record_reason="r1_no_record", control_plane_container_id=A
        ),
        lambda: pilot.m.start_batch(),
        lambda: pilot.m.select_final_five(),
        lambda: pilot.m.stop("x"),
    ):
        with pytest.raises(mf.ManifestDurabilityUncertain, match="Reload and reconcile"):
            operation()
    assert len(pilot.m.events) == events  # nothing more, and no duplicate label
    reloaded = PilotManifest.load(pilot.m.path)  # reconciliation starts from the disk
    assert reloaded.durability_uncertain is None
    assert reloaded.summary()["active_trial_index"] == 0  # label 0 stays burned


# --- identity: baseline, missing, changes ------------------------------------------------------


def test_no_baseline_means_no_launch(tmp_path, bases) -> None:
    m = PilotManifest.create(tmp_path / mf.PILOT_MANIFEST_FILE)
    with pytest.raises(ManifestError, match="missing or changed"):
        m.observe_then_reserve("qualification", None)
    assert m.state.unresolved and m.state.last_known_id is None
    with pytest.raises(ManifestError, match="no cluster identity baseline"):
        m.reserve("qualification", None)
    assert m.observe_then_reserve("qualification", A) == 0  # the first valid ID: the baseline


def test_stable_identity_is_no_rebuild(pilot) -> None:
    pilot.qualify()
    (u,) = _units(pilot)
    assert u["identity_observation"] == "observed" and u["cluster_rebuilt"] is False
    assert u["previous_control_plane_container_id"] == u["control_plane_container_id"] == A


def test_missing_after_a_known_id_is_unresolved_and_blocks_launch(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "valid", post=None)
    u = _units(pilot)[-1]
    assert u["identity_observation"] == "unresolved" and u["cluster_rebuilt"] is None
    assert pilot.m.summary()["continuity_unresolved"]
    for observed in (A, None):
        with pytest.raises(ManifestError, match="unresolved"):
            pilot.m.reserve("measurement", observed)
    assert pilot.m.summary()["strikes"] == {}  # missing alone is no rebuild strike
    _check_identity_rule(pilot)


def test_a_changed_id_after_a_gap_is_a_rebuild_of_that_unit(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "reset_failed", post=None)
    pilot.m.observe_identity(B)
    u = _units(pilot)[-1]
    assert u["identity_observation"] == "resolved_after_gap"
    assert (u["cluster_rebuilt"], u["rebuild_trigger"]) == (True, "post_run_reset_failed")
    assert u["control_plane_container_id"] == B and u["previous_control_plane_container_id"] == A
    batch = pilot.m.summary()["batches"][0]
    assert batch["status"] == "invalidated" and "cluster_rebuild" in batch["invalidation_families"]
    _check_identity_rule(pilot)


def test_the_defensive_same_id_after_a_gap_is_no_rebuild(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "valid", post=None)
    pilot.m.observe_identity(None)  # still unavailable: still unresolved
    pilot.m.observe_identity(A)
    u = _units(pilot)[-1]
    assert u["identity_observation"] == "resolved_after_gap" and u["cluster_rebuilt"] is False
    assert pilot.m.summary()["batches"][0]["status"] == "open"
    pilot.unit("measurement", "valid")  # launches resume


def test_a_known_lifecycle_rebuild(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "reset_failed", post=B)
    u = _units(pilot)[-1]
    assert (u["cluster_rebuilt"], u["rebuild_trigger"]) == (True, "post_run_reset_failed")
    assert pilot.m.summary()["batches"][0]["invalidation_reasons"] == ["reset_verified_false"]


def test_reset_verified_false_without_an_id_change_is_no_rebuild(pilot) -> None:
    """The second-Ctrl-C case: recovery skipped, the same instance next time."""
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "reset_failed", post=A)
    u = _units(pilot)[-1]
    assert u["reset_verified"] is False and u["cluster_rebuilt"] is False
    batch = pilot.m.summary()["batches"][0]
    assert batch["invalidation_reasons"] == ["reset_verified_false"]
    assert batch["invalidation_families"] == []


def test_an_id_change_with_no_lifecycle_rebuild_is_out_of_band(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "valid", post=B)  # a clean completed run, yet a new instance
    u = _units(pilot)[-1]
    assert (u["cluster_rebuilt"], u["rebuild_trigger"]) == (True, "out_of_band")
    batch = pilot.m.summary()["batches"][0]
    assert batch["invalidation_reasons"] == [mf.OUT_OF_BAND_REASON]
    assert batch["completed_run_ids"] == [u["run_id"]] and batch["status"] == "invalidated"


def test_an_id_change_between_units_is_out_of_band(pilot) -> None:
    pilot.qualify()
    pilot.batch(completed=2)
    with pytest.raises(ManifestError, match="missing or changed"):
        pilot.m.observe_then_reserve("measurement", B)
    s = pilot.m.summary()
    assert s["out_of_band_changes_between_units"] == 1 and s["qualified_by_run_id"] is None
    assert s["batches"][0]["invalidation_reasons"] == [mf.OUT_OF_BAND_REASON]
    with pytest.raises(ManifestError, match="needs a successful qualification"):
        pilot.m.start_batch()


def test_provider_failure_with_a_clean_cleanup_is_no_rebuild(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "provider_failure")
    u = _units(pilot)[-1]
    assert u["cluster_rebuilt"] is False
    batch = pilot.m.summary()["batches"][0]
    assert batch["invalidation_reasons"] == ["post_agent:provider_failure"]
    assert batch["invalidation_families"] == []


def test_provider_failure_with_a_dirty_cleanup_that_rebuilt(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "provider_failure_dirty", post=B)
    u = _units(pilot)[-1]
    assert (u["cluster_rebuilt"], u["rebuild_trigger"]) == (True, "post_agent_cleanup_dirty")
    batch = pilot.m.summary()["batches"][0]
    assert batch["invalidation_reasons"] == ["post_agent:provider_failure", "reset_verified_false"]
    assert batch["invalidation_families"] == ["cluster_rebuild"]


def test_the_trigger_comes_from_the_record_never_the_reverse() -> None:
    assert mf.rebuild_trigger_for(None) == mf.OUT_OF_BAND


# --- discards, replacement, invalidation, stopping ----------------------------------------------


def test_a_pre_agent_discard_is_replaced_and_the_batch_continues(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "injection_failed")
    for _ in range(5):
        pilot.unit("measurement", "valid")
    batch = pilot.m.summary()["batches"][0]
    assert batch["status"] == "complete" and batch["labels"] == [1, 2, 3, 4, 5, 6]
    assert len(pilot.m.select_final_five()) == 5


@pytest.mark.parametrize("kind", ["injection_failed", None], ids=["discard", "r1"])
def test_the_same_replaceable_event_three_times_stops(pilot, kind) -> None:
    pilot.qualify()
    pilot.batch(completed=1)
    for _ in range(3):
        pilot.unit("measurement", kind, no_record=None if kind else "r1_no_record")
    key = kind or "r1_no_record"
    assert pilot.m.summary()["stopped"] == f"repeated_replaceable:{key}"
    with pytest.raises(ManifestError, match="stopped"):
        pilot.m.reserve("measurement", A)


def test_an_operator_abort_without_a_record_invalidates(pilot) -> None:
    pilot.qualify()
    pilot.batch(completed=1)
    pilot.unit("measurement", None, no_record="operator_abort:no_record")
    batch = pilot.m.summary()["batches"][0]
    assert batch["invalidation_reasons"] == ["operator_abort:no_record"]


def test_a_post_agent_invalidation_needs_no_requalification(pilot) -> None:
    pilot.qualify()
    pilot.batch(completed=2)
    pilot.unit("measurement", "provider_failure")
    assert pilot.batch(completed=5) == 2  # fresh batch, next unused labels
    s = pilot.m.summary()
    assert s["batches"][1]["labels"] == [4, 5, 6, 7, 8]


def test_the_same_reason_twice_stops(pilot) -> None:
    pilot.qualify()
    for _ in range(2):
        pilot.batch()
        pilot.unit("measurement", "provider_failure")
    s = pilot.m.summary()
    assert s["stopped"] == "repeated_invalidation:post_agent:provider_failure"
    with pytest.raises(ManifestError, match="stopped"):
        pilot.m.start_batch()


def test_case_1_two_rebuild_causes_stop_through_the_family(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "pre_run_dirty", post=B)  # pre-agent, but rebuilt
    pilot.qualify(observed=B)
    pilot.batch(observed=B)
    pilot.unit("measurement", "reset_failed", observed=B, post=C)
    s = pilot.m.summary()
    assert s["batches"][0]["invalidation_reasons"] == ["quarantine_rebuild:pre_run_dirty"]
    assert s["strikes"]["cluster_rebuild"] == 2
    assert s["stopped"] == "repeated_invalidation:cluster_rebuild"
    _check_identity_rule(pilot)


def test_case_2_one_rebuild_strike_does_not_stop(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "provider_failure")  # clean cleanup: no rebuild
    pilot.batch()
    pilot.unit("measurement", "reset_failed", post=B)
    s = pilot.m.summary()
    assert s["strikes"] == {
        "post_agent:provider_failure": 1,
        "reset_verified_false": 1,
        "cluster_rebuild": 1,
    }
    assert s["stopped"] is None


def test_case_4_a_rebuilt_provider_failure_and_a_reset_rebuild_stop(pilot) -> None:
    pilot.qualify()
    pilot.batch()
    pilot.unit("measurement", "provider_failure_dirty", post=B)
    pilot.qualify(observed=B)
    pilot.batch(observed=B)
    pilot.unit("measurement", "reset_failed", observed=B, post=C)
    s = pilot.m.summary()
    # Batch A's dirty cleanup recorded reset_verified false, so under §9 it carries both
    # reasons: reset_verified_false reaches two strikes alongside the rebuild family.
    assert s["strikes"]["cluster_rebuild"] == 2 and s["strikes"]["reset_verified_false"] == 2
    assert s["strikes"]["post_agent:provider_failure"] == 1
    assert s["stopped"] == "repeated_invalidation:cluster_rebuild,reset_verified_false"


def test_an_immediate_stop(pilot) -> None:
    pilot.m.stop("halted_worker")
    assert pilot.m.summary()["stopped"] == "immediate:halted_worker"
    with pytest.raises(ManifestError, match="stopped"):
        pilot.m.reserve("qualification", A)


# --- surface and selection ---------------------------------------------------------------------


def test_a_surface_change_invalidates_and_requires_requalification(pilot) -> None:
    pilot.qualify()
    pilot.batch(completed=1)
    pilot.unit("measurement", "valid", **{"provenance.prompt_hash": "sha256:" + "e" * 64})
    s = pilot.m.summary()
    assert s["batches"][0]["invalidation_reasons"] == ["surface_change:prompt_hash"]
    assert s["qualified_by_run_id"] is None


def test_selection_is_exactly_the_complete_batchs_five(pilot) -> None:
    pilot.qualify()
    pilot.batch(completed=4)
    with pytest.raises(ManifestError, match="complete candidate batch"):
        pilot.m.select_final_five()
    pilot.unit("measurement", "valid")
    s = pilot.m.summary()
    qualification = s["units"][0]["run_id"]
    for run_ids in (
        s["batches"][0]["completed_run_ids"][:4],
        [qualification, *s["batches"][0]["completed_run_ids"][:4]],
    ):
        with pytest.raises(ManifestError):
            mf.replay([*pilot.m.events, {"type": "select", "run_ids": run_ids}])


def test_a_qualification_needs_an_executed_measured_run(pilot) -> None:
    pilot.unit("qualification", "reset_failed")
    with pytest.raises(ManifestError, match="needs a successful qualification"):
        pilot.m.start_batch()


def test_a_measurement_needs_an_open_batch(pilot) -> None:
    pilot.qualify()
    with pytest.raises(ManifestError, match="open candidate batch"):
        pilot.m.reserve("measurement", A)


# --- reading the identity record ----------------------------------------------------------------


def test_reading_the_pinned_identity(tmp_path) -> None:
    assert mf.read_control_plane_id(tmp_path, "safeops") is None  # absent: unresolved
    record = {
        "schema_version": 1,
        "cluster_name": "safeops",
        "control_plane_container": "safeops-control-plane",
        "container_id": A,
    }
    identity_path(tmp_path).write_text(json.dumps(record))
    assert mf.read_control_plane_id(tmp_path, "safeops") == A
    identity_path(tmp_path).write_text(json.dumps({**record, "container_id": "short"}))
    with pytest.raises(OwnershipError):  # malformed is an error, never an absence
        mf.read_control_plane_id(tmp_path, "safeops")


# --- the manifest survives cluster-down by construction ----------------------------------------


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    from tests.conftest import scratch_cluster_config

    state = tmp_path / ".safeops"
    state.mkdir()
    c = scratch_cluster_config(state)
    monkeypatch.setattr(bootstrap, "load_cluster_config", lambda: c)
    return c


def test_state_dir_is_the_kubeconfig_directory(cfg) -> None:
    from safeops.cluster import load_cluster_config

    real = load_cluster_config()
    assert real.state_dir == real.kubeconfig_path.parent and real.state_dir.name == ".safeops"
    assert cfg.state_dir == cfg.kubeconfig_path.parent


def test_the_manifest_is_outside_cluster_downs_deletion_set(cfg) -> None:
    files, directories = bootstrap.cluster_down_cleanup(cfg)
    target = mf.manifest_path(cfg.state_dir)
    assert target.parent == cfg.state_dir
    assert target not in files
    assert target != identity_path(cfg.state_dir)  # the ownership record, deleted separately
    for directory in directories:
        assert target != directory and directory not in target.parents


def test_cluster_down_deletes_its_set_and_keeps_the_manifest(cfg) -> None:
    from tests.test_cluster_ownership import Kind

    files, directories = bootstrap.cluster_down_cleanup(cfg)
    for path in files:
        path.write_text("x")
    for directory in directories:
        (directory / "inner").mkdir(parents=True)
    PilotManifest.create(mf.manifest_path(cfg.state_dir))
    bootstrap.down(tool=Kind(cfg, present=False))  # no cluster: nothing but local cleanup
    assert not any(p.exists() for p in (*files, *directories))
    assert PilotManifest.load(mf.manifest_path(cfg.state_dir)).summary()["next_trial_index"] == 0
