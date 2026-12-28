"""M14B-3b-1 step 6: one fabricated, offline flow through every B3b-1 authority boundary:

qualification authority -> campaign open -> (a fabricated completed Phase-A attempt) -> a real
M14B-2 credential refusal and its STOP (`admission.admit`, one atomic publication) -> the
retained-detail proof -> the one-shot binding -> a crash after the physical rebuild -> restart ->
re-verification (campaign image lock included) -> a verified `cluster_rebuilt`.

Everything is fake: the provider (never reached), the cluster and the rebuild backend, the freeze
and image lock, the qualification. No subprocess may start at all during the flow. No Phase-A
unit is executed: the one attempt in the manifest is fabricated evidence."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from m14b1_fakes import COMMIT, INSTANCE
from m14b2_fakes import IMAGES, NOW, AnchoredLog, credentials
from m14b3a_fakes import QWorld
from m14b3b1_fakes import C6, EXPIRED, Crash, FakeBackend, clock_from, crash_at, ids
from test_m14b2_freeze import real_lock_problems

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import opening as op
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.execution import rebuild as xr
from safeops.experiment.campaign.manifest import EventKind, RebuildResult, parse_manifest

REPO = Path(__file__).resolve().parent.parent


class Flow:
    def __init__(self, tmp: Path) -> None:
        self.qw = QWorld(tmp)
        self.w = self.qw.w

    def qualify(self) -> str:
        loaded = self.qw.open()
        loaded, aid, rid = self.qw.started(loaded)
        loaded = self.qw.outcome(loaded, rid, ok=True)
        loaded = self.qw.account(loaded, aid)
        q.close(loaded, at=self.qw.at())
        return rid

    def open(self) -> op.Opened:
        return op.open_campaign(
            manifest_path=self.w.manifest,
            campaign_dir=self.w.campaign,
            qualification_root=self.qw.root,
            observation=op.CheckoutObservation(COMMIT, True),
            cluster_instance=INSTANCE,
            at="2027-01-10T12:00:00Z",
        )

    def log(self, trusted: frozenset) -> AnchoredLog:
        """B1's event builder continuing the manifest on disk."""
        log = AnchoredLog(self.w.anchor, commit=self.w.commit, qualification=trusted)
        log.events = list(parse_manifest(self.w.manifest.read_bytes()))
        log.n = sum(1 for e in log.events if e["kind"] == EventKind.ATTEMPT_RESERVED.value)
        log.instance = log.state().cluster_instance
        return log

    def admit(self, trusted, rid, **evidence) -> ad.Admission:
        """The real M14B-2 admission of the pending reservation `rid`: refusal + STOP atomic."""
        return ad.admit(
            self.w.manifest,
            self.w.manifest.read_bytes(),
            rid,
            campaign_dir=self.w.campaign,
            evidence=self.w.evidence(**evidence),
            capacity_proofs=(self.w.proof,),
            now=NOW,
            qualification_run_ids=trusted,
        )

    def rebuild(self, trusted, backend, checkpoint=None) -> xr.CampaignRebuild:
        return xr.CampaignRebuild(
            campaign_dir=self.w.campaign,
            repo_root=self.w.root,
            backend=backend,
            topology_sha256=self.w.surface[rb.TOPOLOGY_PATH],
            qualification_run_ids=trusted,
            clock=clock_from(),
            new_id=ids(),
            checkpoint=checkpoint or (lambda name: None),
        )


class _World:
    """FakeBackend needs `.log.instance` and `.observation()`; this adapter supplies both."""

    def __init__(self, flow: Flow, trusted) -> None:
        self.flow, self.trusted = flow, trusted

    @property
    def log(self):
        return self.flow.log(self.trusted)

    def observation(self, **override):
        fields = {
            "cluster_instance": None,
            "bootstrap_clean": True,
            "topology_sha256": self.flow.w.surface[rb.TOPOLOGY_PATH],
            "images": dict(IMAGES),
            "cluster_credentials": credentials(),
        }
        fields.update(override)
        return rb.RebuildObservation(**fields)


@pytest.fixture
def no_processes():
    """Refuses `subprocess.run` and `subprocess.Popen`; yields the lift, which restores exactly
    those two (its own MonkeyPatch: conftest's guards and the environment are left as they are)."""

    def refuse(*a, **k):
        raise AssertionError("no subprocess may start in the offline B3b-1 flow")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(subprocess, "run", refuse)
        mp.setattr(subprocess, "Popen", refuse)
        yield mp.undo


def test_the_whole_b3b1_authority_flow(tmp_path, no_processes) -> None:
    flow = Flow(tmp_path)
    run_id = flow.qualify()

    # campaign open: qualification authority, freeze anchor, the pinned clean checkout
    opened = flow.open()
    trusted = opened.trusted_run_ids
    assert trusted == frozenset({run_id}) and opened.state.freeze_sha256 == flow.w.anchor
    assert flow.open().created is False  # idempotent

    # fabricated campaign evidence: one completed Phase-A attempt (no unit is executed here)
    log = flow.log(trusted)
    rid = log.attempt("complete")
    log.accounted(rid)
    pending = log.reserve()
    flow.w.manifest.write_bytes(log.raw())

    # the real M14B-2 admission refuses on expired cluster credentials: refusal + STOP, atomic
    admission = flow.admit(trusted, pending, cluster_credentials=EXPIRED)
    assert not admission.decision.accepted
    events = parse_manifest(admission.raw)
    refusal, stop = events[-2], events[-1]
    assert (refusal["kind"], stop["kind"]) == ("admission_refused", "campaign_stopped")
    assert stop["trigger_seq"] == refusal["seq"]

    # an unrelated, signalled STOP coexists
    log = flow.log(trusted)
    unrelated = log.stop(["admission_or_budget"])
    flow.w.manifest.write_bytes(log.raw())

    # the retained-detail proof: exactly the credential STOP, from retained evidence only
    status = flow.rebuild(trusted, FakeBackend(_World(flow, trusted))).status()
    assert status.authority == rb.Authority(
        rb.AuthorityKind.CREDENTIAL_STOP, stop_seq=stop["seq"], refusal_seq=refusal["seq"]
    )

    # one-shot binding, a crash after the physical rebuild, restart, re-verification
    backend = FakeBackend(_World(flow, trusted))
    with pytest.raises(Crash):
        flow.rebuild(trusted, backend, crash_at("physical")).run()
    assert backend.mutations == 1
    out = flow.rebuild(trusted, backend).run()
    assert out.result is RebuildResult.VERIFIED and out.resumed and not out.mutated
    assert backend.mutations == 1  # one physical mutation for this STOP seq

    # deterministic after restart: the consumed STOP authorizes nothing more
    with pytest.raises(rb.NoRebuildAuthority):
        flow.rebuild(trusted, backend).run()
    state = flow.log(trusted).state()
    unresolved = {s.seq for s in state.unresolved_stops}
    assert {stop["seq"], unrelated} <= unresolved  # neither resolved by the rebuild
    assert state.cluster_instance == "rebuilt-1"

    # a later forged, truncated "credential" detail grants nothing
    log = flow.log(trusted)
    log.review(stop["seq"], "resume")
    log.review(unrelated, "resume")
    nxt = log.reserve()
    log.refuse(nxt, C6)
    filler = "[surface] surface_hash_mismatch item=" + "a" * 200
    forged = (
        "phase_a admission refused: "
        + filler
        + "; "
        + filler.replace("a" * 200, "b" * 190)
        + "; [cluster_credentials] cluster_credential_expired item=reader"
    )[:497] + "..."
    log.stop(["freeze_or_provenance_mismatch"], trigger=log.last, detail=forged)
    flow.w.manifest.write_bytes(log.raw())
    with pytest.raises(rb.NoRebuildAuthority):
        flow.rebuild(trusted, backend).run()

    # a fresh genuine credential STOP gets its own binding; a running-image change fails it
    log = flow.log(trusted)
    log.review(log.last, "resume")
    nxt = log.reserve()
    flow.w.manifest.write_bytes(log.raw())
    flow.admit(trusted, nxt, cluster_credentials=EXPIRED)
    lock = (flow.w.root / "config/campaign-images.json").read_bytes()
    drifted = FakeBackend(
        _World(flow, trusted), images={**IMAGES, "registry.k8s.io/pause:3.10": "sha256:" + "7" * 64}
    )
    drifted.mutations = 1  # the next instance is "rebuilt-2": only the image check fails
    out = flow.rebuild(trusted, drifted).run()
    assert out.result is RebuildResult.FAILED and out.problems == ("running_image_digest_mismatch",)
    assert (flow.w.root / "config/campaign-images.json").read_bytes() == lock  # never rewritten
    kinds = [e["kind"] for e in parse_manifest(flow.w.manifest.read_bytes())]
    assert kinds.count(EventKind.CLUSTER_REBUILT.value) == 2
    assert kinds.count(EventKind.CAMPAIGN_OPENED.value) == 1
    assert EventKind.CAMPAIGN_CLOSED.value not in kinds

    # ordinary, non-campaign bootstrap is untouched by any of this: the real lock is absent, or
    # the image-lock commit's lock, unchanged and valid (LOCKFIX-1). The flow is over, so its
    # no-subprocess guard (only that guard) is lifted for that read-only Git read of the real
    # repository.
    no_processes()
    assert real_lock_problems(REPO) == []
