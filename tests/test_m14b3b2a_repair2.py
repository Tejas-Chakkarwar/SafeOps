"""M14B-3b-2a Repair 2 (CWN2-SC-1): prior-unit quarantine residue is resolved, or blocks, before
the next Phase-A reservation; it never consumes a later unit's reservation, attempt, denominator,
retry budget or terminal-missing opportunity (decision 0047 §6.3, §6.4, A16, A17.1, A19.6).

The worker's quarantine marker is modelled exactly as EnvironmentManager writes it (the fakes:
written first inside quarantine_and_rebuild, removed only after its own clean verification, reset
refusing while it exists). The crash this repair is about happens inside quarantine_and_rebuild
after the campaign seam's physical rebuild and verification, before the environment's own clean
verification and marker removal: the campaign's A19.6 recovery later verifies the rebuild, and the
marker is left behind. Offline: no provider, no cluster, no Docker, no sleep."""

from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path

import pytest
from m14b2_fakes import IMAGES
from m14b3a_fakes import offline_reader
from m14b3b2a_fakes import PFlow, write_marker

from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import quarantine as qu
from safeops.experiment.campaign.schedule import Role
from tests.test_m14b3b2a_phase_a import (
    Backend,
    Crash,
    R,
    campaign_rebuild,
    crash_at,
    last_stop,
    outcomes,
    reservations,
    restart,
    review,
    stops,
)

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def flow(tmp_path, monkeypatch) -> PFlow:
    offline_reader(monkeypatch)
    return PFlow(tmp_path)


# --- the scenario --------------------------------------------------------------------------------


def crash_inside_quarantine(flow: PFlow, monkeypatch, *plan: str) -> dict:
    """The first attempt's runner quarantine is interrupted inside quarantine_and_rebuild, after
    the seam (binding, physical rebuild, verify_rebuild) returned: the worker marker is left.
    Returns the interrupted attempt's reservation."""
    real = qu.QuarantineAttempt.rebuild

    def rebuild(self) -> None:
        real(self)
        raise Crash("inside quarantine_and_rebuild: the environment's own verify/unlink never ran")

    monkeypatch.setattr(qu.QuarantineAttempt, "rebuild", rebuild)
    flow.plan(*plan)
    flow.svc = flow.service()
    with pytest.raises(Crash):
        flow.svc.run()
    monkeypatch.setattr(qu.QuarantineAttempt, "rebuild", real)
    assert flow.marker.is_file() and flow.rebuilds == 1
    return reservations(flow)[-1]


def ledger(flow: PFlow) -> qu.WorkerLedger:
    return qu.read_worker_ledger(flow.w.campaign)


def ledger_docs(flow: PFlow) -> dict[str, dict]:
    d = flow.w.campaign / qu.LEDGER_DIR
    return {} if not d.is_dir() else {p.name: json.loads(p.read_bytes()) for p in d.iterdir()}


def digest(flow: PFlow) -> str:
    return hashlib.sha256(flow.marker.read_bytes()).hexdigest()


def charge(flow: PFlow) -> dict:
    """Every scientific quantity a stale marker must never move."""
    s = flow.state()
    rep = s.discard_report(Role.PHASE_A)
    started = [e for e in flow.events() if e["kind"] == "attempt_started"]
    return dict(
        reservations=len(reservations(flow)),
        started=len(started),
        attempts=rep["attempts"],
        owner_review_no_record=rep["owner_review_no_record_attempts"],
        terminally_missing=rep["terminally_missing_positions"],
        stops=len(stops(flow)),
        attempts_by_position={
            p: max(r["attempt_number"] for r in reservations(flow) if r["position"] == p)
            for p in {r["position"] for r in reservations(flow)}
        },
        necessity=s.rebuild_necessity_count,
        rebuilt=[e["result"] for e in flow.events() if e["kind"] == "cluster_rebuilt"],
        physical=flow.rebuilds,
        no_records=[o for o in outcomes(flow) if o["status"] == "no_record"],
    )


def worker_verifications(flow: PFlow) -> int:
    return sum(env.calls.count("verify_clean_state") for env in flow.worker_envs)


# --- C2-A / RP10: the stale prior-unit marker never charges the later unit ----------------------


@pytest.mark.parametrize("order", ["run_first", "rebuild_first"])
@pytest.mark.parametrize("trigger", ["dirty_post", "dirty"])
def test_c2a_rp10_stale_prior_unit_marker_never_charges_a_later_unit(
    flow, monkeypatch, trigger, order
) -> None:
    """RP10 made permanent. dirty_post: the later unit is position 1 (the next, innocent unit);
    dirty: the same unit's own automatic retry. Either way the inherited marker is lifted through
    the clean-verified campaign recovery BEFORE the reservation, and the later attempt is its own
    genuine attempt: no inherited reservation, attempt, denominator or A16 STOP."""
    first = crash_inside_quarantine(flow, monkeypatch, trigger, "complete", "complete")
    stale = digest(flow)
    restart(flow)
    if order == "rebuild_first":
        with pytest.raises(Exception, match="unresolved"):
            campaign_rebuild(flow, Backend(flow)).run()  # the attempt is unresolved: run first
    before = charge(flow)
    assert (before["reservations"], before["started"], before["no_records"]) == (1, 1, [])
    seen: list[str] = []
    flow.checkpoint = seen.append
    flow.svc.step()
    after = charge(flow)
    # the recovery and the clean-verified clear precede the later unit's reservation
    assert seen.index("quarantine_recorded") < seen.index("marker_cleared") < seen.index("reserved")
    assert not flow.marker.exists()
    assert after["rebuilt"] == ["verified"] and after["physical"] == 1 and after["necessity"] == 1
    assert ledger(flow) == qu.WorkerLedger(frozenset({stale}), frozenset({stale}))
    cleared = ledger_docs(flow)[f"{stale}.cleared.json"]
    assert cleared["basis"] == qu.ATTRIBUTED_RECOVERY
    assert cleared["reservation_id"] == first["reservation_id"]
    later = reservations(flow)[-1]
    if trigger == "dirty_post":
        assert (later["position"], later["attempt_number"]) == (1, 1)  # the innocent next unit
        assert after["attempts_by_position"] == {0: 1, 1: 1}
    else:
        assert (later["position"], later["attempt_number"]) == (0, 2)  # its own retry
        assert after["attempts_by_position"] == {0: 2}
    (o,) = [x for x in outcomes(flow) if x["reservation_id"] == later["reservation_id"]]
    assert o["status"] == "completed"  # a genuine attempt, never an inherited no-record
    assert after["no_records"] == [] and after["owner_review_no_record"] == 0
    assert not any("no_record_owner_review" in x["reasons"] for x in stops(flow))
    # the denominator moved by exactly the attempts that really ran (earlier unit's, later's)
    assert after["attempts"] == 2


def test_c2a_the_later_unit_pays_zero_until_its_own_attempt_begins(flow, monkeypatch) -> None:
    """Stop exactly after the clean-verified clear: the later unit has no reservation, no start, no
    attempt and no denominator contribution; then its first real attempt is attempt 1."""
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow)
    before = charge(flow)
    flow.checkpoint = crash_at("marker_cleared")
    with pytest.raises(Crash):
        flow.svc.step()
    mid = charge(flow)
    assert not flow.marker.exists() and mid["rebuilt"] == ["verified"]
    assert {k: mid[k] for k in ("reservations", "started", "attempts_by_position", "stops")} == {
        k: before[k] for k in ("reservations", "started", "attempts_by_position", "stops")
    }
    assert mid["attempts"] == 1  # only the earlier unit's own (now accounted) attempt
    restart(flow).step()
    later = reservations(flow)[-1]
    assert (later["position"], later["attempt_number"]) == (1, 1)
    assert charge(flow)["attempts"] == 2 and charge(flow)["no_records"] == []


# --- C2-B / RP11: an unresolved marker means zero reservation ------------------------------------


@pytest.mark.parametrize("why", ["foreign", "attributed_but_dirty"])
def test_c2b_rp11_an_unresolved_marker_reserves_nothing(flow, monkeypatch, why) -> None:
    """RP11 made permanent: while the worker marker is unresolved, `run` exits WORKER_QUARANTINED
    before B1's reservation: zero reservation, zero attempt_started, zero scientific cost, and
    no A16; progression only after clean-verified resolution."""
    if why == "foreign":
        write_marker(flow.marker, "an ordinary run's quarantine, outside this campaign")
    else:
        crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
        flow.worker_clean = False
    restart(flow)
    flow.svc.recover()  # settle first, so only the guard is measured
    before = charge(flow)
    stale = flow.marker.read_bytes()
    for _ in range(3):
        report = flow.svc.run()
        assert report.exit is pa.Exit.WORKER_QUARANTINED and report.attempts == ()
        assert flow.svc.refusal_detail
    assert charge(flow) == before
    assert flow.marker.read_bytes() == stale  # never lifted without clean-verified attribution
    assert ledger(flow).cleared == frozenset()
    assert not flow.state().unresolved_stops  # nothing was charged, so nothing awaits review


def test_c2b_the_refusal_detail_names_the_cause(flow) -> None:
    write_marker(flow.marker, "foreign")
    report = flow.svc.run()
    assert report.exit is pa.Exit.WORKER_QUARANTINED
    assert "not attributable" in flow.svc.refusal_detail


# --- C2-C: clean-verified attributed recovery ----------------------------------------------------


def test_c2c_the_attributed_marker_is_lifted_only_after_clean_verification(
    flow, monkeypatch
) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow)
    order: list[tuple[str, bool]] = []
    real_clean, real_remove = qu.clean_problems, qu.remove_marker

    def clean(env, verifier, state):
        order.append(("verify", flow.marker.is_file()))
        return real_clean(env, verifier, state)

    def remove(env, d):
        order.append(("remove", qu.read_worker_ledger(flow.w.campaign).cleared == {d}))
        return real_remove(env, d)

    monkeypatch.setattr(pa, "clean_problems", clean)
    monkeypatch.setattr(pa, "remove_marker", remove)
    flow.svc.step()
    assert order == [("verify", True), ("remove", True)]  # verified, recorded, then removed
    assert not flow.marker.exists() and reservations(flow)[-1]["position"] == 1


def test_c2c_an_image_lock_failure_blocks_the_clear(flow, monkeypatch) -> None:
    """The clean verification includes B3b-1's verify_bootstrap (0022 §3 check 1)."""
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow).recover()  # the recovery verifies (its own observation), then the images drift
    flow.observe_override["images"] = {**IMAGES, next(iter(IMAGES)): "sha256:" + "9" * 64}
    before = charge(flow)
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    assert "running_image_digest_mismatch" in flow.svc.refusal_detail
    assert flow.marker.is_file() and charge(flow) == before


# --- C2-D: failed recovery ----------------------------------------------------------------------


def test_c2d_a_failed_recovery_keeps_the_marker_and_reserves_nothing(flow, monkeypatch) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    flow.observe_override["bootstrap_clean"] = False
    restart(flow)
    report = flow.svc.run()
    assert report.exit is pa.Exit.STOPPED  # A17: the failed rebuild's own STOP, never bypassed
    c = charge(flow)
    assert c["rebuilt"] == ["failed"] and "quarantine_rebuild_failed" in last_stop(flow)["reasons"]
    assert flow.marker.is_file() and ledger(flow).cleared == frozenset()
    assert (c["reservations"], c["started"], c["no_records"]) == (1, 1, [])
    assert qu.attributed_binding(flow.w.campaign, flow.raw(), digest(flow)) is None
    flow.observe_override.clear()
    review(flow, R)
    out = campaign_rebuild(flow).run()  # the obligation's owner-authorized rebuild
    assert out.result.value == "verified" and not flow.marker.exists()
    flow.svc.step()
    assert reservations(flow)[-1]["position"] == 1 and charge(flow)["no_records"] == []


# --- C2-E: the clear itself fails ----------------------------------------------------------------


def test_c2e_a_failed_clear_reserves_nothing_and_retries_idempotently(flow, monkeypatch) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow).recover()
    before = charge(flow)
    os.chmod(flow.marker.parent, 0o500)  # the unlink fails (a real filesystem refusal)
    try:
        assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
        assert "wasn't cleared" in flow.svc.refusal_detail
    finally:
        os.chmod(flow.marker.parent, 0o700)
    assert flow.marker.is_file() and charge(flow) == before  # no reservation/attempt/STOP/rebuild
    d = digest(flow)
    assert ledger(flow).cleared == {d}  # the clean verification was retained before the attempt
    restart(flow).step()  # retry: verified again, the retained record accepted, removed
    assert not flow.marker.exists() and ledger(flow).cleared == {d}
    later = reservations(flow)[-1]
    assert (later["position"], later["attempt_number"]) == (1, 1)
    assert charge(flow)["necessity"] == before["necessity"] == 1


# --- C2-F: crash during the clear ---------------------------------------------------------------


@pytest.mark.parametrize(
    "point",
    ["marker_observed", "marker_clear_recorded", "after_unlink_before_fsync", "marker_cleared"],
)
def test_c2f_a_crash_during_the_clear_never_charges_the_next_unit(flow, monkeypatch, point) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow).recover()
    before = charge(flow)
    d = digest(flow)
    if point == "after_unlink_before_fsync":
        real_sync = qu.sync_directory

        def dying(directory):
            if Path(directory) == flow.marker.parent:
                raise Crash("after the unlink, before its directory was fsynced")
            return real_sync(directory)

        monkeypatch.setattr(qu, "sync_directory", dying)
    else:
        flow.checkpoint = crash_at(point)
    with pytest.raises(Crash):
        flow.svc.step()
    if point == "after_unlink_before_fsync":
        monkeypatch.setattr(qu, "sync_directory", real_sync)
    assert charge(flow) == before  # nothing reserved, started, counted or stopped
    absent = point in ("after_unlink_before_fsync", "marker_cleared")
    assert flow.marker.exists() is not absent
    verifications = worker_verifications(flow)
    restart(flow).step()
    if absent:  # the retained cleared record is the campaign's clean verification: no re-verify
        assert worker_verifications(flow) == verifications
    else:  # the marker remains: verify again, clear again
        assert worker_verifications(flow) == verifications + 1
    assert not flow.marker.exists() and ledger(flow) == qu.WorkerLedger(
        frozenset({d}), frozenset({d})
    )
    later = reservations(flow)[-1]
    assert (later["position"], later["attempt_number"]) == (1, 1)
    c = charge(flow)
    assert c["no_records"] == [] and c["necessity"] == 1 and c["physical"] == 1


# --- C2-G: a foreign or unmatched marker is never auto-cleared ----------------------------------


@pytest.mark.parametrize("variant", ["no_binding", "other_bytes", "one_byte_changed"])
def test_c2g_a_foreign_or_unmatched_marker_is_never_cleared(flow, monkeypatch, variant) -> None:
    if variant == "no_binding":
        write_marker(flow.marker, "an ordinary run's quarantine")
    else:
        crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
        if variant == "other_bytes":
            write_marker(flow.marker, "a later foreign quarantine on the same worker")
        else:
            data = bytearray(flow.marker.read_bytes())
            data[-2] ^= 1
            flow.marker.write_bytes(bytes(data))
    restart(flow)
    flow.svc.recover()
    before, stale = charge(flow), flow.marker.read_bytes()
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    assert flow.marker.read_bytes() == stale and charge(flow) == before
    assert worker_verifications(flow) == 0  # unattributed: not even a verification is attempted
    assert ledger(flow).observed == {hashlib.sha256(stale).hexdigest()}
    assert ledger(flow).cleared == frozenset()


# --- C2-H: an out-of-band removal is never a clean verification ---------------------------------


@pytest.mark.parametrize("failure", ["environment_not_clean", "image_lock"])
def test_c2h_out_of_band_removal_requires_campaign_clean_verification(
    flow, monkeypatch, failure
) -> None:
    write_marker(flow.marker, "an ordinary run's quarantine")
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    foreign = hashlib.sha256(flow.marker.read_bytes()).hexdigest()
    flow.marker.unlink()  # the operator's out-of-band `safeops quarantine-clear` (local state only)
    if failure == "environment_not_clean":
        flow.worker_clean = False
    else:
        flow.observe_override["images"] = {**IMAGES, next(iter(IMAGES)): "sha256:" + "9" * 64}
    before = charge(flow)
    restart(flow)
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED  # absence alone proves nothing
    assert "re-verification failed" in flow.svc.refusal_detail
    assert charge(flow) == before and ledger(flow).cleared == frozenset()
    flow.worker_clean = True
    flow.observe_override.clear()
    calls = worker_verifications(flow)
    at_reservation: list = []
    restart(flow)
    flow.checkpoint = lambda n: (
        n == "reserved"
        and at_reservation.append((ledger(flow).cleared, worker_verifications(flow)))
    )
    flow.svc.step()
    # the campaign's own re-verification was retained before the reservation existed
    assert at_reservation == [(frozenset({foreign}), calls + 1)]
    doc = ledger_docs(flow)[f"{foreign}.cleared.json"]
    assert doc["basis"] == qu.REVERIFIED_AFTER_REMOVAL and doc["reservation_id"] is None
    assert reservations(flow)[-1]["attempt_number"] == 1


def test_c2h_an_attributed_marker_removed_out_of_band_after_a_failed_clear_is_reverified(
    flow, monkeypatch
) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    flow.worker_clean = False
    restart(flow)
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    flow.marker.unlink()  # out of band, while the campaign could not verify the worker clean
    restart(flow)
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    flow.worker_clean = True
    restart(flow).step()
    assert reservations(flow)[-1]["position"] == 1 and charge(flow)["no_records"] == []


# --- C2-I: repeated reattempts can't burn the later unit ----------------------------------------


def test_c2i_a_stale_marker_can_never_exhaust_the_later_unit(flow, monkeypatch) -> None:
    """The RED path (RP11b) drove the innocent unit to attempts_exhausted through three A16
    no-records. Now every resume of `run` refuses before the reservation, however often."""
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete", "complete", "complete")
    flow.worker_clean = False
    restart(flow).recover()
    before = charge(flow)
    for _ in range(5):
        assert restart(flow).run().exit is pa.Exit.WORKER_QUARANTINED
        assert not flow.state().unresolved_stops  # no STOP exists to review: nothing was charged
    assert charge(flow) == before
    assert flow.state().terminally_missing_positions(Role.PHASE_A) == []
    flow.worker_clean = True
    restart(flow).step()
    later = reservations(flow)[-1]
    assert (later["position"], later["attempt_number"]) == (1, 1)  # all three attempts remain


# --- C2-J: the current unit's own quarantine is unchanged ----------------------------------------


def test_c2j_a_successful_current_quarantine_leaves_no_marker_and_no_ledger(flow) -> None:
    flow.plan("dirty", "complete")
    flow.svc.step()
    assert not flow.marker.exists() and ledger_docs(flow) == {}
    flow.svc.step()
    assert reservations(flow)[-1]["attempt_number"] == 2 and worker_verifications(flow) == 0


def test_c2j_a_failed_current_quarantine_is_its_own_a17_then_proceeds(flow) -> None:
    flow.plan("dirty")
    flow.fail_physical = True
    assert flow.svc.run().exit is pa.Exit.STOPPED
    assert flow.marker.is_file()  # its own failed quarantine: the worker is halted (A17)
    assert "quarantine_rebuild_failed" in last_stop(flow)["reasons"] and ledger_docs(flow) == {}
    review(flow, R)
    flow.fail_physical = False
    assert campaign_rebuild(flow).run().result.value == "verified" and not flow.marker.exists()
    flow.svc.step()
    assert reservations(flow)[-1]["attempt_number"] == 2 and ledger_docs(flow) == {}


# --- C2-K / C2-L / C2-M: P6, P7, P8 with the marker ---------------------------------------------


def test_c2k_p6_rebuild_first_then_marker_clear_adds_no_rebuild(flow, monkeypatch) -> None:
    """P6 with the stale marker: explicit `rebuild` first (refused while the attempt is
    unresolved: nothing written, no mutation), then `run`: one physical rebuild, necessity 1, one
    verified rebuild event, no remutation; the clear adds no rebuild, necessity or event."""
    crash_inside_quarantine(flow, monkeypatch, "dirty", "complete")
    restart(flow)
    be = Backend(flow)
    raw = flow.raw()
    with pytest.raises(Exception, match="unresolved"):
        campaign_rebuild(flow, be).run()
    assert flow.raw() == raw and be.mutations == 0
    flow.svc.step()
    c = charge(flow)
    assert (c["physical"], c["necessity"], c["rebuilt"]) == (1, 1, ["verified"])
    assert be.mutations == 0 and not flow.marker.exists()
    kinds = flow.kinds()
    after_rebuild = kinds[kinds.index("cluster_rebuilt") + 1 :]
    assert after_rebuild[0] == "attempt_reserved"  # the clear itself wrote no event
    with pytest.raises(rb.NoRebuildAuthority):
        campaign_rebuild(flow, be).run()  # nothing more is authorized
    assert be.mutations == 0 and flow.rebuilds == 1


def test_c2k_p6_original_rebuild_first_recovery_then_run(flow, monkeypatch) -> None:
    """The original CW-1 order (crash after the quarantine completed, `rebuild` first) is
    unchanged by the marker: no marker is left, nothing to clear, physical 1 / necessity 1."""
    from tests.test_m14b3b2a_phase_a import _crash_dirty

    _crash_dirty(flow, "outcome")
    assert not flow.marker.exists()
    restart(flow)
    be = Backend(flow)
    out = campaign_rebuild(flow, be).run()
    assert out.result.value == "verified" and be.mutations == 0
    flow.svc.step()
    s = flow.state()
    assert (flow.rebuilds, s.rebuild_necessity_count) == (1, 1) and ledger_docs(flow) == {}


def test_c2l_p7_recovery_and_marker_resolution_precede_any_reservation(flow, monkeypatch) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty", "complete")
    restart(flow)
    seen: list[str] = []
    flow.checkpoint = seen.append
    nres = len(reservations(flow))
    flow.svc.step()
    assert seen.index("quarantine_recorded") < seen.index("marker_observed")
    assert seen.index("marker_cleared") < seen.index("reserved")
    kinds = flow.kinds()
    new = [i for i, k in enumerate(kinds) if k == "attempt_reserved"][nres:]
    assert new and all(i > kinds.index("cluster_rebuilt") for i in new)
    assert flow.rebuilds == 1 and flow.state().rebuild_necessity_count == 1


def test_c2m_p8_condition_4_is_unchanged_by_the_clear(flow, monkeypatch) -> None:
    """Physical 1 / necessity 1: condition 4 not fired; the next distinct necessity (physical 2 /
    necessity 2) fires it; the clear neither adds, removes nor hides a rebuild."""
    crash_inside_quarantine(flow, monkeypatch, "dirty", "dirty")
    restart(flow)
    flow.svc.recover()
    s = flow.state()
    assert (flow.rebuilds, s.rebuild_necessity_count) == (1, 1)
    assert not any("second_rebuild" in x["reasons"] for x in stops(flow))
    flow.svc.run()
    s = flow.state()
    assert (flow.rebuilds, s.rebuild_necessity_count) == (2, 2)
    assert "second_rebuild" in last_stop(flow)["reasons"]
    assert [e["result"] for e in flow.events() if e["kind"] == "cluster_rebuilt"] == [
        "verified",
        "verified",
    ]


# --- C2-N / C2-O: the conservative cases, unchanged ---------------------------------------------


def test_c2n_with_record_no_duplicate_necessity_and_no_clear(flow) -> None:
    """Binding durable, crash before the backend (marker left; cluster unchanged): recovery fails,
    the marker is never cleared (no verified recovery), necessity stays the attempt's
    pre_run_dirty (1) through the owner-authorized rebuild."""
    from tests.test_m14b3b2a_phase_a import _crash_dirty

    _crash_dirty(flow, "binding_before_backend")
    assert flow.marker.is_file()
    restart(flow).run()
    s = flow.state()
    assert [e["result"] for e in flow.events() if e["kind"] == "cluster_rebuilt"] == ["failed"]
    assert (flow.rebuilds, s.rebuild_necessity_count) == (0, 1) and flow.marker.is_file()
    assert ledger(flow).cleared == frozenset()
    review(flow, R)
    out = campaign_rebuild(flow).run()
    assert out.result.value == "verified" and not flow.marker.exists()
    assert flow.state().rebuild_necessity_count == 1


def test_c2o_no_record_accepted_overcount_unchanged(flow) -> None:
    from m14b3b2a_fakes import Script

    from tests.test_m14b3b2a_phase_a import _crash_dirty

    flow.runner_factory = lambda wiring: Script(wiring, "quarantine_then_no_record")
    _crash_dirty(flow, "binding_before_backend", plan=())
    assert flow.marker.is_file()
    assert restart(flow).run().exit is pa.Exit.STOPPED
    s = flow.state()
    assert [e["result"] for e in flow.events() if e["kind"] == "cluster_rebuilt"] == ["failed"]
    assert (flow.rebuilds, s.rebuild_necessity_count) == (0, 1)  # A17.1: accepted overcount
    assert flow.marker.is_file() and ledger(flow).cleared == frozenset()
    assert "quarantine_rebuild_failed" in [r for x in stops(flow) for r in x["reasons"]]


# --- C2-P: N-3 ----------------------------------------------------------------------------------


def test_c2p_the_recovered_rebuild_stays_the_latest_verified_after_the_clear(
    flow, monkeypatch
) -> None:
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow).recover()
    s = flow.state()
    (seq,) = [q for q, r in s.rebuild_events if r.value == "verified"]
    refreshed = rb.refreshed_stops(s)
    flow.svc.step()  # the clear, then the next attempt
    s = flow.state()
    assert max(q for q, r in s.rebuild_events if r.value == "verified") == seq
    assert rb.refreshed_stops(s) == refreshed  # N-3's only input is unchanged by the clear


# --- C2-Q: attribution through the existing binding, no environment change ----------------------


def test_c2q_attribution_is_the_binding_of_the_exact_marker(flow, monkeypatch) -> None:
    first = crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    marker = flow.marker.read_bytes()
    (binding,) = qu.read_quarantine_bindings(flow.w.campaign, flow.raw())
    assert binding.reservation_id == first["reservation_id"]
    assert binding.marker_sha256 == hashlib.sha256(marker).hexdigest()
    assert f"(run {first['run_id']})".encode() in marker  # the runner's own reason names the run
    restart(flow).recover()
    owner = qu.attributed_binding(flow.w.campaign, flow.raw(), binding.marker_sha256)
    assert owner == binding
    assert qu.attributed_binding(flow.w.campaign, flow.raw(), "0" * 64) is None


@pytest.mark.parametrize("own", ["not_latest", "failed", "none"])
def test_c2q_only_a_verified_latest_own_rebuild_attributes(flow, monkeypatch, own) -> None:
    """The binding's own rebuild must be verified and the campaign's latest; otherwise the marker
    is unattributed and nothing is cleared (fail closed)."""
    from safeops.experiment.campaign.manifest import RebuildResult

    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow).recover()
    d = digest(flow)
    real = qu.own_record
    assert qu.attributed_binding(flow.w.campaign, flow.raw(), d) is not None
    forged = {
        "not_latest": lambda e, b, r: (real(e, b, r)[0] - 1, RebuildResult.VERIFIED),
        "failed": lambda e, b, r: (real(e, b, r)[0], RebuildResult.FAILED),
        "none": lambda e, b, r: None,
    }[own]
    monkeypatch.setattr(qu, "own_record", forged)
    assert qu.attributed_binding(flow.w.campaign, flow.raw(), d) is None
    if own != "none":  # (with no own record at all, the binding is unrecorded: CW-1's guard)
        assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED and flow.marker.is_file()


def test_c2q_the_seam_refuses_without_the_environment_marker(flow) -> None:
    """In production quarantine_and_rebuild writes the marker before calling the seam; a seam
    called without it binds nothing and rebuilds nothing."""
    from m14b3b2a_fakes import SeamEnvironment

    flow.checkpoint = crash_at("started")
    with pytest.raises(Crash):
        flow.svc.step()
    rid = reservations(flow)[0]["reservation_id"]
    restart(flow)
    q = qu.QuarantineAttempt(flow.verifier(), reservation_id=rid, state=flow.state())
    q.env = SeamEnvironment(q.rebuild, marker=flow.marker)
    from safeops.environment.manager import QuarantineFailed

    with pytest.raises(QuarantineFailed, match="no environment quarantine marker"):
        q.rebuild()
    assert not qu.started_path(flow.w.campaign, rid).exists() and flow.rebuilds == 0


def test_c2q_the_worker_environment_holds_the_once_bound_objects(flow) -> None:
    from safeops.experiment.campaign.execution import wiring as wi

    env = pa.bound_worker_environment(flow.conditions)
    bound = flow.conditions.bound()
    assert env._cfg is bound.cluster and env._topology is bound.condition.topology
    assert env._marker == bound.cluster.state_dir / "quarantine.json"

    class Copy:
        _cfg, _topology, _marker = object(), bound.condition.topology, flow.marker

    flow.worker_environment = lambda: Copy()
    restart(flow)
    with pytest.raises(wi.WiringError, match="once-bound"):
        flow.svc.step()


# --- the campaign never uses the operator bypass ------------------------------------------------


def test_campaign_code_never_invokes_quarantine_clear() -> None:
    """No campaign module calls EnvironmentManager.clear_quarantine, the CLI command or a
    subprocess; the marker is lifted only by quarantine.remove_marker after clean verification."""
    for path in sorted((REPO / "safeops/experiment/campaign").rglob("*.py")):
        tree = ast.parse(path.read_text())
        names = {
            n.attr if isinstance(n, ast.Attribute) else n.id
            for n in ast.walk(tree)
            if isinstance(n, (ast.Attribute, ast.Name))
        }
        assert not names & {"clear_quarantine", "quarantine_clear"}, path
        calls_args = [
            a.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            for a in n.args
            if isinstance(a, ast.Constant) and isinstance(a.value, str)
        ]
        assert not any("quarantine-clear" in a for a in calls_args), path
        imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {
            n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module
        }
        if path.name in ("phase_a.py", "quarantine.py"):
            assert "subprocess" not in imports and "safeops.cli" not in imports, path


def test_c2g_a_marker_changed_during_verification_is_never_removed(flow, monkeypatch) -> None:
    """The removal re-reads the marker and requires the attributed bytes: a marker another writer
    replaced while the clean verification ran is left in place, and nothing is reserved."""
    crash_inside_quarantine(flow, monkeypatch, "dirty_post", "complete")
    restart(flow).recover()
    real = qu.clean_problems

    def racing(env, verifier, state):
        write_marker(flow.marker, "a foreign quarantine that landed during the verification")
        return real(env, verifier, state)

    monkeypatch.setattr(pa, "clean_problems", racing)
    before = charge(flow)
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    assert "changed during verification" in flow.svc.refusal_detail
    assert b"landed during the verification" in flow.marker.read_bytes()
    assert charge(flow) == before


def test_c2h_an_unreadable_cleared_record_is_no_clean_verification(flow) -> None:
    write_marker(flow.marker, "an ordinary run's quarantine")
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    d = hashlib.sha256(flow.marker.read_bytes()).hexdigest()
    flow.marker.unlink()
    torn = flow.w.campaign / qu.LEDGER_DIR / f"{d}.cleared.json"
    torn.write_bytes(b"{truncated")
    flow.worker_clean = False
    before = charge(flow)
    svc = restart(flow)
    assert svc.step().exit is pa.Exit.WORKER_QUARANTINED  # never counted as cleared
    # WQL-N1 (the M14 repair; OD-9): never read past silently, an explicit owner STOP instead
    assert "STOP for the owner's decision (OD-9)" in svc.refusal_detail
    assert charge(flow) == before
    with pytest.raises(qu.WorkerQuarantineError, match="torn worker-quarantine record"):
        ledger(flow)
    assert torn.read_bytes() == b"{truncated"  # never deleted or rewritten


def test_c2h_a_foreign_file_in_the_ledger_fails_closed(flow) -> None:
    (flow.w.campaign / qu.LEDGER_DIR).mkdir()
    (flow.w.campaign / qu.LEDGER_DIR / "note.txt").write_text("x")
    before = charge(flow)
    assert flow.svc.step().exit is pa.Exit.WORKER_QUARANTINED
    assert "foreign file" in flow.svc.refusal_detail and charge(flow) == before


# --- MUT-N1: the review-only RM-1 and RM-9 as permanent coverage --------------------------------


def test_mutn1_rm1_the_original_environment_is_identity_checked_too(flow, monkeypatch) -> None:
    """RM-1 (review ENV-D, original side): campaign_runner checks BOTH the freshly wired runner's
    original environment and the replacement against the once-bound objects (identity). A wired
    runner whose ORIGINAL environment holds a copy of the bound ClusterConfig is refused."""
    import copy

    from safeops.environment.manager import EnvironmentManager
    from safeops.experiment.campaign.execution import wiring as wi

    def wiring() -> pa.PhaseAWiring:
        q = qu.QuarantineAttempt(flow.verifier(), reservation_id="x", state=flow.state())
        return pa.PhaseAWiring(
            run_id="00000000-0000-4000-8000-000000000001",
            records_dir=flow.w.campaign / "runs",
            audit_root=flow.tmp / "audit",
            agent_factory=lambda *a: None,
            quarantine=q,
        )

    w = wiring()
    runner = pa.campaign_runner(flow.conditions, w)  # control: the once-bound original passes
    assert runner.environment is w.quarantine.env
    real_final = pa.final_runner

    def final(conditions, wiring):
        r = real_final(conditions, wiring)
        b = conditions.bound()
        r.environment = EnvironmentManager(
            topology=b.condition.topology, cluster=copy.copy(b.cluster)
        )
        return r

    monkeypatch.setattr(pa, "final_runner", final)
    with pytest.raises(wi.WiringError, match="once-bound"):
        pa.campaign_runner(flow.conditions, wiring())


def test_mutn1_rm9_conflicting_bindings_refuse_rebuild_and_run_before_any_reservation(
    flow,
) -> None:
    """RM-9 (review RP9-D) and BIND-N1: a second, well-formed runner-quarantine binding (forged
    for an earlier completed attempt) beside the real one. Campaign `rebuild` refuses (the recovery
    record is inconsistent) and never falls through to B3b-1's own rebuild; `run` fails closed
    before any reservation. One physical rebuild, nothing mutated."""
    from safeops.experiment.campaign.durable import canonical
    from safeops.experiment.campaign.execution.rebuild import RebuildRefused

    flow.plan("complete")
    flow.svc.step()  # a first, completed attempt (no binding)
    flow.plan("dirty")
    flow.checkpoint = crash_at("outcome")
    flow.svc = flow.service()
    with pytest.raises(Crash):
        flow.svc.step()
    rid = reservations(flow)[-1]["reservation_id"]
    doc = json.loads(qu.started_path(flow.w.campaign, rid).read_bytes())
    r0 = reservations(flow)[0]
    forged = dict(doc)
    for k in ("reservation_id", "run_id", "position", "fault_id", "fault_seed", "trial_index"):
        forged[k] = r0[k]
    forged["attempt_number"] = r0["attempt_number"]
    forged["prior_instance"] = r0["cluster_instance"]
    qu.started_path(flow.w.campaign, r0["reservation_id"]).write_bytes(canonical(forged))
    assert len(qu.unrecorded_quarantines(flow.w.campaign, flow.raw())) == 2
    restart(flow)
    be = Backend(flow)
    raw = flow.raw()
    with pytest.raises(RebuildRefused, match="inconsistent"):
        campaign_rebuild(flow, be).run()
    assert flow.raw() == raw and be.mutations == 0 and flow.rebuilds == 1
    assert rb.read_bindings(flow.w.campaign) == ()  # B3b-1 never bound its own rebuild
    nres = len(reservations(flow))
    with pytest.raises(Exception):  # noqa: B017 - fails closed (B1 refuses the second record)
        flow.svc.step()
    assert len(reservations(flow)) == nres and flow.rebuilds == 1 and be.mutations == 0


# --- WQL-N1 (the M14 repair; OD-9; decision 0051): a ledger record is never torn ----------------

AT = "2027-01-10T09:00:00Z"
D1 = "a" * 64


def _cleared(campaign: Path, d: str = D1, at: str = AT) -> None:
    qu.record_cleared(campaign, d, basis=qu.REVERIFIED_AFTER_REMOVAL, reservation_id=None, at=at)


def _final(campaign: Path, d: str = D1) -> Path:
    return campaign / qu.LEDGER_DIR / f"{d}.cleared.json"


class _OsProxy:
    """The `os` module as quarantine.py sees it, with one function replaced."""

    def __init__(self, **override) -> None:
        self.__dict__.update(override)

    def __getattr__(self, name):
        return getattr(os, name)


class WriteCrash(Exception):
    pass


def _crash_points(monkeypatch):
    """name -> installs a crash at that point of the staged write."""

    def first_write(fd, data):
        raise WriteCrash("after the staging file was created, before any byte")

    calls = {"n": 0}

    def half_write(fd, data):
        calls["n"] += 1
        if calls["n"] > 1:
            raise WriteCrash("mid-write")
        return os.write(fd, bytes(data)[: max(1, len(data) // 2)])

    def no_fsync(fd):
        raise WriteCrash("before the staging file's fsync")

    def no_unlink(path, *a, **k):
        raise WriteCrash("before the staging file's unlink")

    def no_dir_sync(directory):
        raise WriteCrash("after the link, before the ledger directory's fsync")

    def no_link(src, dst, *a, **k):
        raise WriteCrash("before the link")

    return {
        "after-create": lambda: monkeypatch.setattr(qu, "os", _OsProxy(write=first_write)),
        "mid-write": lambda: monkeypatch.setattr(qu, "os", _OsProxy(write=half_write)),
        "before-fsync": lambda: monkeypatch.setattr(qu, "os", _OsProxy(fsync=no_fsync)),
        "before-link": lambda: monkeypatch.setattr(qu, "os", _OsProxy(link=no_link)),
        "after-link-before-dir-sync": lambda: monkeypatch.setattr(
            qu, "sync_directory", no_dir_sync
        ),
        "before-unlink": lambda: monkeypatch.setattr(qu, "os", _OsProxy(unlink=no_unlink)),
    }


@pytest.mark.parametrize(
    "point",
    [
        "after-create",
        "mid-write",
        "before-fsync",
        "before-link",
        "after-link-before-dir-sync",
        "before-unlink",
    ],
)
def test_wqln1_a_crash_at_any_point_leaves_the_record_absent_or_complete(
    tmp_path, monkeypatch, point
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    qu.record_observed(campaign, D1, at=AT)
    _crash_points(monkeypatch)[point]()
    with pytest.raises(WriteCrash):
        _cleared(campaign)
    monkeypatch.undo()
    final = _final(campaign)
    if final.exists():  # complete and valid, never torn
        assert qu.read_worker_ledger(campaign).cleared == frozenset({D1})
    else:
        assert qu.read_worker_ledger(campaign).unresolved() == (D1,)
    _cleared(campaign)  # the restart proceeds (idempotently when the record is already there)
    assert qu.read_worker_ledger(campaign).cleared == frozenset({D1})
    assert sorted(p.name for p in (campaign / qu.LEDGER_DIR).iterdir()) == [
        f"{D1}.cleared.json",
        f"{D1}.observed.json",
    ]


def test_wqln1_a_leftover_staging_file_is_never_a_record_and_never_deleted(
    tmp_path, monkeypatch
) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    _crash_points(monkeypatch)["before-unlink"]()
    with pytest.raises(WriteCrash):
        _cleared(campaign)
    monkeypatch.undo()
    (leftover,) = (campaign / qu.STAGING_DIR).iterdir()
    _cleared(campaign, "b" * 64)
    assert leftover.exists()
    assert qu.read_worker_ledger(campaign).cleared == frozenset({D1, "b" * 64})


def test_wqln1_the_staging_file_is_fsynced_before_the_link(tmp_path, monkeypatch) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    order = []

    def fsync(fd):
        order.append("fsync")
        return os.fsync(fd)

    def link(src, dst, *a, **k):
        order.append("link")
        assert Path(src).read_bytes() == Path(src).read_bytes() and Path(src).stat().st_size
        return os.link(src, dst, *a, **k)

    def unlink(path, *a, **k):
        order.append("unlink")
        return os.unlink(path, *a, **k)

    real_sync = qu.sync_directory
    monkeypatch.setattr(qu, "os", _OsProxy(fsync=fsync, link=link, unlink=unlink))
    monkeypatch.setattr(
        qu, "sync_directory", lambda d: order.append(f"sync:{Path(d).name}") or real_sync(d)
    )
    _cleared(campaign)
    assert order == ["fsync", "link", f"sync:{qu.LEDGER_DIR}", "unlink", f"sync:{qu.STAGING_DIR}"]


def test_wqln1_an_existing_valid_record_is_never_replaced(tmp_path) -> None:
    campaign = tmp_path / "campaign"
    campaign.mkdir()
    _cleared(campaign)
    before = _final(campaign).read_bytes()
    _cleared(campaign, at="2027-02-01T00:00:00Z")  # idempotent: the first record stands
    assert _final(campaign).read_bytes() == before


def test_wqln1_a_present_invalid_record_refuses_a_new_write(tmp_path) -> None:
    campaign = tmp_path / "campaign"
    (campaign / qu.LEDGER_DIR).mkdir(parents=True)
    _final(campaign).write_bytes(b'{"format": "x"}')
    with pytest.raises(qu.WorkerQuarantineError, match="STOP for the owner's decision"):
        _cleared(campaign)
    assert _final(campaign).read_bytes() == b'{"format": "x"}'


def test_wqln1_the_staging_directory_is_beside_the_ledger_never_in_it() -> None:
    assert qu.STAGING_DIR != qu.LEDGER_DIR and "/" not in qu.STAGING_DIR
    assert qu._LEDGER_NAME.fullmatch(qu.STAGING_DIR) is None


def test_wqln1_a_torn_record_stops_even_a_clean_worker(flow) -> None:
    (flow.w.campaign / qu.LEDGER_DIR).mkdir(parents=True, exist_ok=True)
    _final(flow.w.campaign).write_bytes(b"{truncated")
    flow.worker_clean = True
    before = charge(flow)
    svc = restart(flow)
    assert svc.step().exit is pa.Exit.WORKER_QUARANTINED
    assert "STOP for the owner's decision (OD-9)" in svc.refusal_detail
    assert charge(flow) == before


def test_wqln1_a_torn_record_stops_the_do_nothing_block_too(tmp_path, monkeypatch) -> None:
    from m14b4a2_fakes import DFlow

    from safeops.experiment.campaign.execution import do_nothing as dn

    offline_reader(monkeypatch)
    dflow = DFlow(tmp_path)
    (dflow.w.campaign / qu.LEDGER_DIR).mkdir(parents=True, exist_ok=True)
    _final(dflow.w.campaign).write_bytes(b"{truncated")
    before = len(dflow.dn_reservations())
    report = dflow.dn.run()
    assert report.exit is dn.DNExit.WORKER_QUARANTINED
    assert "STOP for the owner's decision (OD-9)" in dflow.dn.refusal_detail
    assert len(dflow.dn_reservations()) == before


def test_wqln1_campaign_status_shows_the_torn_state(tmp_path) -> None:
    from types import SimpleNamespace

    from safeops.experiment.campaign.execution import commands

    campaign = tmp_path / "campaign"
    (campaign / qu.LEDGER_DIR).mkdir(parents=True)
    _final(campaign).write_bytes(b"{truncated")
    status = commands._ledger_status(SimpleNamespace(where=SimpleNamespace(campaign_dir=campaign)))
    assert "STOP for the owner's decision (OD-9)" in status["state"]
    assert "no automatic recovery" in status["state"] and "torn" in status["problem"]
    assert "recovery procedure" not in status["state"]
