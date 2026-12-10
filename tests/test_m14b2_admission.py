"""M14B-2: the admission control plane (0047 §9, §12, §16; A3, A7-A9; A15-A18).

Every test fabricates a checkout, a freeze and a final-campaign manifest under tmp_path, and
supplies evidence as a later piece would. Nothing contacts a provider, a cluster or Docker.
Frozen values are literals: $0.25, $1.00, $50.00, $60.00 and 24 hours."""

from __future__ import annotations

import hashlib
import inspect
import json
import shutil
from datetime import timedelta
from decimal import Decimal

import pytest
from m14b2_fakes import (
    D1,
    D2,
    IMAGES,
    NOW,
    PROVIDER_ID,
    AnchoredLog,
    World,
    capacity_proof,
    credentials,
    stamp,
)

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign.evidence import observe_files, read_capacity_proofs
from safeops.experiment.campaign.manifest import ManifestError, StopReason, parse_manifest
from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import Action, Stage, load

C5, C6 = StopReason.ADMISSION_OR_BUDGET, StopReason.FREEZE_OR_PROVENANCE_MISMATCH
H24 = timedelta(hours=24)
NOQ = frozenset()
_DEFAULT = object()


class Flow:
    """A World plus its final-campaign log, admitted through the real `admit`."""

    def __init__(self, tmp_path) -> None:
        self.w = World(tmp_path)
        self.log = AnchoredLog(self.w.anchor)

    def state(self):
        return self.log.state()

    def decide(self, *, evidence=_DEFAULT, proofs=_DEFAULT, now=NOW, role=None, reserve=True):
        rid = self.log.reserve(role=role) if reserve else self.state().pending().reservation_id
        return ad.evaluate_campaign_admission(
            self.state(),
            rid,
            campaign_dir=self.w.campaign,
            evidence=self.w.evidence() if evidence is _DEFAULT else evidence,
            capacity_proofs=(self.w.proof,) if proofs is _DEFAULT else proofs,
            now=now,
        )

    def admit(self, *, evidence=None, proofs=None, now=NOW, role=None, rid=None):
        rid = rid or self.log.reserve(role=role)
        old = self.log.write(self.w.manifest)
        result = ad.admit(
            self.w.manifest,
            old,
            rid,
            campaign_dir=self.w.campaign,
            evidence=self.w.evidence() if evidence is None else evidence,
            capacity_proofs=(self.w.proof,) if proofs is None else proofs,
            now=now,
            qualification_run_ids=NOQ,
        )
        self.log.events = list(parse_manifest(result.raw))
        return rid, result.decision

    def run(self, outcome="complete", cost="0.05", **kw):
        """Admit, start and finish the next attempt, then account it."""
        rid, decision = self.admit(**kw)
        assert decision.accepted, decision.detail()
        self.log.start(rid)
        getattr(self.log, outcome)(rid)
        if cost is not None:
            self.log.accounted(rid, "reconciled", cost)
        return rid


def checks(decision) -> list[str]:
    return [f.check.value for f in decision.failures]


@pytest.fixture
def f(tmp_path) -> Flow:
    return Flow(tmp_path)


# --- acceptance -----------------------------------------------------------------------------


def test_a_fully_consistent_phase_a_admission_is_accepted(f) -> None:
    d = f.decide()
    assert d.accepted and d.failures == () and d.refusal_code is None
    assert d.reservation_usd == Decimal("0.25") and d.role is ad.AdmissionRole.PHASE_A
    assert d.observed_freeze_sha256 == d.anchor == f.w.anchor
    assert d.credential_rule is ad.CredentialRule.FIRST_PHASE_A
    assert d.ledger.spent == Decimal("0") and d.ledger.cap == Decimal("50.00")


def test_a_successful_admission_is_not_an_attempt_start(f, tmp_path) -> None:
    rid, d = f.admit()
    assert d.accepted
    s = load(f.w.manifest.read_bytes(), qualification_run_ids=NOQ)  # reload from bytes
    r = s.reservations[rid]
    assert r.stage is Stage.ADMISSION_ACCEPTED and s.pending() is r
    c = s.counts[Role.PHASE_A]
    assert (c.attempts, c.discarded_attempts, c.canonical, c.refused_reservations) == (0, 0, 0, 0)
    assert not s.canonical and not c.by_cause and r.outcome is None
    assert s.phase_a_attempt_started is False  # the 24-hour rule is still in force
    assert s.rebuild_necessity_count == 0 and s.uncounted_rebuilds == []
    assert not s.stopped()


def test_admission_takes_no_caller_supplied_freeze_hash() -> None:
    for fn in (ad.evaluate_campaign_admission, ad.admit, ad.evaluate_qualification_admission):
        params = set(inspect.signature(fn).parameters)
        assert not {p for p in params if "sha" in p or "hash" in p}
        assert "qualification_anchor" not in params or fn is ad.evaluate_qualification_admission


# --- the freeze anchor (A18.2) ----------------------------------------------------------------


def _freeze_path(f):
    return f.w.campaign / "freeze.json"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda raw: raw[:10] + bytes([raw[10] ^ 1]) + raw[11:],  # one altered byte
        lambda raw: raw.replace(b",", b", ", 1),  # valid JSON, changed whitespace
        lambda raw: json.dumps(json.loads(raw), indent=2, sort_keys=True).encode() + b"\n",
        lambda raw: raw[: len(raw) // 2],  # truncated
        lambda raw: raw + b" ",
    ],
)
def test_any_byte_difference_from_the_anchor_is_condition_6(f, tamper) -> None:
    path = _freeze_path(f)
    path.write_bytes(tamper(f.w.freeze_raw))
    d = f.decide()
    assert checks(d) == ["freeze_identity"] or checks(d)[0] == "freeze_identity"
    assert d.reasons == (C6,) and d.refusal_code.value == "c6-freeze-or-provenance"
    assert d.observed_freeze_sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert d.observed_freeze_sha256 != f.w.anchor


def test_a_different_valid_freeze_is_condition_6(f, tmp_path) -> None:
    other = World(tmp_path / "other", commit="2" * 40)
    _freeze_path(f).write_bytes(other.freeze_raw)  # a valid freeze, the wrong one
    d = f.decide()
    assert checks(d) == ["freeze_identity"] and d.reasons == (C6,)


def test_a_missing_freeze_is_condition_6(f) -> None:
    _freeze_path(f).unlink()
    d = f.decide()
    assert checks(d) == ["freeze_identity"] and d.observed_freeze_sha256 is None
    assert d.failures[0].reason is ad.Reason.FREEZE_UNAVAILABLE


def test_a_symlink_to_the_right_bytes_is_still_refused(f, tmp_path) -> None:
    target = tmp_path / "copy.json"
    target.write_bytes(f.w.freeze_raw)
    _freeze_path(f).unlink()
    _freeze_path(f).symlink_to(target)
    d = f.decide()
    assert checks(d) == ["freeze_identity"]
    assert d.failures[0].reason is ad.Reason.FREEZE_UNAVAILABLE


def test_a_directory_in_place_of_the_freeze_is_refused(f) -> None:
    _freeze_path(f).unlink()
    _freeze_path(f).mkdir()
    assert checks(f.decide()) == ["freeze_identity"]


def test_replacement_after_an_accepted_admission_is_caught_by_the_next(f) -> None:
    f.run()
    _freeze_path(f).write_bytes(f.w.freeze_raw.replace(b"v1.37.0", b"v1.37.1"))
    rid, d = f.admit()
    assert not d.accepted and checks(d) == ["freeze_identity"]
    s = f.state()
    assert s.reservations[rid].stage is Stage.ADMISSION_REFUSED
    assert s.unresolved_stops[-1].reasons == (C6,) and s.unresolved_stops[-1].trigger_seq == (
        s.reservations[rid].seq + 1
    )


def test_anchored_bytes_that_are_not_a_valid_freeze_are_condition_6(tmp_path) -> None:
    w = World(tmp_path)
    bad = w.freeze_raw.replace(b'"tree_clean":true', b'"tree_clean":false')
    (w.campaign / "freeze.json").write_bytes(bad)
    log = AnchoredLog(hashlib.sha256(bad).hexdigest())  # an anchor to invalid content
    rid = log.reserve()
    d = ad.evaluate_campaign_admission(
        log.state(),
        rid,
        campaign_dir=w.campaign,
        evidence=w.evidence(),
        capacity_proofs=(w.proof,),
        now=NOW,
    )
    assert checks(d) == ["freeze_identity"] and d.failures[0].reason is ad.Reason.FREEZE_INVALID


def test_an_unanchored_historical_manifest_is_never_admitted(tmp_path) -> None:
    from m14b1_fakes import Log

    w = World(tmp_path)
    log = Log()
    rid = log.reserve()
    with pytest.raises(ad.AdmissionError, match="no freeze anchor"):
        ad.evaluate_campaign_admission(
            log.state(),
            rid,
            campaign_dir=w.campaign,
            evidence=w.evidence(),
            capacity_proofs=(w.proof,),
            now=NOW,
        )


def test_owner_ruling_a_missing_anchor_hard_fails_admit_and_records_nothing(tmp_path) -> None:
    """Owner ruling (M14B-2 repair 1): a manifest whose campaign_opened lacks freeze_sha256 is
    not a valid B2 campaign manifest. The actual `admit()` hard-fails and appends nothing: no
    refusal, no reservation, no attempt, no discard and no STOP. No resume could cure it."""
    from m14b1_fakes import Log

    w = World(tmp_path)
    log = Log()
    assert "freeze_sha256" not in log.events[0]
    rid = log.reserve()
    old = log.raw()
    w.manifest.write_bytes(old)
    before = load(old, qualification_run_ids=NOQ)
    with pytest.raises(ad.AdmissionError, match="no freeze anchor"):
        ad.admit(
            w.manifest,
            old,
            rid,
            campaign_dir=w.campaign,
            evidence=w.evidence(),
            capacity_proofs=(w.proof,),
            now=NOW,
            qualification_run_ids=NOQ,
        )
    assert w.manifest.read_bytes() == old  # zero events appended
    after = load(w.manifest.read_bytes(), qualification_run_ids=NOQ)
    assert len(parse_manifest(w.manifest.read_bytes())) == len(parse_manifest(old))
    assert not after.anchored and after.required_stop is None and not after.stopped()
    assert tuple(after.unresolved_stops) == tuple(before.unresolved_stops) == ()
    assert list(after.reservations) == list(before.reservations) == [rid]  # zero reservation
    assert after.reservations[rid].stage is Stage.RESERVED
    for role in (Role.PHASE_A, Role.DO_NOTHING):
        c = after.counts[role]
        assert (c.attempts, c.discarded_attempts, c.canonical, c.refused_reservations) == (
            0,
            0,
            0,
            0,
        )
    kinds = {e["kind"] for e in parse_manifest(w.manifest.read_bytes())}
    assert kinds == {"campaign_opened", "attempt_reserved"}  # no refusal, no STOP


def test_owner_ruling_an_anchored_freeze_mismatch_is_condition_6_with_its_stop(f) -> None:
    """The separate case: a valid anchored B2 manifest whose actual freeze.json hash differs is
    condition 6, recorded as a refusal and its required freeze_or_provenance_mismatch STOP."""
    _freeze_path(f).write_bytes(f.w.freeze_raw.replace(b"v1.37.0", b"v1.37.9"))
    rid, d = f.admit()
    assert not d.accepted and d.reasons == (C6,)
    assert [(x.check, x.reason) for x in d.failures] == [
        (ad.Check.FREEZE, ad.Reason.FREEZE_HASH_MISMATCH)
    ]
    events = parse_manifest(f.w.manifest.read_bytes())
    refused, stopped = events[-2], events[-1]
    assert refused["kind"] == "admission_refused" and refused["check"] == "c6-freeze-or-provenance"
    assert stopped["kind"] == "campaign_stopped" and stopped["trigger_seq"] == refused["seq"]
    assert stopped["reasons"] == ["freeze_or_provenance_mismatch"]
    s = f.state()
    assert s.stopped() and s.counts[Role.PHASE_A].attempts == 0


def test_admission_never_writes_the_freeze(f) -> None:
    before = _freeze_path(f).read_bytes()
    f.run()
    f.admit(evidence=f.w.evidence(hours_left=1))
    assert _freeze_path(f).read_bytes() == before


# --- provenance: condition 6 ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("override", "check"),
    [
        ({"source": {"commit": "2" * 40, "tree_clean": True}}, "source"),
        ({"source": {"commit": "1" * 40, "tree_clean": False}}, "source"),
        ({"source": {"commit": "1" * 39, "tree_clean": True}}, "source"),
        ({"source": {"commit": "1" * 40}}, "source"),
        ({"source": {"commit": "1" * 40, "tree_clean": "yes"}}, "source"),
        (
            {
                "platform": {
                    "kubernetes_version": "v1.37.1",
                    "kind_version": "v0.33.0",
                    "chaos_mesh_version": "2.8.8",
                }
            },
            "platform",
        ),
        ({"platform": {"kind_version": "v0.33.0", "chaos_mesh_version": "2.8.8"}}, "platform"),
        ({"provider": {"name": "anthropic", "identity": "another-key"}}, "provider_identity"),
        ({"provider": None}, "provider_identity"),
        ({"provider": {"name": "openai", "identity": PROVIDER_ID}}, "provider_identity"),
    ],
)
def test_each_provenance_mismatch_is_condition_6_only(f, override, check) -> None:
    d = f.decide(evidence=f.w.evidence(**override))
    assert checks(d) == [check]
    assert d.reasons == (C6,) and d.refusal_code.value == "c6-freeze-or-provenance"


def test_surface_differences_are_condition_6(f) -> None:
    ev = f.w.evidence()
    ev["surface"]["docs/safeops-design.md"] = "0" * 64
    del ev["surface"]["config/pricing.yaml"]
    ev["surface"]["README.md"] = "0" * 64
    d = f.decide(evidence=ev)
    assert checks(d) == ["surface"] * 3 and d.reasons == (C6,)
    got = {(x.reason, x.item) for x in d.failures}
    assert got == {
        (ad.Reason.SURFACE_HASH_MISMATCH, "docs/safeops-design.md"),  # frozen paths are named
        (ad.Reason.SURFACE_EVIDENCE_MISSING, "config/pricing.yaml"),
        (ad.Reason.SURFACE_PATH_NOT_FROZEN, None),  # a supplied extra path is never named
    }
    assert "README.md" not in d.detail()


def test_a_campaign_whose_opening_disagrees_with_the_freeze_is_condition_6(tmp_path) -> None:
    w = World(tmp_path)
    log = AnchoredLog(w.anchor, commit="2" * 40)  # opened with another commit
    rid = log.reserve()
    d = ad.evaluate_campaign_admission(
        log.state(),
        rid,
        campaign_dir=w.campaign,
        evidence=w.evidence(),
        capacity_proofs=(w.proof,),
        now=NOW,
    )
    assert checks(d) == ["schedule_unit"] and d.reasons == (C6,)


def test_the_schedule_unit_check_compares_with_the_frozen_schedule(f, monkeypatch) -> None:
    rid = f.log.reserve()
    state = f.state()
    state.reservations[rid].unit = ("bad-image-tag", 0, 4)  # what B1 itself would refuse
    d = ad.evaluate_campaign_admission(
        state,
        rid,
        campaign_dir=f.w.campaign,
        evidence=f.w.evidence(),
        capacity_proofs=(f.w.proof,),
        now=NOW,
    )
    assert checks(d) == ["schedule_unit"] and d.reasons == (C6,)


# --- image identity (A7): condition 6 ---------------------------------------------------------


def test_exact_image_digests_are_accepted(f) -> None:
    assert f.decide(evidence=f.w.evidence(images=dict(IMAGES))).accepted


@pytest.mark.parametrize(
    "images",
    [
        {**IMAGES, "docker.io/library/postgres:16-alpine": D2},  # same tag, other digest
        {k: v for k, v in IMAGES.items() if "pause" not in k},  # a locked image missing
        {**IMAGES, "docker.io/library/redis:7": D1},  # an image the lock lacks
        {**IMAGES, "docker.io/library/postgres:16-alpine": "16-alpine"},  # a tag alone
        {**IMAGES, "docker.io/library/postgres:16-alpine": "sha256:" + "z" * 64},  # malformed
        {**IMAGES, "docker.io/library/postgres:16-alpine": None},  # missing digest
        {**IMAGES, "postgres:16-alpine": D1},  # a second spelling: contradictory
        {},
        ["docker.io/library/postgres:16-alpine"],
    ],
)
def test_image_mismatches_are_condition_6(f, images) -> None:
    d = f.decide(evidence=f.w.evidence(images=images))
    assert checks(d) == ["images"] and d.reasons == (C6,)


def test_an_on_disk_lock_that_is_not_the_freezes_is_condition_6(f) -> None:
    lock = {**IMAGES, "registry.k8s.io/pause:3.10": D1}
    d = f.decide(evidence=f.w.evidence(image_lock=lock))
    assert checks(d) == ["image_lock"] and d.reasons == (C6,)


# --- topology / configuration: condition 6 ----------------------------------------------------


def test_bound_configuration_matching_the_freeze_is_accepted(f) -> None:
    config = observe_files(f.w.root, fz.FROZEN_CONFIG_PATHS)
    assert f.decide(evidence=f.w.evidence(config=config)).accepted


@pytest.mark.parametrize(
    "edit",
    [
        lambda c: c.update({"config/topology.yaml": "0" * 64}),  # mismatch
        lambda c: c.pop("config/desired_state.yaml"),  # required field missing
        lambda c: c.update({"config/workload.yaml": "sha256:" + "0" * 64}),  # malformed identity
        lambda c: c.update({"config/extra.yaml": "0" * 64}),  # an unfrozen extra field
    ],
)
def test_configuration_failures_are_condition_6(f, edit) -> None:
    config = observe_files(f.w.root, fz.FROZEN_CONFIG_PATHS)
    edit(config)
    d = f.decide(evidence=f.w.evidence(config=config))
    assert checks(d) == ["config"] and d.reasons == (C6,)


def test_irrelevant_unfrozen_differences_change_nothing(f, tmp_path) -> None:
    (f.w.root / "README.md").write_text("changed\n")  # an unfrozen file
    (f.w.root / ".safeops").mkdir()
    (f.w.root / ".safeops" / "images.json").write_text("{}")  # host-local state
    moved = tmp_path / "somewhere" / "else"
    shutil.copytree(f.w.root, moved)  # another absolute checkout location
    for i, root in enumerate((f.w.root, moved)):
        config = observe_files(root, fz.FROZEN_CONFIG_PATHS)
        surface = observe_files(root, tuple(f.w.surface))
        assert surface == f.w.surface
        ev = f.w.evidence(config=config, surface=surface)
        assert f.decide(evidence=ev, reserve=i == 0).accepted


def test_observing_files_never_follows_a_symlink(f) -> None:
    target = f.w.root / "config" / "topology.yaml"
    real = f.w.root / "real-topology.yaml"
    target.rename(real)
    target.symlink_to(real)
    assert "config/topology.yaml" not in observe_files(f.w.root, fz.FROZEN_CONFIG_PATHS)
    (f.w.root / "config").rename(f.w.root / "cfg")
    (f.w.root / "config").symlink_to(f.w.root / "cfg")
    assert observe_files(f.w.root, fz.FROZEN_CONFIG_PATHS) == {}


# --- cluster credentials (A8, A18.3): condition 6 ---------------------------------------------


def _creds_expiring(at):
    return [
        {"name": n, "issued_at": stamp(at - timedelta(days=7)), "expires_at": stamp(at)}
        for n in ("harness", "reader", "executor")
    ]


def _with_creds(f, creds):
    return f.w.evidence(cluster_credentials=creds)


def test_before_the_first_phase_a_attempt_23h59m59s_is_refused(f) -> None:
    d = f.decide(evidence=_with_creds(f, _creds_expiring(NOW + H24 - timedelta(seconds=1))))
    assert checks(d) == ["cluster_credentials"] * 3
    assert d.reasons == (C6,) and d.refusal_code.value == "c6-freeze-or-provenance"


def test_before_the_first_phase_a_attempt_exactly_24h_is_accepted(f) -> None:
    assert f.decide(evidence=_with_creds(f, _creds_expiring(NOW + H24))).accepted


def test_before_the_first_phase_a_attempt_24h_plus_epsilon_is_accepted(f) -> None:
    eps = timedelta(microseconds=1)
    assert f.decide(evidence=_with_creds(f, _creds_expiring(NOW + H24 + eps))).accepted


def test_one_short_credential_is_enough_to_refuse(f) -> None:
    creds = _creds_expiring(NOW + H24 * 3)
    creds[1]["expires_at"] = stamp(NOW + timedelta(hours=20))
    d = f.decide(evidence=_with_creds(f, creds))
    assert checks(d) == ["cluster_credentials"]
    assert (d.failures[0].reason, d.failures[0].item) == (
        ad.Reason.CREDENTIAL_UNDER_24_HOURS,
        "reader",
    )


def test_a_successful_admission_without_a_start_keeps_the_24h_rule(f) -> None:
    rid, d = f.admit(evidence=_with_creds(f, _creds_expiring(NOW + H24 * 2)))
    assert d.accepted and d.credential_rule is ad.CredentialRule.FIRST_PHASE_A
    f.log.abandon(rid)  # no attempt_started is ever retained for it
    later = NOW + timedelta(hours=28)  # 20 hours left now
    rid2, d2 = f.admit(evidence=_with_creds(f, _creds_expiring(NOW + H24 * 2)), now=later)
    assert not d2.accepted and checks(d2) == ["cluster_credentials"] * 3
    assert d2.credential_rule is ad.CredentialRule.FIRST_PHASE_A and d2.reasons == (C6,)
    assert f.state().counts[Role.PHASE_A].attempts == 0


def test_after_the_first_retained_start_a_valid_credential_below_24h_is_accepted(f) -> None:
    f.run()  # the first Phase-A attempt_started is retained
    assert f.state().phase_a_attempt_started
    d = f.decide(evidence=_with_creds(f, _creds_expiring(NOW + timedelta(hours=12))))
    assert d.accepted and d.credential_rule is ad.CredentialRule.VALID_UNEXPIRED


def test_after_the_first_start_an_expired_credential_is_refused(f) -> None:
    f.run()
    for at in (NOW, NOW - timedelta(seconds=1), NOW - timedelta(days=1)):
        trial = Flow.__new__(Flow)
        trial.w, trial.log = f.w, AnchoredLog(f.w.anchor)
        trial.log.events, trial.log.n = list(f.log.events), f.log.n
        d = trial.decide(evidence=_with_creds(f, _creds_expiring(at)))
        assert checks(d) == ["cluster_credentials"] * 3 and d.reasons == (C6,)
        assert all(x.reason is ad.Reason.CREDENTIAL_EXPIRED for x in d.failures)


@pytest.mark.parametrize(
    "edit",
    [
        lambda c: c[0].update(expires_at="2027-01-20T00:00:00"),  # naive
        lambda c: c[0].update(expires_at="2027-01-20T00:00:00+00:00"),  # offset form
        lambda c: c[0].update(expires_at="2027-02-30T00:00:00Z"),  # not a real time
        lambda c: c[0].update(expires_at=1800000000),  # epoch number
        lambda c: c[0].update(expires_at="not a time"),
        lambda c: c[0].update(issued_at=c[0]["expires_at"]),  # contradictory lifetime
        lambda c: c.append(dict(c[0], expires_at="2027-01-30T00:00:00Z")),  # contradictory dup
        lambda c: c.pop(),  # executor missing
        lambda c: c[0].update(name="admin"),
        lambda c: c[0].update(token="x"),  # credential contents are never evidence
        lambda c: c[0].update(issued_at=stamp(NOW + timedelta(hours=1))),  # not yet issued
        lambda c: c.clear(),
    ],
)
def test_malformed_or_contradictory_credential_evidence_is_condition_6(f, edit) -> None:
    creds = credentials()
    edit(creds)
    d = f.decide(evidence=_with_creds(f, creds))
    assert set(checks(d)) == {"cluster_credentials"} and d.reasons == (C6,)


def test_a_credential_failure_is_never_condition_5(f) -> None:
    d = f.decide(evidence=_with_creds(f, _creds_expiring(NOW)))
    assert C5 not in d.reasons and d.refusal_code.value == "c6-freeze-or-provenance"


# --- do-nothing (A18.3) -----------------------------------------------------------------------


def _phase_a_done(f) -> None:
    for _ in range(250):
        rid = f.log.reserve()
        f.log.admit(rid)
        f.log.start(rid)
        f.log.complete(rid)
        f.log.accounted(rid, "reconciled", "0.19")  # $47.50 spent in all


def test_do_nothing_checks_cluster_credentials_as_condition_6(f) -> None:
    _phase_a_done(f)
    d = f.decide(role=Role.DO_NOTHING, evidence=_with_creds(f, _creds_expiring(NOW)))
    assert d.role is ad.AdmissionRole.DO_NOTHING and checks(d) == ["cluster_credentials"] * 3
    assert d.reasons == (C6,) and d.refusal_code.value == "c6-freeze-or-provenance"


def test_do_nothing_skips_provider_capacity_and_budget(f) -> None:
    _phase_a_done(f)
    ev = f.w.evidence(provider=None, cluster_credentials=_creds_expiring(NOW + timedelta(hours=1)))
    d = f.decide(role=Role.DO_NOTHING, evidence=ev, proofs=())  # no proof, no provider identity
    assert d.accepted and d.ledger is None and d.reservation_usd is None
    assert d.credential_rule is ad.CredentialRule.VALID_UNEXPIRED  # no 24 hours for do-nothing


def test_do_nothing_still_runs_every_other_section_9_check(f) -> None:
    _phase_a_done(f)
    ev = f.w.evidence(provider=None, source={"commit": "2" * 40, "tree_clean": True})
    d = f.decide(role=Role.DO_NOTHING, evidence=ev, proofs=())
    assert checks(d) == ["source"] and d.reasons == (C6,)


def test_a_do_nothing_refusal_is_recorded_with_condition_6(f) -> None:
    _phase_a_done(f)
    rid, d = f.admit(role=Role.DO_NOTHING, evidence=_with_creds(f, _creds_expiring(NOW)), proofs=())
    s = f.state()
    assert s.unresolved_stops[-1].reasons == (C6,) and s.counts[Role.DO_NOTHING].attempts == 0


# --- provider identity and the retained capacity proof (A9, A18.1) ----------------------------


@pytest.mark.parametrize(
    ("amount", "ok"),
    [("59.99", False), ("60", True), ("60.00", True), ("60.01", True), ("75", True)],
)
def test_the_capacity_proof_boundary_is_60(f, amount, ok) -> None:
    d = f.decide(proofs=(capacity_proof(amount=amount),))
    assert d.accepted is ok
    if not ok:
        assert checks(d) == ["provider_capacity"] and d.reasons == (C5,)
        assert d.refusal_code.value == "c5-admission-or-budget"


def _raw_proof(**change) -> bytes:
    doc = json.loads(capacity_proof())
    doc.update(change)
    return fz.canonical_bytes(doc)


@pytest.mark.parametrize(
    "proofs",
    [
        (),  # missing
        (capacity_proof(identity="another-key"),),  # another identity
        (_raw_proof(capacity_usd="-60"),),  # negative
        (_raw_proof(capacity_usd="60.0.0"),),  # malformed
        (_raw_proof(capacity_usd=60),),  # a number, not a decimal string
        (_raw_proof(capacity_usd="NaN"),),
        (_raw_proof(capacity_usd="Infinity"),),
        (_raw_proof(format_version=2),),
        (_raw_proof(remaining_headroom_usd="60"),),  # an unsupported extra field
        (_raw_proof(established_at="2027-01-09T00:00:00"),),  # naive
        (capacity_proof(at=stamp(NOW + timedelta(seconds=1))),),  # dated after the admission
        (capacity_proof(), capacity_proof()),  # duplicate
        (capacity_proof(), capacity_proof(amount="70")),  # conflicting
        (b"{}\n",),
        (b"",),
    ],
)
def test_capacity_failures_are_condition_5(f, proofs) -> None:
    d = f.decide(proofs=proofs)
    assert set(checks(d)) == {"provider_capacity"} and d.reasons == (C5,)


def test_capacity_is_the_retained_proof_not_remaining_headroom(f) -> None:
    """$60 proven once; $49.75 later spent: remaining headroom is irrelevant (A18.1)."""
    for _ in range(199):
        f.run(cost="0.25")
    f.run(cost="0.00")
    assert f.state().counts[Role.PHASE_A].attempts == 200
    d = f.decide(proofs=(capacity_proof(amount="60.00"),))
    assert d.accepted and d.ledger.spent == Decimal("49.75")


def test_capacity_failure_is_never_condition_6_and_identity_is_never_condition_5(f) -> None:
    d = f.decide(proofs=())
    assert d.reasons == (C5,)
    d = f.decide(
        evidence=f.w.evidence(provider={"name": "anthropic", "identity": "other"}), reserve=False
    )
    assert d.reasons == (C6,)
    d = f.decide(
        evidence=f.w.evidence(provider={"name": "anthropic", "identity": "other"}),
        proofs=(),
        reserve=False,
    )
    assert d.reasons == (C5, C6) and d.refusal_code.value == "c5-c6-both"


def test_the_retained_proof_file_is_read_as_bytes_and_never_through_a_symlink(f, tmp_path):
    assert read_capacity_proofs(f.w.campaign) == ()
    (f.w.campaign / "provider-capacity.json").write_bytes(capacity_proof())
    assert read_capacity_proofs(f.w.campaign) == (capacity_proof(),)
    (f.w.campaign / "provider-capacity.json").unlink()
    (tmp_path / "p.json").write_bytes(capacity_proof())
    (f.w.campaign / "provider-capacity.json").symlink_to(tmp_path / "p.json")
    with pytest.raises(ValueError, match="symlink"):
        read_capacity_proofs(f.w.campaign)


# --- ledgers and budgets (§12) ----------------------------------------------------------------


def test_the_phase_a_cap_admits_exactly_up_to_50(f) -> None:
    for _ in range(199):
        f.run(cost="0.25")
    f.run(cost="0.00")  # $49.75 reconciled
    assert f.decide().accepted
    f.log.events.pop()  # drop that reservation; one more cent spent instead
    f.log.n -= 1
    f.run(cost="0.01")  # $49.76
    d = f.decide()
    assert checks(d) == ["budget"] and d.reasons == (C5,)
    assert d.ledger.spent == Decimal("49.76")
    assert (d.failures[0].reason, d.failures[0].expected) == (ad.Reason.BUDGET_EXCEEDED, "50.00")
    assert "[budget] budget_exceeded expected=50.00" in d.detail()


@pytest.mark.parametrize(
    ("accounting", "cost", "fragment"),
    [
        (None, None, "attempt_unaccounted"),
        ("unreconciled", None, "attempt_unreconciled"),
        ("unreconciled", "0.10", "attempt_unreconciled"),
        ("unresolved", None, "attempt_unresolved_cap_exhausted"),
    ],
)
def test_an_unreconciled_ledger_refuses_with_condition_5(f, accounting, cost, fragment) -> None:
    rid = f.run(cost=None)
    if accounting is not None:
        f.log.accounted(rid, accounting, cost)
    d = f.decide()
    assert checks(d) == ["ledger"] and d.reasons == (C5,) and fragment in d.detail()


def test_refused_and_abandoned_reservations_spend_nothing(f) -> None:
    rid, d = f.admit(proofs=())  # refused: no capacity proof
    stop = f.state().unresolved_stops[0].seq
    f.log.review(stop, "resume")
    rid2, d2 = f.admit()
    f.log.abandon(rid2)
    d3 = f.decide()
    assert d3.accepted and d3.ledger.spent == Decimal("0") and d3.ledger.problems == ()


def test_the_phase_a_budget_never_resets_across_restart_or_resume(f) -> None:
    for _ in range(199):
        f.run(cost="0.25")
    f.run(cost="0.01")  # $49.76
    rid, d = f.admit()
    assert checks(d) == ["budget"]
    stop = f.state().unresolved_stops[0].seq
    f.log.review(stop, "resume")
    raw = f.log.raw()
    s = load(raw, qualification_run_ids=NOQ)  # a restart: state only from the bytes
    assert ad.phase_a_ledger(s).spent == Decimal("49.76")
    rid, d = f.admit()
    assert checks(d) == ["budget"]  # evaluated afresh, still refused


def test_a_campaign_reservation_never_carries_the_qualification_role(f) -> None:
    f.log.reserve()
    f.log.events[-1]["role"] = "qualification"
    with pytest.raises(ManifestError):
        f.log.raw() and parse_manifest(f.log.raw())
    with pytest.raises(ValueError):
        ad.AdmissionRole("phase-a")


# --- reservation semantics --------------------------------------------------------------------


def test_an_accepted_reservation_is_never_admitted_again(f) -> None:
    rid, d = f.admit()
    with pytest.raises(ad.AdmissionError, match="only a fresh reservation"):
        f.decide(reserve=False)
    f.log.abandon(rid)  # a stale acceptance is abandoned (A3: not an attempt) ...
    rid2, d2 = f.admit()  # ... and a new reservation is evaluated from scratch
    assert d2.accepted and rid2 != rid
    assert f.state().counts[Role.PHASE_A].abandoned_reservations == 1


def test_a_reservation_that_is_not_pending_is_never_admitted(f) -> None:
    f.log.reserve()
    s = f.state()
    for other in ("00000000-0000-4000-8000-000000000000", 7, None):
        with pytest.raises(ad.AdmissionError):
            ad.evaluate_campaign_admission(
                s,
                other,
                campaign_dir=f.w.campaign,
                evidence=f.w.evidence(),
                capacity_proofs=(f.w.proof,),
                now=NOW,
            )


@pytest.mark.parametrize("now", [NOW.replace(tzinfo=None), "2027-01-10T12:00:00Z", None, 0])
def test_a_naive_or_non_datetime_clock_is_refused(f, now) -> None:
    with pytest.raises(ad.AdmissionError):
        f.decide(now=now)


def test_nothing_is_admitted_while_a_stop_or_a_rebuild_obligation_blocks(f) -> None:
    f.admit(proofs=())  # refusal + its STOP
    s = f.state()
    with pytest.raises(ad.AdmissionError, match="STOP"):
        ad.evaluate_campaign_admission(
            s, "x", campaign_dir=f.w.campaign, evidence={}, capacity_proofs=(), now=NOW
        )
    f.log.review(s.unresolved_stops[0].seq, "resume")
    f.run(outcome="complete", cost="0.05")
    rid = f.log.events[-3]["reservation_id"]
    f.log.events[-2]["reset_verified"] = False  # its cleanup failed: a rebuild obligation
    f.log.events[-2] = dict(f.log.events[-2])
    s = f.state()
    assert s.obligation is not None and rid
    with pytest.raises(ad.AdmissionError, match="rebuild obligation"):
        ad.evaluate_campaign_admission(
            s, "x", campaign_dir=f.w.campaign, evidence={}, capacity_proofs=(), now=NOW
        )


# --- hostile evidence documents ---------------------------------------------------------------


@pytest.mark.parametrize(
    "evidence",
    [
        None,
        [],
        "evidence",
        {},
        {"format": "safeops-m14-admission-evidence", "format_version": 1},
    ],
)
def test_a_malformed_evidence_envelope_is_condition_6(f, evidence) -> None:
    d = f.decide(evidence=evidence)
    assert checks(d) == ["evidence"] and d.reasons == (C6,)


@pytest.mark.parametrize(
    "edit",
    [
        lambda e: e.update(format_version=2),
        lambda e: e.update(format_version="1"),
        lambda e: e.update(format="other"),
        lambda e: e.update(extra_scientific_field=1),
        lambda e: e.pop("config"),
    ],
)
def test_an_unsupported_evidence_envelope_is_condition_6(f, edit) -> None:
    ev = f.w.evidence()
    edit(ev)
    d = f.decide(evidence=ev)
    assert checks(d) == ["evidence"] and d.reasons == (C6,)


@pytest.mark.parametrize(
    ("section", "value", "check"),
    [
        ("source", {"commit": "1" * 40, "tree_clean": float("nan")}, "source"),
        ("surface", {"config/topology.yaml": float("inf")}, "surface"),
        ("surface", [], "surface"),
        ("images", {"docker.io/library/postgres:16-alpine": float("nan")}, "images"),
        ("platform", "v1.37.0", "platform"),
        ("cluster_credentials", {"harness": "x"}, "cluster_credentials"),
        ("provider", "anthropic", "provider_identity"),
    ],
)
def test_hostile_section_values_fail_only_their_own_check(f, section, value, check) -> None:
    d = f.decide(evidence=f.w.evidence(**{section: value}))
    assert set(checks(d)) == {check}


def test_the_decision_is_deterministic(f) -> None:
    ev = f.w.evidence(source={"commit": "2" * 40, "tree_clean": False}, images={})
    a = f.decide(evidence=ev, proofs=())
    b = f.decide(evidence=ev, proofs=(), reserve=False)
    assert a == b and a.detail() == b.detail()
    assert checks(a) == ["source", "source", "images", "provider_capacity"]
    assert len(a.detail()) <= 500


def test_a_long_diagnostic_is_bounded_for_the_stop_detail(f) -> None:
    ev = f.w.evidence(surface={f"x/{i:03}.txt": "0" * 64 for i in range(200)})
    rid, d = f.admit(evidence=ev)
    detail = f.state().unresolved_stops[0]
    assert not d.accepted and len(d.detail()) == 500 and d.detail().endswith("...")
    assert f.log.events[-1]["detail"] == d.detail() and detail.reasons == (C6,)


# --- qualification (decided here; recorded by M14B-3) -----------------------------------------

QA_ID = "0a000000-0000-4000-8000-000000000001"


def _qualify(w, **kw):
    args = {
        "attempt_id": QA_ID,
        "unit": ("bad-deployment-config", 0, 0),
        "qualification_anchor": w.anchor,
        "campaign_dir": w.campaign,
        "evidence": w.evidence(cluster_credentials=credentials(hours_left=1)),
        "capacity_proofs": (w.proof,),
        "ledger_entries": [],
        "now": NOW,
    }
    args.update(kw)
    return ad.evaluate_qualification_admission(**args)


def _entry(n: int, cost: str | None, accounting: str = "reconciled") -> dict:
    return {
        "attempt_id": f"0b000000-0000-4000-8000-00000000000{n}",
        "accounting": accounting,
        "cost_usd": cost,
    }


def test_a_qualification_admission_needs_only_valid_unexpired_credentials(tmp_path) -> None:
    w = World(tmp_path)
    d = _qualify(w)
    assert d.accepted and d.role is ad.AdmissionRole.QUALIFICATION
    assert d.credential_rule is ad.CredentialRule.VALID_UNEXPIRED
    assert d.ledger.cap == Decimal("1.00") and d.reservation_usd == Decimal("0.25")


def test_the_qualification_cap_admits_exactly_up_to_1(tmp_path) -> None:
    w = World(tmp_path)
    assert _qualify(w, ledger_entries=[_entry(1, "0.50"), _entry(2, "0.25")]).accepted
    d = _qualify(w, ledger_entries=[_entry(1, "0.50"), _entry(2, "0.26")])
    assert checks(d) == ["budget"] and d.reasons == (C5,)


@pytest.mark.parametrize(
    "entries",
    [
        [_entry(1, None, "unreconciled")],
        [_entry(1, "0.10", "unreconciled")],
        [_entry(1, None, "unresolved")],
        [_entry(1, "0.10"), _entry(1, "0.10")],  # accounted twice
        [{"attempt_id": "x", "accounting": "reconciled", "cost_usd": "0.1"}],
        [_entry(1, "-0.10")],
        [_entry(1, 0.1)],
        [_entry(1, "0.10", "settled")],
        "entries",
    ],
)
def test_qualification_ledger_problems_are_condition_5(tmp_path, entries) -> None:
    d = _qualify(World(tmp_path), ledger_entries=entries)
    assert set(checks(d)) == {"ledger"} and d.reasons == (C5,)


def test_the_two_ledgers_are_separate(f) -> None:
    for _ in range(199):
        f.run(cost="0.25")
    f.run(cost="0.00")  # Phase A: $49.75 spent
    qa = _qualify(f.w, ledger_entries=[_entry(1, "0.75")], campaign_state=f.state())
    assert qa.accepted and qa.ledger.spent == Decimal("0.75")  # Phase A's spend not counted
    pa = f.decide()
    assert pa.accepted and pa.ledger.spent == Decimal("49.75")  # qualification's not counted


def test_the_qualification_ledger_survives_a_round_trip(tmp_path) -> None:
    entries = [_entry(1, "0.30"), _entry(2, "0.20")]
    again = json.loads(json.dumps(entries))
    assert ad.qualification_ledger(entries) == ad.qualification_ledger(again)
    assert ad.qualification_ledger(again).spent == Decimal("0.50")


def test_qualification_identity_and_anchor_checks(tmp_path, f) -> None:
    w = f.w
    assert checks(_qualify(w, unit=("bad-deployment-config", 0, 1))) == ["schedule_unit"]
    assert checks(_qualify(w, unit=("bad-image-tag", 0, 0))) == ["schedule_unit"]
    d = _qualify(w, qualification_anchor="0" * 64)
    assert checks(d) == ["freeze_identity"] and d.reasons == (C6,)
    other = AnchoredLog("e" * 64)
    d = _qualify(w, campaign_state=other.state())  # the two manifests' anchors disagree
    assert checks(d) == ["freeze_identity"] and "disagree" in d.detail()
    assert _qualify(w, campaign_state=f.state()).accepted


def test_cross_role_identifier_reuse_fails(f) -> None:
    f.run()
    s = f.state()
    rid = s.order[0]
    run = s.reservations[rid].run_id
    for ident in (rid, run):
        with pytest.raises(ad.AdmissionError, match="campaign reservations or runs"):
            _qualify(f.w, attempt_id=ident, campaign_state=s)
    with pytest.raises(ad.AdmissionError, match="campaign reservations or runs"):
        _qualify(
            f.w,
            ledger_entries=[{"attempt_id": run, "accounting": "reconciled", "cost_usd": "0.1"}],
            campaign_state=s,
        )
    with pytest.raises(ad.AdmissionError, match="already accounted"):
        _qualify(
            f.w,
            ledger_entries=[_entry(1, "0.1")],
            attempt_id="0b000000-0000-4000-8000-000000000001",
        )
    from m14b1_fakes import Log

    with pytest.raises(ad.AdmissionError, match="not a final-campaign manifest"):
        _qualify(f.w, campaign_state=Log().state())


def test_a_refused_qualification_admission_records_nothing_and_counts_nothing(f) -> None:
    raw = f.log.write(f.w.manifest)
    d = _qualify(f.w, capacity_proofs=(), campaign_state=f.state())
    assert (
        not d.accepted and d.reasons == (C5,) and d.refusal_code.value == "c5-admission-or-budget"
    )
    assert f.w.manifest.read_bytes() == raw  # nothing written, no attempt anywhere
    assert not hasattr(d, "attempt_number") and d.subject == QA_ID


@pytest.mark.parametrize("bad", ["", "QA", "0A000000-0000-4000-8000-000000000001", 5, None])
def test_a_malformed_qualification_attempt_id_is_refused(tmp_path, bad) -> None:
    with pytest.raises(ad.AdmissionError):
        _qualify(World(tmp_path), attempt_id=bad)


def test_a_malformed_qualification_anchor_is_refused(tmp_path) -> None:
    w = World(tmp_path)
    for bad in ("", "f" * 63, None, "F" * 64):
        with pytest.raises(ad.AdmissionError):
            _qualify(w, qualification_anchor=bad)


def test_capacity_proofs_must_be_retained_bytes(f) -> None:
    f.log.reserve()
    for bad in ([f.w.proof], (f.w.proof.decode(),), None):
        with pytest.raises(ad.AdmissionError):
            f.decide(proofs=bad, reserve=False)


def test_the_check_to_condition_map_is_exactly_a18_3() -> None:
    six = {
        "evidence",
        "freeze_identity",
        "source",
        "surface",
        "schedule_unit",
        "image_lock",
        "images",
        "platform",
        "config",
        "cluster_credentials",
        "provider_identity",
    }
    five = {"provider_capacity", "ledger", "budget"}
    assert {c.value for c, r in ad.CHECK_CONDITION.items() if r is C6} == six
    assert {c.value for c, r in ad.CHECK_CONDITION.items() if r is C5} == five
    assert C6.value == "freeze_or_provenance_mismatch" and C5.value == "admission_or_budget"


def test_hash_of_the_freeze_is_computed_not_read_from_anywhere_else(f) -> None:
    d = f.decide()
    assert d.observed_freeze_sha256 == hashlib.sha256(_freeze_path(f).read_bytes()).hexdigest()


def test_a_freeze_check_with_an_action_record_stop(f) -> None:
    _freeze_path(f).write_bytes(b"{}\n")
    rid, d = f.admit()
    s = f.state()
    assert (
        s.next().action is Action.STOPPED
        and s.unresolved_stops[0].trigger_seq == s.reservations[rid].seq + 1
    )


SECRET_LIKE = "sk-ant-api03-" + "A_b" * 20  # shaped like a key; not a real one
SECRET_BAD_CHARS = "Zm9v+YmFy/" * 4 + "=="  # base64-like material that fails the name pattern


@pytest.mark.parametrize(
    "override",
    [
        {"provider": {"name": "anthropic", "identity": SECRET_LIKE}},
        {"provider": {"name": "anthropic", "identity": SECRET_BAD_CHARS}},
        {"cluster_credentials": [{"name": SECRET_LIKE, "issued_at": "x", "expires_at": "y"}]},
        {"cluster_credentials": [{"name": "harness", "issued_at": SECRET_LIKE, "expires_at": "y"}]},
    ],
)
def test_a_rejected_secret_shaped_value_never_reaches_the_retained_stop(f, override) -> None:
    rid, d = f.admit(evidence=f.w.evidence(**override))
    assert not d.accepted and d.reasons == (C6,)
    raw = f.w.manifest.read_bytes()
    for secret in (SECRET_LIKE, SECRET_BAD_CHARS):
        assert secret not in d.detail() and secret.encode() not in raw
    assert "sk-ant" not in d.detail() and b"Zm9v" not in raw


@pytest.mark.parametrize("secret", [SECRET_LIKE, SECRET_BAD_CHARS])
def test_a_secret_shaped_capacity_proof_identity_is_not_echoed(f, secret) -> None:
    proof = _raw_proof(provider={"name": "anthropic", "identity": secret})
    rid, d = f.admit(proofs=(proof,))
    assert d.reasons == (C5,) and secret not in d.detail()
    assert secret.encode() not in f.w.manifest.read_bytes()


@pytest.mark.parametrize("bad", ["phase-a", "Phase_A", "QUALIFICATION", "", "do nothing"])
def test_a_malformed_role_is_refused(bad) -> None:
    with pytest.raises(ValueError):
        ad.AdmissionRole(bad)


def test_only_the_two_provider_backed_roles_have_a_ledger() -> None:
    assert (
        set(ad.LEDGER_CAP)
        == ad.PROVIDER_BACKED
        == {
            ad.AdmissionRole.QUALIFICATION,
            ad.AdmissionRole.PHASE_A,
        }
    )
    assert ad.LEDGER_CAP[ad.AdmissionRole.QUALIFICATION] == Decimal("1.00")
    assert ad.LEDGER_CAP[ad.AdmissionRole.PHASE_A] == Decimal("50.00")
    with pytest.raises(KeyError):
        ad.LEDGER_CAP[ad.AdmissionRole.DO_NOTHING]
