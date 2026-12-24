"""M14B-3b-2b-1: `safeops campaign qualify` ordering (the B3b-2a handover's QR-N1; decision 0047
A8, A19.1, A19.2, §10, §19) and qualification → reconciliation → opening through the CLI.

Order: 1. the pre-qualification refresh (refresh/bootstrap), 2. the C1-C4 requalification
(M11B-4b harness: global preflight, then C1, C2, C3, C4), 3. the qualification (opened if needed,
then one attempt). The ordering tests use production-shaped stand-ins for the three external steps
that record every call in one independent event list; the qualification states they return are
real B3a states built only through B3a's recording operations (ProdWorld), and the gate that reads
them is the production flow's. The reconciliation tests run the real CLI over the real
QualificationService and the real B3b-1 opening. Offline: no provider, no cluster."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from m14b3b2b1_fakes import ProdWorld, invoke

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import commands as C
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.execution.quarantine import RefreshRefused
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition
from safeops.experiment.qualification.harness import QualificationRefused as M11CRefused


@dataclass
class _Preflight:
    outcome: str = "pass"
    detail: str = "ok"


@dataclass
class _Family:
    outcome: str
    stopped_at: str | None


class Steps:
    """The three external steps, recording into one list. `world` builds the real B3a states."""

    def __init__(self, world: ProdWorld) -> None:
        self.world = world
        self.events: list[str] = []
        self.refresh_result: tuple = ()
        self.refresh_raises: Exception | None = None
        self.preflight = _Preflight()
        self.stop_family: str | None = None
        self.harness_raises: Exception | None = None
        self.attempt_ok = True
        self.loaded: q.Loaded | None = None  # the qualification on disk, if any

    # Production.refresh() -> an object with run()
    def refresh(self):
        steps = self

        class Refresh:
            def run(self):
                steps.events.append("refresh")
                if steps.refresh_raises:
                    raise steps.refresh_raises
                return steps.refresh_result

        return Refresh()

    # the harness provider
    def harness(self):
        steps = self
        steps.events.append("harness")

        class Harness:
            def global_preflight(self):
                steps.events.append("preflight")
                return steps.preflight

            def run_family(self, family, preflight):
                steps.events.append(family)
                if steps.harness_raises:
                    raise steps.harness_raises
                if family == steps.stop_family:
                    return _Family("fault_failure", f"family-runs/{family}.json")
                return _Family("qualified", None)

        return Harness()

    # Production.qualification(...) -> a service over the real B3a state
    def service(self, families, replay):
        steps = self
        w = self.world

        class Service:
            qdir = None if steps.loaded is None else steps.loaded.qdir

            def recover(self):
                steps.events.append("recover")
                return steps.loaded

            def open(self):
                steps.events.append("open")
                steps.loaded = w.q_open()
                self.qdir = steps.loaded.qdir
                return steps.loaded

            def attempt(self):
                steps.events.append("attempt")
                loaded, aid, rid = w.q_started(steps.loaded)
                loaded = w.q_outcome(loaded, rid, ok=steps.attempt_ok)
                loaded = w.q_account(loaded, aid)
                if steps.attempt_ok:
                    loaded = q.close(loaded, at=w.at())
                else:
                    loaded = q.record_required_stop(loaded, at=w.at())
                steps.loaded = loaded
                return type("R", (), {"attempt_id": aid, "admitted": True, "status": "completed",
                                      "succeeded": steps.attempt_ok,
                                      "accounting": Accounting.RECONCILED})()  # fmt: skip

            def load(self):
                return steps.loaded

        return Service()


@pytest.fixture
def world(tmp_path, monkeypatch) -> ProdWorld:
    return ProdWorld(tmp_path, monkeypatch)


@pytest.fixture
def steps(world, monkeypatch) -> Steps:
    s = Steps(world)
    monkeypatch.setattr(prod_mod.Production, "refresh", lambda self: s.refresh())
    monkeypatch.setattr(
        prod_mod.Production,
        "qualification",
        lambda self, families, replay: s.service(families, replay),
    )
    return s


def qualify(steps: Steps) -> C.Outcome:
    return C.guarded(
        lambda: C.qualify(prod_mod.production(), steps.harness, lambda c: (), lambda *a: True)
    )


FULL = ["refresh", "harness", "preflight", "C1", "C2", "C3", "C4", "open", "attempt"]


# --- ordering --------------------------------------------------------------------------------


def test_successful_ordering_is_refresh_then_c1_to_c4_then_qualification(steps) -> None:
    out = qualify(steps)
    assert out.code is C.Code.OK, out.lines
    assert steps.events == FULL
    assert steps.loaded.state.closed["basis"] == "succeeded"


def test_a_refresh_failure_stops_before_c1_to_c4_and_the_qualification(steps) -> None:
    steps.refresh_result = ("physical_rebuild_failed",)
    out = qualify(steps)
    # F-02: the refresh's rebuild lifecycle ran, so this is never REFUSED's "nothing written"
    assert out.code is C.Code.OPERATOR and "physical_rebuild_failed" in out.lines[0]
    assert steps.events == ["refresh"] and steps.loaded is None


@pytest.mark.parametrize(
    "codes", [("image_lock_mismatch",), ("bootstrap_not_clean",), ("credentials_invalid",)]
)
def test_a_bootstrap_verification_failure_stops_everything_after_it(steps, codes) -> None:
    steps.refresh_result = codes
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR and steps.events == ["refresh"]  # after effect (F-02)


def test_a_refused_refresh_stops_everything_after_it(steps) -> None:
    steps.refresh_raises = RefreshRefused("the campaign is open")
    out = qualify(steps)
    assert out.code is C.Code.REFUSED and steps.events == ["refresh"]


def test_a_failed_preflight_stops_before_any_family(steps) -> None:
    steps.preflight = _Preflight("stop", "rbac row missing")
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR  # after the refresh acted (F-02)
    assert steps.events == ["refresh", "harness", "preflight"] and steps.loaded is None


@pytest.mark.parametrize("family", ["C1", "C2", "C3", "C4"])
def test_each_family_stop_ends_the_flow_before_the_qualification(steps, family) -> None:
    steps.stop_family = family
    out = qualify(steps)
    assert out.code is C.Code.STOP and "qualify-review" in out.lines[-1]
    upto = FULL.index(family) + 1
    assert steps.events == FULL[:upto] and steps.loaded is None


def test_an_m11c_refusal_ends_the_flow(steps) -> None:
    steps.harness_raises = M11CRefused("another family run holds the lock")
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR and steps.events == FULL[:4] and steps.loaded is None


def test_a_failed_qualification_attempt_is_a_stop_never_a_success(steps) -> None:
    steps.attempt_ok = False
    out = qualify(steps)
    assert out.code is C.Code.STOP
    assert steps.events == FULL and steps.loaded.state.closed is None


# --- restart and repetition: no refresh when no attempt would follow --------------------------


def test_a_closed_success_is_reported_and_nothing_runs_again(steps, world) -> None:
    steps.loaded = world.qualification_success()
    out = qualify(steps)
    assert out.code is C.Code.OK and steps.events == ["recover"]


def test_a_success_awaiting_reconciliation_runs_nothing(steps, world) -> None:
    steps.loaded = world.qualification_unreconciled()
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR
    assert "withheld" in out.lines[0] and "attempt_unreconciled:" in out.lines[0]
    assert steps.events == ["recover"]


def test_an_unresolved_stop_runs_nothing(steps, world) -> None:
    steps.loaded = world.qualification_failed()
    out = qualify(steps)
    assert out.code is C.Code.STOP and steps.events == ["recover"]


def test_a_terminated_qualification_runs_nothing(steps, world) -> None:
    steps.loaded = world.qualification_terminated()
    out = qualify(steps)
    assert out.code is C.Code.TERMINATED and steps.events == ["recover"]


def test_three_started_attempts_never_lead_to_a_fourth_or_a_refresh(steps, world) -> None:
    """§10: at most 3 attempts. After the third failure its STOP holds (resume is refused by
    B3a), and terminate ends the qualification; neither state refreshes or attempts again."""
    loaded = world.q_open()
    for i in range(3):
        loaded, aid, rid = world.q_started(loaded)
        loaded = world.q_outcome(loaded, rid, ok=False)
        loaded = world.q_account(loaded, aid)
        loaded = q.record_required_stop(loaded, at=world.at())
        if i < 2:
            loaded = q.review(
                loaded,
                stop_seq=max(loaded.state.unresolved),
                disposition=ReviewDisposition.RESUME,
                note="offline",
                at=world.at(),
            )
    steps.loaded = loaded
    assert qualify(steps).code is C.Code.STOP and steps.events == ["recover"]
    steps.loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.TERMINATE,
        note="offline",
        at=world.at(),
    )
    steps.events.clear()
    assert qualify(steps).code is C.Code.TERMINATED and steps.events == ["recover"]


def test_after_a_reviewed_stop_the_full_order_runs_again(steps, world) -> None:
    loaded = world.qualification_failed()
    steps.loaded = q.review(
        loaded,
        stop_seq=max(loaded.state.unresolved),
        disposition=ReviewDisposition.RESUME,
        note="offline",
        at=world.at(),
    )
    out = qualify(steps)
    assert out.code is C.Code.OK
    assert steps.events == ["recover", *[e for e in FULL if e != "open"]]  # already open


def test_a_qualification_under_another_freeze_is_never_reused(steps, world) -> None:
    """Stale evidence: the retained qualification belongs to an earlier freeze; the present freeze
    selects its own (absent) directory, so the full order runs and a new one is opened."""
    world.qualification_success()
    import json

    platform = {**json.loads(world.freeze_raw)["platform"], "kind_version": "v0.0.2"}
    world.write_freeze(world.freeze_bytes(platform=platform))
    world.evidence_override = {"platform": platform}  # the cluster now matches the new freeze
    assert prod_mod.present_qualification_dir(world.where) == q.qualification_dir(
        world.root, world.anchor
    )
    assert not prod_mod.present_qualification_dir(world.where).exists()
    out = qualify(steps)
    assert out.code is C.Code.OK and steps.events == FULL


def test_qualification_never_consumes_a_scheduled_unit(steps, world) -> None:
    qualify(steps)
    assert not world.manifest.exists()  # no campaign manifest, so no unit, attempt or position
    assert steps.loaded.state.unit == ("bad-deployment-config", 0, 0)  # its own unit (§10, R5)


# --- qualification, reconciliation and opening through the real CLI -----------------------------


def test_success_then_reconciliation_then_opening(world) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    assert invoke("campaign", "open").exit_code == 12  # not yet: UNRECONCILED
    r = invoke(
        "campaign", "reconcile", "--manifest", "qualification", "--attempt", aid,
        "--amount-usd", "0.05", "--source-category", "usage_record", "--reference", "console-1",
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    assert q.read(loaded.qdir).state.closed["basis"] == "succeeded"
    r = invoke("campaign", "open")
    assert r.exit_code == 0, r.output


def test_an_unresolved_reconciliation_never_authorizes_opening(world) -> None:
    loaded = world.qualification_unreconciled()
    aid = loaded.state.succeeded_attempt
    r = invoke(
        "campaign", "reconcile", "--manifest", "qualification", "--attempt", aid,
        "--unresolved", "--source-category", "usage_record", "--reference", "console-1",
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    assert invoke("campaign", "open").exit_code == 12
    assert not world.manifest.exists()


def test_a_malformed_reconciliation_leaves_the_qualification_unchanged(world) -> None:
    loaded = world.qualification_unreconciled()
    raw = (loaded.qdir / q.MANIFEST_NAME).read_bytes()
    r = invoke(
        "campaign", "reconcile", "--manifest", "qualification", "--attempt",
        loaded.state.succeeded_attempt, "--amount-usd", "five", "--source-category",
        "usage_record", "--reference", "console-1",
    )  # fmt: skip
    assert r.exit_code == 12
    assert (loaded.qdir / q.MANIFEST_NAME).read_bytes() == raw
    assert invoke("campaign", "open").exit_code == 12


def test_a_qualification_review_takes_no_unit_disposition(world) -> None:
    loaded = world.qualification_failed()
    raw = (loaded.qdir / q.MANIFEST_NAME).read_bytes()
    r = invoke(
        "campaign", "review", "--manifest", "qualification", "--stop",
        str(max(loaded.state.unresolved)), "--disposition", "resume", "--note", "n",
        "--unit-disposition", "leave_missing",
    )  # fmt: skip
    assert r.exit_code == 12 and (loaded.qdir / q.MANIFEST_NAME).read_bytes() == raw
    r = invoke(
        "campaign", "review", "--manifest", "qualification", "--stop",
        str(max(loaded.state.unresolved)), "--disposition", "resume", "--note", "n",
    )  # fmt: skip
    assert r.exit_code == 0, r.output
    assert not q.read(loaded.qdir).state.unresolved


# --- F-02 (Repair 1): the result class says whether this qualify had acted -------------------
# REFUSED (12) is documented as "refused before any effect of this command". Once the
# pre-qualification refresh has run (its rebuild lifecycle may have changed the cluster) and C1-C4
# may have retained evidence, a stop is OPERATOR (14): investigate, then qualify again. Each case
# checks the code, the reason, the physical-operation count (refresh calls), the qualification
# state and that no qualification attempt was reserved by the failing run.


def _refreshes(steps) -> int:
    return steps.events.count("refresh")


def test_qf1_a_refusal_before_any_effect_stays_refused_and_nothing_ran(steps) -> None:
    steps.refresh_raises = RefreshRefused("the freeze is unreadable")  # raised before rebuild()
    out = qualify(steps)
    assert out.code is C.Code.REFUSED and "the freeze is unreadable" in out.lines[0]
    assert C.AFTER_EFFECT not in out.lines and steps.loaded is None
    from safeops.experiment.campaign.oplock import LockError

    steps.events.clear()
    steps.refresh_raises = LockError("another campaign operation holds the lock")
    assert qualify(steps).code is C.Code.REFUSED and _refreshes(steps) == 1


def test_qf2_refresh_verified_then_the_preflight_fails_is_after_effect(steps) -> None:
    steps.preflight = _Preflight("stop", "rbac row missing")
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR and out.code is not C.Code.REFUSED
    assert out.lines[0] == "pre-qualification refresh: verified"
    assert "rbac row missing" in out.lines[1] and out.lines[-1] == C.AFTER_EFFECT
    assert "not 'nothing written'" in C.AFTER_EFFECT
    assert _refreshes(steps) == 1 and steps.loaded is None  # no qualification, no attempt


def test_qf3_c1_retained_evidence_then_a_refusal_is_after_effect(steps) -> None:
    steps.harness_raises = M11CRefused("C2: another family run holds the lock")
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR and out.lines[-1] == C.AFTER_EFFECT
    assert steps.events == ["refresh", "harness", "preflight", "C1"]
    assert "C1-C4 requalification refused" in out.lines[-2] and steps.loaded is None


def test_qf4_a_restart_after_a_partial_run_refreshes_and_qualifies_again(steps) -> None:
    steps.harness_raises = M11CRefused("interrupted")
    assert qualify(steps).code is C.Code.OPERATOR and steps.loaded is None
    steps.harness_raises = None
    steps.events.clear()
    out = qualify(steps)  # D-3: a new attempt is preceded by a refresh and C1-C4 again
    assert out.code is C.Code.OK and steps.events == FULL and _refreshes(steps) == 1
    assert steps.loaded.state.started == 1  # exactly one attempt, made by the second run


def test_qf5_a_cluster_refusal_is_cluster_never_success_or_nothing_written(steps) -> None:
    from safeops.cluster import CredentialError

    steps.harness_raises = CredentialError("reader credential expired")
    out = qualify(steps)
    assert out.code is C.Code.CLUSTER and "reader credential expired" in out.lines[0]
    assert steps.loaded is None and _refreshes(steps) == 1


def test_qf6_an_integrity_refusal_after_the_refresh_is_integrity(steps) -> None:
    from safeops.experiment.campaign.manifest import ManifestError

    steps.harness_raises = ManifestError("contradictory retained evidence")
    out = qualify(steps)
    assert out.code is C.Code.INTEGRITY and steps.loaded is None and _refreshes(steps) == 1


def test_qf6b_a_qualification_refused_after_c1_to_c4_is_after_effect(steps, monkeypatch) -> None:
    def refused_open(self):
        raise q.QualificationRefused("admission refused for this offline case")

    original = steps.service

    def service(families, replay):
        svc = original(families, replay)
        type(svc).open = refused_open
        return svc

    monkeypatch.setattr(steps, "service", service)
    out = qualify(steps)
    assert out.code is C.Code.OPERATOR and "QualificationRefused" in out.lines[-2]
    assert steps.events == FULL[:-2] and steps.loaded is None


def test_qf7_a_successful_qualification_is_ok(steps) -> None:
    out = qualify(steps)
    assert out.code is C.Code.OK and C.AFTER_EFFECT not in out.lines
    assert steps.loaded.state.closed["basis"] == "succeeded" and _refreshes(steps) == 1


def test_qf8_repeating_qualify_after_a_failed_attempt_reports_its_stop_and_does_nothing(
    steps,
) -> None:
    steps.attempt_ok = False
    assert qualify(steps).code is C.Code.STOP
    started = steps.loaded.state.started
    steps.events.clear()
    out = qualify(steps)
    assert out.code is C.Code.STOP and steps.events == ["recover"]  # no refresh, no attempt
    assert steps.loaded.state.started == started
