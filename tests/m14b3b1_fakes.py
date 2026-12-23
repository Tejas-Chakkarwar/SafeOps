"""Fabricated campaign worlds for the M14B-3b-1 tests. Offline: no provider, no cluster, no
Docker; every file lives under a pytest tmp_path. The freeze, image lock and credentials are
fabricated (0047 A19.8), never the authoritative ones; the real config/ lock is never written."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from pathlib import Path

from m14b2_fakes import IMAGES, NOW, AnchoredLog, World, credentials

from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.admission import AdmissionDecision, evaluate_campaign_admission
from safeops.experiment.campaign.manifest import REFUSAL_STOP_REASONS, RefusalCode

C6 = RefusalCode.CONDITION_6.value
C5 = RefusalCode.CONDITION_5.value
C56 = RefusalCode.CONDITIONS_5_AND_6.value
EXPIRED = credentials(hours_left=-1)


class CWorld:
    """A fabricated final campaign (M14B-2's World: checkout, freeze.json, evidence) with an
    anchored campaign manifest built event by event (m14b2_fakes.AnchoredLog)."""

    def __init__(self, tmp: Path, *, attempts: int = 1) -> None:
        self.w = World(tmp)
        self.log = AnchoredLog(self.w.anchor, commit=self.w.commit)
        self.qrids = frozenset()
        for _ in range(attempts):  # condition 4's window opens at the first started attempt
            rid = self.log.attempt("complete")
            self.log.accounted(rid)

    @property
    def campaign(self) -> Path:
        return self.w.campaign

    @property
    def manifest(self) -> Path:
        return self.w.manifest

    @property
    def topology_sha256(self) -> str:
        return self.w.surface[rb.TOPOLOGY_PATH]

    def decision(self, **override) -> tuple[str, AdmissionDecision]:
        """Reserve the next unit and evaluate its admission with the real M14B-2 evaluator."""
        proofs = override.pop("proofs", (self.w.proof,))
        rid = self.log.reserve()
        d = evaluate_campaign_admission(
            self.log.state(),
            rid,
            campaign_dir=self.w.campaign,
            evidence=self.w.evidence(**override),
            capacity_proofs=proofs,
            now=NOW,
        )
        return rid, d

    def refuse(self, **override) -> int:
        """Exactly what M14B-2's `admit` retains for a refusal: the refusal, then its STOP whose
        detail is the decision's own detail(). Returns the STOP's seq."""
        rid, d = self.decision(**override)
        assert not d.accepted
        self.log.refuse(rid, d.refusal_code.value)
        return self.log.stop([r.value for r in d.reasons], trigger=self.log.last, detail=d.detail())

    def credential_stop(self) -> int:
        return self.refuse(cluster_credentials=EXPIRED)

    def forged(self, detail: str, code: str = C6) -> int:
        """A refusal of the next unit whose STOP carries `detail` (B1 never reads a detail)."""
        rid = self.log.reserve()
        self.log.refuse(rid, code)
        reasons = [r.value for r in REFUSAL_STOP_REASONS[RefusalCode(code)]]
        return self.log.stop(reasons, trigger=self.log.last, detail=detail)

    def write(self) -> bytes:
        return self.log.write(self.w.manifest)

    def sync(self) -> None:
        """Continue building on what an orchestrator appended to the manifest on disk."""
        from safeops.experiment.campaign.manifest import parse_manifest

        self.log.events = list(parse_manifest(self.w.manifest.read_bytes()))
        self.log.instance = self.log.state().cluster_instance

    def append(self) -> None:
        """Publish what the log has added since the last write or sync."""
        self.w.manifest.write_bytes(self.log.raw())

    def authority(self, consumed=frozenset()) -> rb.Authority:
        return rb.determine_authority(
            self.log.raw(), qualification_run_ids=self.qrids, consumed=consumed
        )

    def observation(self, **override) -> rb.RebuildObservation:
        fields = {
            "cluster_instance": f"rebuilt-{len(self.log.events)}",
            "bootstrap_clean": True,
            "topology_sha256": self.topology_sha256,
            "images": dict(IMAGES),
            "cluster_credentials": credentials(),
        }
        fields.update(override)
        return rb.RebuildObservation(**fields)


class FakeBackend:
    """The physical rebuild seam, faked: an explicit mutation counter, an optional failure, and
    an observation the test controls. Contacts nothing."""

    def __init__(self, world: CWorld, *, fail: bool = False, **observation) -> None:
        self.world = world
        self.fail = fail
        self.mutations = 0
        self.observations = 0
        self.override = observation
        self.on_rebuild = None  # a crash injected during the physical rebuild
        self.instance = world.log.instance  # what the cluster really is: new only once rebuilt

    def rebuild(self) -> None:
        self.mutations += 1
        self.instance = f"rebuilt-{self.mutations}"
        if self.on_rebuild is not None:
            self.on_rebuild()
        if self.fail:
            raise RuntimeError("injected physical rebuild failure")

    def observe(self) -> rb.RebuildObservation:
        self.observations += 1
        return self.world.observation(**{"cluster_instance": self.instance, **self.override})


class Crash(BaseException):
    """A simulated process death at a named point (never caught as a rebuild failure)."""


def crash_at(name: str):
    def checkpoint(point: str) -> None:
        if point == name:
            raise Crash(point)

    return checkpoint


def clock_from(start=NOW):
    t = {"now": start}

    def clock():
        t["now"] += timedelta(seconds=1)
        return t["now"]

    return clock


def ids(prefix: int = 7000):
    import uuid

    n = {"i": 0}

    def new_id() -> str:
        n["i"] += 1
        return str(uuid.UUID(int=prefix + n["i"], version=4))

    return new_id


def lock_file(root: Path) -> Path:
    return root / fz.IMAGE_LOCK_PATH


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
