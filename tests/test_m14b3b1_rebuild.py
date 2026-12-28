"""M14B-3b-1 steps 3-4: the durable one-shot rebuild binding (A19.6), A17.1/A17.2 rebuild
precedence, crash and restart re-verification, multiple STOPs, and campaign image-lock
enforcement at rebuild verification (0022 §3 check 1, §16) — with ordinary, non-campaign
bootstrap and quarantine left exactly as they were.

Offline: fabricated freezes, locks, evidence and manifests; the physical rebuild is a fake
backend with an explicit mutation counter; crashes are injected at named orchestrator points.
No provider, cluster, kind, Docker or Helm."""

from __future__ import annotations

import dataclasses
import inspect
import json
import subprocess
import sys
from pathlib import Path

import pytest
from m14b2_fakes import D1, IMAGES, credentials, lock_bytes
from m14b3b1_fakes import Crash, CWorld, FakeBackend, clock_from, crash_at, ids, lock_file
from test_m14b2_freeze import real_lock_problems

from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.execution import rebuild as xr
from safeops.experiment.campaign.manifest import EventKind, RebuildResult, StopReason
from safeops.experiment.campaign.state import Action, StateError

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def cw(tmp_path) -> CWorld:
    return CWorld(tmp_path)


def make(cw: CWorld, backend: FakeBackend | None = None, checkpoint=None) -> xr.CampaignRebuild:
    cw.write()
    return xr.CampaignRebuild(
        campaign_dir=cw.campaign,
        repo_root=cw.w.root,
        backend=backend or FakeBackend(cw),
        topology_sha256=cw.topology_sha256,
        qualification_run_ids=cw.qrids,
        clock=clock_from(),
        new_id=ids(),
        checkpoint=checkpoint or (lambda name: None),
    )


def restart(old: xr.CampaignRebuild, backend=None, checkpoint=None) -> xr.CampaignRebuild:
    """A new process over the same disk: nothing is carried in memory."""
    return xr.CampaignRebuild(
        campaign_dir=old.campaign_dir,
        repo_root=old.repo_root,
        backend=backend or old.backend,
        topology_sha256=old.topology_sha256,
        qualification_run_ids=old.qualification_run_ids,
        clock=clock_from(),
        new_id=ids(9000),
        checkpoint=checkpoint or (lambda name: None),
    )


def state(cw: CWorld):
    cw.sync()
    return cw.log.state()


def rebuilt_events(cw: CWorld) -> list[dict]:
    cw.sync()
    return [e for e in cw.log.events if e["kind"] == EventKind.CLUSTER_REBUILT.value]


def binding_files(cw: CWorld) -> list[str]:
    d = cw.campaign / rb.REBUILDS_DIR
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def obligation(cw: CWorld) -> str:
    rid = cw.log.reserve()
    cw.log.admit(rid)
    cw.log.start(rid)
    cw.log.discard(rid, "pre_agent", "pre_run_dirty")  # A16.2
    return rid


# --- the one-shot binding ------------------------------------------------------------------------


def test_first_binding_is_durable_before_any_mutation_and_consumes_the_stop(cw) -> None:
    stop = cw.credential_stop()
    seen = {}
    backend = FakeBackend(cw)

    def on_rebuild():
        seen["files"] = binding_files(cw)

    backend.on_rebuild = on_rebuild
    out = make(cw, backend).run()
    assert out.result is RebuildResult.VERIFIED and out.mutated and not out.resumed
    assert seen["files"] == [f"stop-{stop:06d}.json", f"stop-{stop:06d}.started.json"]
    (b,) = rb.read_bindings(cw.campaign)
    assert b.authority == rb.Authority(
        rb.AuthorityKind.CREDENTIAL_STOP, stop_seq=stop, refusal_seq=stop - 1
    )
    assert b.base_seq == stop + 1 and b.freeze_sha256 == cw.w.anchor
    assert b.prior_instance == "a" * 64 and b.physical is rb.PhysicalResult.COMPLETED
    assert rb.consumed_stops((b,)) == frozenset({stop})
    assert backend.mutations == 1


def test_a_second_binding_of_the_same_stop_is_refused(cw) -> None:
    stop = cw.credential_stop()
    rebuild = make(cw)
    rebuild.run()
    with pytest.raises(rb.NoRebuildAuthority):  # consumed: no authority remains
        rebuild.run()
    # even if authority were (wrongly) recomputed as available, the name makes it one-shot
    raw = cw.manifest.read_bytes()
    # Repair 1, N-3: its own verified rebuild also refreshed it (a second, independent guard);
    # both guards are disabled below so the O_EXCL name is still the guard exercised.
    assert stop in rb.refreshed_stops(state(cw))
    with pytest.raises(rb.BindingError, match="one-shot"):
        orig = rb.consumed_stops
        orig_refreshed = rb.refreshed_stops
        try:
            rb.consumed_stops = lambda bindings: frozenset()
            rb.refreshed_stops = lambda s: frozenset()
            rb.bind(
                cw.campaign,
                raw,
                qualification_run_ids=cw.qrids,
                binding_id=ids(50)(),
                at="2027-01-10T12:00:00Z",
            )
        finally:
            rb.consumed_stops = orig
            rb.refreshed_stops = orig_refreshed
    assert binding_files(cw).count(f"stop-{stop:06d}.json") == 1
    assert rebuild.backend.mutations == 1


def test_bind_refuses_while_a_bound_rebuild_is_unconcluded(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    with pytest.raises(rb.BindingError, match="unconcluded"):
        rb.bind(
            cw.campaign,
            cw.manifest.read_bytes(),
            qualification_run_ids=cw.qrids,
            binding_id=ids(60)(),
            at="2027-01-10T12:00:00Z",
        )


def test_a_binding_reads_back_identically_after_restart(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    first = rb.read_bindings(cw.campaign)
    again = rb.read_bindings(cw.campaign)
    assert first == again and len(first) == 1 and not first[0].started


def test_resume_verify_and_failure_never_restore_a_consumed_stop(cw) -> None:
    stop = cw.credential_stop()
    backend = FakeBackend(cw, fail=True)
    rebuild = make(cw, backend)
    assert rebuild.run().result is RebuildResult.FAILED
    s = state(cw)
    halted = s.unresolved_stops[-1]
    cw.log.review(halted.seq, "resume")  # the failed rebuild's STOP resumed (A17.1)
    cw.append()
    backend.fail = False
    out = restart(rebuild).run()
    assert out.binding.authority.kind is rb.AuthorityKind.OBLIGATION  # never the STOP again
    assert out.result is RebuildResult.VERIFIED
    assert stop in rebuild.status().consumed_stops
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()  # verified rebuild: still consumed; no obligation remains
    assert backend.mutations == 2


def test_a_fresh_credential_stop_gets_its_own_binding(cw) -> None:
    first = cw.credential_stop()
    rebuild = make(cw)
    rebuild.run()
    cw.sync()
    cw.log.review(first, "resume")
    second = cw.credential_stop()  # a later fresh refusal: a new STOP seq
    cw.append()
    out = restart(rebuild).run()
    assert out.binding.authority.stop_seq == second != first
    assert rebuild.backend.mutations == 2
    assert {b.authority.stop_seq for b in rb.read_bindings(cw.campaign)} == {first, second}


# --- crash and restart matrix --------------------------------------------------------------------


def test_crash_before_durable_binding_consumes_nothing(cw, monkeypatch) -> None:
    cw.credential_stop()
    rebuild = make(cw)

    def failing(path, data):
        raise OSError("injected crash before the binding exists")

    monkeypatch.setattr(rb, "write_once", failing)
    with pytest.raises(OSError):
        rebuild.run()
    monkeypatch.undo()
    assert binding_files(cw) == [] and rebuild.backend.mutations == 0
    out = restart(rebuild).run()  # the authority was never consumed
    assert out.result is RebuildResult.VERIFIED and not out.resumed
    assert rebuild.backend.mutations == 1


def test_crash_immediately_after_binding_resumes_the_same_binding(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    (bound,) = rb.read_bindings(cw.campaign)
    assert rebuild.backend.mutations == 0
    out = restart(rebuild).run()
    assert out.resumed and out.mutated and out.binding.binding_id == bound.binding_id
    assert out.result is RebuildResult.VERIFIED and rebuild.backend.mutations == 1
    assert len(rb.read_bindings(cw.campaign)) == 1


def test_crash_after_initiation_before_the_backend_runs_is_reverified_never_rerun(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("started"))
    with pytest.raises(Crash):
        rebuild.run()
    assert rebuild.backend.mutations == 0
    out = restart(rebuild).run()
    # the mutation may or may not have happened: it is never invoked again, only re-verified;
    # here it never ran, so the instance is unchanged and the rebuild is truthfully failed
    assert out.resumed and not out.mutated and rebuild.backend.mutations == 0
    assert out.result is RebuildResult.FAILED and "cluster_instance_unchanged" in out.problems


def test_crash_during_the_physical_rebuild_is_reverified_never_rerun(cw) -> None:
    cw.credential_stop()
    backend = FakeBackend(cw)

    def die():
        raise Crash("during")

    backend.on_rebuild = die
    rebuild = make(cw, backend)
    with pytest.raises(Crash):
        rebuild.run()
    assert backend.mutations == 1
    backend.on_rebuild = None
    out = restart(rebuild).run()
    assert out.resumed and not out.mutated and backend.mutations == 1
    assert out.result is RebuildResult.VERIFIED


@pytest.mark.parametrize("point", ["physical", "verified"])
def test_crash_after_physical_success_before_retention_reverifies(cw, point) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at(point))
    with pytest.raises(Crash):
        rebuild.run()
    assert rebuild.backend.mutations == 1 and rebuilt_events(cw) == []
    out = restart(rebuild).run()
    assert out.resumed and not out.mutated and rebuild.backend.mutations == 1
    assert out.result is RebuildResult.VERIFIED
    assert rebuild.backend.observations == (2 if point == "verified" else 1)


def test_crash_after_verification_retained_reconstructs_without_a_second_rebuild(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("recorded"))
    with pytest.raises(Crash):
        rebuild.run()
    status = restart(rebuild).status()
    ((b, seq, result),) = status.concluded
    assert result is RebuildResult.VERIFIED and status.unconcluded is None
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()
    assert rebuild.backend.mutations == 1 and len(rebuilt_events(cw)) == 1


def test_a_concurrent_second_process_never_invokes_the_mutation_again(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    (b,) = rb.read_bindings(cw.campaign)
    assert rb.mark_started(cw.campaign, b, at="2027-01-10T12:00:00Z") is True
    assert rb.mark_started(cw.campaign, b, at="2027-01-10T12:00:01Z") is False


# --- A17.1, A17.2, A16: precedence and necessity counting ----------------------------------------


def test_a17_1_failed_rebuild_with_no_prior_obligation(cw) -> None:
    cw.credential_stop()
    assert cw.log.state().rebuild_necessity_count == 0 and cw.log.state().obligation is None
    backend = FakeBackend(cw, fail=True)
    rebuild = make(cw, backend)
    out = rebuild.run()
    assert out.result is RebuildResult.FAILED and out.problems == ("physical_rebuild_failed",)
    s = state(cw)
    assert s.rebuild_necessity_count == 1  # counted exactly once
    assert s.obligation is not None  # an obligation for that same necessity
    assert s.required_stop is None  # the immediate STOP is already retained
    halted = s.unresolved_stops[-1]
    assert StopReason.QUARANTINE_REBUILD_FAILED in halted.reasons and halted.unit is None
    with pytest.raises(rb.NoRebuildAuthority) as exc:  # no automatic retry, no retry before resume
        restart(rebuild).run()
    assert exc.value.code == "failed_rebuild_under_review" and backend.mutations == 1


def test_a17_1_resume_permits_one_explicit_retry_of_the_same_obligation(cw) -> None:
    cw.credential_stop()
    backend = FakeBackend(cw, fail=True)
    rebuild = make(cw, backend)
    rebuild.run()
    s = state(cw)
    cw.log.review(s.unresolved_stops[-1].seq, "resume")
    cw.append()
    out = restart(rebuild).run()  # still failing: the same obligation, not a new necessity
    assert out.result is RebuildResult.FAILED and state(cw).rebuild_necessity_count == 1
    cw.log.review(state(cw).unresolved_stops[-1].seq, "resume")
    cw.append()
    backend.fail = False
    out = restart(rebuild).run()
    assert out.result is RebuildResult.VERIFIED and out.binding.authority.kind.value == "obligation"
    s = state(cw)
    assert s.obligation is None and s.rebuild_necessity_count == 1  # discharged, not re-counted
    assert backend.mutations == 3


def test_a17_2_terminate_forbids_every_retry_and_keeps_the_obligation_visible(cw) -> None:
    cw.credential_stop()
    backend = FakeBackend(cw, fail=True)
    rebuild = make(cw, backend)
    rebuild.run()
    s = state(cw)
    cw.log.review(s.unresolved_stops[-1].seq, "terminate")
    cw.append()
    backend.fail = False
    with pytest.raises(rb.NoRebuildAuthority) as exc:
        restart(rebuild).run()
    assert exc.value.code == "campaign_terminated" and backend.mutations == 1
    assert state(cw).obligation is not None  # truthfully outstanding, never discharged


def test_a17_2_a_bound_rebuild_is_not_executed_after_termination(cw) -> None:
    stop = cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    cw.sync()
    cw.log.review(stop, "terminate")
    cw.append()
    out = restart(rebuild).run()
    assert out.result is None and out.resumed and not out.mutated
    assert rebuild.backend.mutations == 0 and rebuilt_events(cw) == []


def test_a16_an_obligation_rebuild_runs_beside_an_unrelated_stop_and_resolves_nothing(cw) -> None:
    rid = obligation(cw)
    other = cw.log.stop(["admission_or_budget"])  # an unrelated, signalled STOP
    rebuild = make(cw)
    out = rebuild.run()
    assert out.result is RebuildResult.VERIFIED
    assert out.binding.authority.trigger_reservation_id == rid
    s = state(cw)
    assert s.obligation is None and other in {x.seq for x in s.unresolved_stops}


def test_an_unrelated_review_never_discharges_the_obligation(cw) -> None:
    obligation(cw)
    other = cw.log.stop(["admission_or_budget"])
    cw.log.review(other, "resume")
    s = cw.log.state()
    assert s.obligation is not None and not s.unresolved_stops
    assert cw.authority().kind is rb.AuthorityKind.OBLIGATION


def test_condition_4_fires_at_the_second_necessity_and_again_after_resume(cw) -> None:
    obligation(cw)  # necessity 1 (retained trigger)
    rebuild = make(cw)
    assert rebuild.run().result is RebuildResult.VERIFIED
    assert state(cw).rebuild_necessity_count == 1
    stop2 = cw.credential_stop()
    cw.append()
    out = restart(rebuild).run()  # a verified rebuild with no obligation: necessity 2
    assert out.result is RebuildResult.VERIFIED
    s = state(cw)
    assert s.rebuild_necessity_count == 2
    second = [x for x in s.unresolved_stops if StopReason.SECOND_REBUILD in x.reasons]
    assert len(second) == 1  # retained at once
    for x in s.unresolved_stops:
        cw.log.review(x.seq, "resume")
    stop3 = cw.credential_stop()
    cw.append()
    restart(rebuild).run()  # necessity 3: a new condition-4 STOP (A16.3), never reset
    s = state(cw)
    assert s.rebuild_necessity_count == 3
    assert [x for x in s.unresolved_stops if StopReason.SECOND_REBUILD in x.reasons]
    assert stop2 != stop3


def test_an_obligation_outranks_a_coexisting_credential_stop_whose_authority_it_consumes(cw):
    """INTENDED EXPECTATION CHANGE UNDER N-3 OWNER RULING — not an assertion weakening.
    Reviewed candidate: after the obligation rebuild verified, the still-unresolved credential
    STOP authorized one more (counted) rebuild: `status().authority.stop_seq == stop`. Owner
    ruling for B3b-1 Repair 1: the verified rebuild, retained after the STOP's refusal, consumes
    that STOP's rebuild authority; the STOP stays unresolved; no second physical rebuild."""
    stop = cw.credential_stop()
    cw.log.rebuilt("failed")  # a runner-owned quarantine rebuild failed (A17.1): an obligation
    halted = cw.log.stop(["quarantine_rebuild_failed"], trigger=cw.log.last)
    cw.log.review(halted, "resume")
    rebuild = make(cw)
    first = rebuild.run()
    assert first.binding.authority.kind is rb.AuthorityKind.OBLIGATION
    assert first.result is RebuildResult.VERIFIED
    assert stop not in rebuild.status().consumed_stops  # no binding: no fake STOP-derived rebuild
    s = state(cw)
    assert stop in {x.seq for x in s.unresolved_stops} and s.stops_by_seq[stop].resolved_by is None
    assert rb.refreshed_stops(s) == frozenset({stop})  # consumed by the later verified rebuild
    status = rebuild.status()
    assert status.authority is None and status.no_authority == "no_retained_rebuild_authority"
    with pytest.raises(rb.NoRebuildAuthority) as exc:
        restart(rebuild).run()
    assert exc.value.code == "no_retained_rebuild_authority"
    assert rebuild.backend.mutations == 1  # no second physical rebuild


def test_multiple_stops_are_preserved_and_isolated(cw) -> None:
    stop = cw.credential_stop()
    other = cw.log.stop(["admission_or_budget"])
    rebuild = make(cw)
    rebuild.run()
    s = state(cw)
    assert {stop, other} <= {x.seq for x in s.unresolved_stops}
    assert all(s.stops_by_seq[x].resolved_by is None for x in (stop, other))
    assert not s.reviews  # nothing reviewed, merged or resolved by the rebuild


def test_no_rebuild_is_recorded_while_a_reservation_is_unresolved(cw) -> None:
    rid = cw.log.reserve()
    assert cw.log.state().pending().reservation_id == rid
    with pytest.raises(rb.NoRebuildAuthority) as exc:
        make(cw).run()
    assert exc.value.code == "reservation_unresolved"


# --- verification and the campaign image lock ----------------------------------------------------


def _verified(cw: CWorld, **observation) -> xr.RebuildOutcome:
    cw.credential_stop()
    return make(cw, FakeBackend(cw, **observation)).run()


def test_a_valid_campaign_lock_verifies(cw) -> None:
    out = _verified(cw)
    assert out.result is RebuildResult.VERIFIED and out.problems == ()
    assert state(cw).cluster_instance == "rebuilt-1"


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (lambda p: p.unlink(), "image_lock_missing_or_malformed"),
        (lambda p: p.write_bytes(b"{not json"), "image_lock_missing_or_malformed"),
        (
            lambda p: p.write_bytes(json.dumps({"schema_version": 2, "images": IMAGES}).encode()),
            "image_lock_missing_or_malformed",
        ),
        (
            lambda p: p.write_bytes(
                lock_bytes({**IMAGES, "docker.io/library/postgres:16-alpine": "sha256:" + "8" * 64})
            ),
            "image_lock_not_the_frozen_images",
        ),
        (
            lambda p: (p.unlink(), p.symlink_to(p.parent / "elsewhere.json")),
            "image_lock_missing_or_malformed",
        ),
    ],
)
def test_a_bad_campaign_lock_fails_the_rebuild_and_is_never_rewritten(cw, damage, code) -> None:
    path = lock_file(cw.w.root)
    (path.parent / "elsewhere.json").write_bytes(lock_bytes())
    damage(path)
    before = sorted(
        (p.name, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
        for p in path.parent.iterdir()
    )
    out = _verified(cw)
    assert out.result is RebuildResult.FAILED and code in out.problems
    after = sorted(
        (p.name, p.read_bytes() if p.is_file() and not p.is_symlink() else None)
        for p in path.parent.iterdir()
    )
    assert after == before  # no automatic rewrite, regeneration or substitution


@pytest.mark.parametrize(
    ("images", "code"),
    [
        (
            {**IMAGES, "docker.io/library/postgres:16-alpine": "sha256:" + "9" * 64},
            "running_image_digest_mismatch",
        ),
        (
            {**IMAGES, "docker.io/library/postgres:16-alpine": "16-alpine"},
            "running_images_unsupported_identity",
        ),  # a tag, not a digest
        ({**IMAGES, "postgres:16-alpine": D1}, "running_images_unsupported_identity"),
        (
            {k: v for k, v in IMAGES.items() if "pause" not in k},
            "running_images_not_the_locked_set",
        ),
        ({**IMAGES, "docker.io/library/extra:1": D1}, "running_images_not_the_locked_set"),
        ({}, "running_images_unsupported_identity"),
    ],
)
def test_a_running_image_change_fails_the_rebuild(cw, images, code) -> None:
    out = _verified(cw, images=images)
    assert out.result is RebuildResult.FAILED and code in out.problems


@pytest.mark.parametrize(
    ("override", "code"),
    [
        ({"topology_sha256": "0" * 64}, "topology_not_the_frozen_topology"),
        ({"bootstrap_clean": False}, "bootstrap_invariants_not_clean"),
        ({"cluster_credentials": credentials(hours_left=-1)}, "cluster_credentials_not_valid"),
        ({"cluster_credentials": []}, "cluster_credentials_malformed"),
        ({"cluster_instance": "Bad Instance"}, "cluster_instance_malformed"),
    ],
)
def test_every_rebuild_verification_check_fails_closed(cw, override, code) -> None:
    out = _verified(cw, **override)
    assert out.result is RebuildResult.FAILED and code in out.problems


def test_a_process_bound_topology_other_than_the_frozen_one_fails(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw)
    rebuild.topology_sha256 = "0" * 64
    out = rebuild.run()
    assert "topology_not_the_frozen_topology" in out.problems


def test_a_changed_freeze_fails_verification(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw)
    (cw.campaign / "freeze.json").write_bytes(cw.w.freeze_raw + b" ")
    assert "freeze_not_the_anchored_freeze" in rebuild.run().problems


def test_an_observation_failure_is_a_failed_rebuild(cw) -> None:
    cw.credential_stop()
    backend = FakeBackend(cw)

    def broken():
        raise RuntimeError("reader down")

    backend.observe = broken
    out = make(cw, backend).run()
    assert out.result is RebuildResult.FAILED and out.problems == ("observation_unavailable",)


def test_an_obligation_topology_rebuild_with_a_valid_lock_verifies(cw) -> None:
    obligation(cw)
    out = make(cw).run()
    assert out.result is RebuildResult.VERIFIED and out.binding.stem.startswith("obligation-")


def test_verification_never_writes_into_the_checkout(cw) -> None:
    cw.credential_stop()
    before = sorted(p.relative_to(cw.w.root) for p in cw.w.root.rglob("*"))
    make(cw).run()
    assert sorted(p.relative_to(cw.w.root) for p in cw.w.root.rglob("*")) == before


# --- binding evidence integrity ------------------------------------------------------------------


def test_foreign_or_inconsistent_binding_evidence_fails_closed(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    d = cw.campaign / rb.REBUILDS_DIR
    (d / "notes.txt").write_text("x")
    with pytest.raises(rb.BindingError):
        rb.read_bindings(cw.campaign)
    (d / "notes.txt").unlink()
    (b,) = rb.read_bindings(cw.campaign)
    (d / f"{b.stem}.physical.json").write_bytes(b"{}\n")
    with pytest.raises((rb.BindingError, Exception)):
        rb.read_bindings(cw.campaign)


def test_a_binding_against_another_manifest_fails_closed(cw) -> None:
    cw.credential_stop()
    rebuild = make(cw, checkpoint=crash_at("bound"))
    with pytest.raises(Crash):
        rebuild.run()
    other = CWorld(cw.campaign.parent / "other")
    other.log.reserve()
    with pytest.raises(rb.BindingError):
        rb.check_bindings(rb.read_bindings(cw.campaign), other.log.raw())


# --- the production backend and ordinary bootstrap -----------------------------------------------


def test_the_production_backend_rebuilds_through_the_environment_abstraction(tmp_path, monkeypatch):
    from safeops.cluster import load_cluster_config
    from safeops.environment import manager

    children = []

    def run(args, **kw):
        children.append((args, kw))
        return subprocess.CompletedProcess(args, 0, None, "")

    monkeypatch.setattr(manager, "_run", run)
    env = manager.EnvironmentManager(image_check=False)
    env._cfg = dataclasses.replace(load_cluster_config(), kubeconfig_path=tmp_path / "kc")
    monkeypatch.setattr(env, "verify_clean_state", lambda: manager.CleanStateResult(True, ()))
    backend = xr.BootstrapRebuildBackend(
        environment=env,
        instance=lambda: "rebuilt-x",
        images=lambda: dict(IMAGES),
        credentials=lambda: credentials(),
        topology_sha256=lambda: "0" * 64,
    )
    backend.rebuild()
    assert [a for a, _ in children] == [
        [sys.executable, "-m", "safeops.bootstrap", "down"],
        [sys.executable, "-m", "safeops.bootstrap", "up"],
    ]
    assert all(kw["timeout"] == 1800 and "shell" not in kw for _, kw in children)
    obs = backend.observe()
    assert obs.cluster_instance == "rebuilt-x" and obs.bootstrap_clean is True


def test_ordinary_bootstrap_and_environment_never_import_the_campaign() -> None:
    import ast

    for path in [
        REPO / "safeops/bootstrap.py",
        *sorted((REPO / "safeops/environment").glob("*.py")),
    ]:
        tree = ast.parse(path.read_text())
        names = set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                names |= {a.name for a in n.names}
            elif isinstance(n, ast.ImportFrom) and n.module:
                names.add(n.module)
        assert not any("experiment.campaign" in m for m in names), path


def test_ordinary_cluster_up_is_the_unchanged_bootstrap_entry_point() -> None:
    makefile = (REPO / "Makefile").read_text()
    assert "cluster-up:\n\t$(UV) run python -m safeops.bootstrap up\n" in makefile
    assert "cluster-down:\n\t$(UV) run python -m safeops.bootstrap down\n" in makefile
    assert "campaign" not in makefile.split("cluster-up:")[1].split("\n\n")[0]


def test_ordinary_quarantine_needs_no_campaign_lock(tmp_path, monkeypatch) -> None:
    """The campaign lock requirement is not imposed on ordinary development flows: the real
    checkout has no campaign lock before the freeze, and the ordinary quarantine rebuild neither
    reads nor needs one."""
    from safeops.cluster import load_cluster_config
    from safeops.environment import manager

    # absent, or the image-lock commit's lock, unchanged and valid (LOCKFIX-1)
    assert real_lock_problems(REPO) == []
    monkeypatch.setattr(
        manager, "_run", lambda args, **kw: subprocess.CompletedProcess(args, 0, None, "")
    )
    env = manager.EnvironmentManager(image_check=False)
    env._cfg = dataclasses.replace(load_cluster_config(), kubeconfig_path=tmp_path / "kc")
    monkeypatch.setattr(env, "verify_clean_state", lambda: manager.CleanStateResult(True, ()))
    read = []
    real = rb.read_campaign_lock
    monkeypatch.setattr(rb, "read_campaign_lock", lambda root: read.append(root) or real(root))
    env.quarantine_and_rebuild("ordinary")
    assert read == [] and not env._marker.exists()


def test_the_rebuild_orchestrator_takes_no_force_or_reason() -> None:
    params = set(inspect.signature(xr.CampaignRebuild.__init__).parameters)
    assert not {p for p in params if any(w in p for w in ("force", "reason", "stop", "override"))}


# --- the campaign bootstrap check (0022 §3 check 1), outside any rebuild -------------------------


def _bootstrap(cw: CWorld, **observation) -> tuple[str, ...]:
    from m14b2_fakes import NOW

    return rb.verify_bootstrap(
        cw.observation(**observation),
        freeze_sha256=cw.w.anchor,
        campaign_dir=cw.campaign,
        repo_root=cw.w.root,
        topology_sha256=cw.topology_sha256,
        now=NOW,
    )


def test_a_campaign_bootstrap_with_the_valid_lock_passes(cw) -> None:
    assert _bootstrap(cw) == ()


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        (lambda p: p.unlink(), "image_lock_missing_or_malformed"),
        (lambda p: p.write_bytes(b"[]\n"), "image_lock_missing_or_malformed"),
        (
            lambda p: p.write_bytes(lock_bytes({**IMAGES, "registry.k8s.io/pause:3.10": D1})),
            "image_lock_not_the_frozen_images",
        ),
    ],
)
def test_a_campaign_bootstrap_fails_closed_on_the_lock(cw, damage, code) -> None:
    damage(lock_file(cw.w.root))
    assert code in _bootstrap(cw)


def test_a_campaign_bootstrap_fails_on_a_running_image_change(cw) -> None:
    images = {**IMAGES, "registry.k8s.io/pause:3.10": D1}
    assert _bootstrap(cw, images=images) == ("running_image_digest_mismatch",)


def test_a_bootstrap_under_another_anchor_fails(cw) -> None:
    from m14b2_fakes import NOW

    got = rb.verify_bootstrap(
        cw.observation(),
        freeze_sha256="0" * 64,
        campaign_dir=cw.campaign,
        repo_root=cw.w.root,
        topology_sha256=cw.topology_sha256,
        now=NOW,
    )
    assert got == ("freeze_not_the_anchored_freeze",)


# --- Repair 1, N-3: a verified rebuild consumes stale credential-STOP rebuild authority ----------
#
# Owner ruling for B3b-1 Repair 1: A verified campaign rebuild retained after a credential STOP's
# refusal consumes that STOP's rebuild authority, because the rebuild refreshes cluster
# credentials (A8). The STOP itself stays unresolved until its owner review.


def _obligation_beside_a_credential_stop(cw: CWorld) -> int:
    """An unresolved credential STOP, then a failed runner-owned quarantine rebuild (A17.1) whose
    halted-worker STOP is resumed: an outstanding obligation beside the credential STOP."""
    stop = cw.credential_stop()
    cw.log.rebuilt("failed")
    halted = cw.log.stop(["quarantine_rebuild_failed"], trigger=cw.log.last)
    cw.log.review(halted, "resume")
    return stop


def _eligible(cw: CWorld, consumed=frozenset()) -> tuple[int, ...]:
    """Eligibility over the log as last built or synced (state(cw) syncs from disk)."""
    return rb.eligible_credential_stops(tuple(cw.log.events), cw.log.state(), consumed)


def test_n3_case_a_the_obligation_rebuild_consumes_the_credential_stops_authority(cw) -> None:
    stop = _obligation_beside_a_credential_stop(cw)
    assert _eligible(cw) == (stop,)  # before: a proven, unconsumed credential STOP
    rebuild = make(cw)
    out = rebuild.run()
    assert out.binding.authority.kind is rb.AuthorityKind.OBLIGATION
    assert out.result is RebuildResult.VERIFIED
    s = state(cw)
    assert s.stops_by_seq[stop].resolved_by is None  # unresolved
    assert rb.credential_stop_problem(tuple(cw.log.events), s, stop) == ""  # still its proof
    (verified,) = [x for x, r in s.rebuild_events if r is RebuildResult.VERIFIED]
    assert s.stops_by_seq[stop].trigger_seq < verified  # cluster_rebuilt.seq > trigger_seq
    assert rb.refreshed_stops(s) == frozenset({stop}) and _eligible(cw) == ()
    assert rebuild.status().authority is None


def test_n3_case_b_no_second_physical_or_counted_rebuild_from_the_consumed_stop(cw) -> None:
    _obligation_beside_a_credential_stop(cw)
    rebuild = make(cw)
    rebuild.run()
    before = state(cw)
    necessity, rebuilds = before.rebuild_necessity_count, len(rebuilt_events(cw))
    for _ in range(3):  # an explicit rebuild request, repeated, from fresh processes
        with pytest.raises(rb.NoRebuildAuthority) as exc:
            restart(rebuild).run()
        assert exc.value.code == "no_retained_rebuild_authority"
    with pytest.raises(rb.NoRebuildAuthority):
        rb.bind(
            cw.campaign,
            cw.manifest.read_bytes(),
            qualification_run_ids=cw.qrids,
            binding_id=ids(80)(),
            at="2027-01-10T12:00:00Z",
        )
    after = state(cw)
    assert rebuild.backend.mutations == 1
    assert after.rebuild_necessity_count == necessity and len(rebuilt_events(cw)) == rebuilds
    assert not [x for x in after.unresolved_stops if StopReason.SECOND_REBUILD in x.reasons]
    assert not [f for f in binding_files(cw) if f.startswith("stop-")]  # no fake STOP binding


def test_n3_case_c_the_consumed_stop_still_requires_its_owner_review(cw) -> None:
    stop = _obligation_beside_a_credential_stop(cw)
    rebuild = make(cw)
    rebuild.run()
    s = state(cw)
    reviews = len(s.reviews)
    assert stop in {x.seq for x in s.unresolved_stops}
    assert s.next().action is Action.STOPPED  # only its owner review proceeds
    cw.log.reserve()  # a reservation appended in memory...
    with pytest.raises(StateError, match="awaits its owner review"):
        cw.log.state()  # ...is refused by B1's fold
    cw.sync()  # the refused reservation is never kept
    cw.log.review(stop, "resume")  # resume resolves only that STOP, as before
    cw.append()
    s = state(cw)
    assert stop not in {x.seq for x in s.unresolved_stops}
    assert s.stops_by_seq[stop].resolved_by is not None and len(s.reviews) == reviews + 1
    assert s.next().action is not Action.STOPPED
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()
    assert rebuild.backend.mutations == 1


def test_n3_case_d_and_h_a_credential_stop_after_the_verified_rebuild_keeps_its_authority(cw):
    old = _obligation_beside_a_credential_stop(cw)
    rebuild = make(cw)
    rebuild.run()
    cw.sync()
    cw.log.review(old, "resume")
    fresh = cw.credential_stop()  # new evidence after the verified rebuild: a new STOP seq
    cw.append()
    s = state(cw)
    assert fresh > old and fresh not in rb.refreshed_stops(s)  # never retroactively consumed
    assert rebuild.status().authority == rb.Authority(
        rb.AuthorityKind.CREDENTIAL_STOP, stop_seq=fresh, refusal_seq=fresh - 1
    )
    out = restart(rebuild).run()  # its own one-shot authority
    assert out.binding.authority.stop_seq == fresh and out.mutated
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()
    assert rebuild.backend.mutations == 2


def test_n3_a_stop_between_two_verified_rebuilds_is_consumed_by_the_later_one(tmp_path) -> None:
    cw = CWorld(tmp_path, attempts=0)  # rebuild evidence before the first attempt is uncounted
    cw.log.rebuilt("verified")  # an earlier runner-owned verified rebuild
    stop = cw.credential_stop()
    assert cw.authority().stop_seq == stop  # H: the earlier rebuild does not consume it
    cw.log.rebuilt("failed")  # then a failed runner-owned rebuild: an obligation
    halted = cw.log.stop(["quarantine_rebuild_failed"], trigger=cw.log.last)
    cw.log.review(halted, "resume")
    assert _eligible(cw) == (stop,)  # E: the failed rebuild consumed nothing
    rebuild = make(cw)
    assert rebuild.run().result is RebuildResult.VERIFIED  # the later, verified obligation rebuild
    assert rb.refreshed_stops(state(cw)) == frozenset({stop})
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()
    assert rebuild.backend.mutations == 1


def test_n3_case_e_a_failed_rebuild_consumes_no_credential_stop_authority(cw) -> None:
    stop = _obligation_beside_a_credential_stop(cw)
    backend = FakeBackend(cw, fail=True)
    rebuild = make(cw, backend)
    out = rebuild.run()
    assert out.result is RebuildResult.FAILED and out.binding.authority.kind.value == "obligation"
    s = state(cw)
    assert rb.refreshed_stops(s) == frozenset()
    assert _eligible(cw, rebuild.status().consumed_stops) == (stop,)  # still unused
    with pytest.raises(rb.NoRebuildAuthority) as exc:  # A17.1 still governs what runs next
        restart(rebuild).run()
    assert exc.value.code == "failed_rebuild_under_review"
    cw.log.review(s.unresolved_stops[-1].seq, "resume")
    cw.append()
    backend.fail = False
    assert restart(rebuild).run().result is RebuildResult.VERIFIED  # the obligation's retry
    assert rb.refreshed_stops(state(cw)) == frozenset({stop})  # consumed only now
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()
    assert backend.mutations == 2


@pytest.mark.parametrize(
    ("point", "invoked", "result"),
    [
        ("started", False, RebuildResult.FAILED),  # the backend never ran: instance unchanged
        ("physical", True, RebuildResult.VERIFIED),  # it ran; its result never got retained
    ],
)
def test_n3_an_uncertain_rebuild_consumes_only_once_its_reverification_is_verified(
    cw, point, invoked, result
) -> None:
    stop = _obligation_beside_a_credential_stop(cw)
    rebuild = make(cw, checkpoint=crash_at(point))
    with pytest.raises(Crash):
        rebuild.run()
    assert rb.refreshed_stops(state(cw)) == frozenset()  # started, not verified: nothing consumed
    out = restart(rebuild).run()  # A19.6: re-verified, never re-run
    assert out.result is result and out.resumed and not out.mutated
    assert rebuild.backend.mutations == (1 if invoked else 0)
    refreshed = rb.refreshed_stops(state(cw))
    assert refreshed == (frozenset({stop}) if result is RebuildResult.VERIFIED else frozenset())


def test_n3_case_f_restart_after_the_verified_rebuild_is_retained_rebuilds_nothing(cw) -> None:
    stop = _obligation_beside_a_credential_stop(cw)
    rebuild = make(cw, checkpoint=crash_at("recorded"))
    with pytest.raises(Crash):  # dies after retaining the verified rebuild, before returning
        rebuild.run()
    fresh = restart(rebuild)  # a new process: only the disk remains
    assert rb.refreshed_stops(state(cw)) == frozenset({stop})  # reconstructed from the manifest
    assert fresh.status().authority is None
    with pytest.raises(rb.NoRebuildAuthority):
        fresh.run()
    assert rebuild.backend.mutations == 1 and len(rebuilt_events(cw)) == 2


def test_n3_case_g_every_stop_predating_the_verified_rebuild_is_consumed_per_stop() -> None:
    """Per-STOP derivation. Two unresolved credential STOPs can't coexist in a valid campaign
    manifest (B1 refuses every reservation while a STOP awaits review: the next test), so the
    derivation is checked directly: every STOP whose trigger precedes the latest verified
    rebuild is consumed, each on its own; a later one, or one with no trigger, is not."""
    from types import SimpleNamespace as N

    fold = N(
        rebuild_events=[(3, RebuildResult.FAILED), (6, RebuildResult.VERIFIED)],
        unresolved_stops=(
            N(seq=2, trigger_seq=1),
            N(seq=5, trigger_seq=4),
            N(seq=8, trigger_seq=7),
            N(seq=9, trigger_seq=None),
        ),
    )
    assert rb.refreshed_stops(fold) == frozenset({2, 5})
    fold.rebuild_events.append((10, RebuildResult.FAILED))
    assert rb.refreshed_stops(fold) == frozenset({2, 5})  # a later failure consumes nothing
    fold.rebuild_events.append((11, RebuildResult.VERIFIED))
    assert rb.refreshed_stops(fold) == frozenset({2, 5, 8})


def test_n3_case_g_coexisting_stops_stay_unresolved_and_isolated(cw) -> None:
    stop = cw.credential_stop()
    cw.write()
    with pytest.raises(StateError, match="awaits its owner review"):
        cw.credential_stop()  # a second credential refusal can't be admitted beside it
    cw.sync()  # back to the retained log: the refused reservation is never kept
    other = cw.log.stop(["admission_or_budget"])  # an unrelated, signalled STOP beside it
    cw.log.rebuilt("failed")
    halted = cw.log.stop(["quarantine_rebuild_failed"], trigger=cw.log.last)
    cw.log.review(halted, "resume")
    rebuild = make(cw)
    assert rebuild.run().result is RebuildResult.VERIFIED
    s = state(cw)
    assert {stop, other} <= {x.seq for x in s.unresolved_stops}  # both unresolved
    assert stop in rb.refreshed_stops(s) and _eligible(cw) == ()
    with pytest.raises(rb.NoRebuildAuthority):
        restart(rebuild).run()
    assert rebuild.backend.mutations == 1
