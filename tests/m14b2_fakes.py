"""Fabricated freeze, evidence and final-campaign manifests for the M14B-2 tests. Offline: no
provider, no cluster, no Docker; every file lives under a pytest tmp_path. No value here is a
real secret, a real digest of a real image, or the authoritative freeze."""

from __future__ import annotations

import copy
import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from m14b1_fakes import COMMIT, INSTANCE, Log

from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign.manifest import EventKind
from safeops.experiment.campaign.schedule import Role, schedule_sha256

NOW = datetime(2027, 1, 10, 12, 0, 0, tzinfo=UTC)
PROVIDER_ID = "anthropic-console-api-key-name:safeops-m14-campaign"
D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
D3 = "sha256:" + "3" * 64
IMAGES = {
    "docker.io/library/postgres:16-alpine": D1,
    "docker.io/library/safeops-testbed:abc123": D2,
    "registry.k8s.io/pause:3.10": D3,
}
PLATFORM = {
    "kubernetes_version": "v1.37.0",
    "kind_version": "v0.33.0",
    "chaos_mesh_version": "2.8.8",
}


def lock_bytes(images: dict | None = None) -> bytes:
    return fz.canonical_bytes({"schema_version": 1, "images": IMAGES if images is None else images})


def write_repo(root: Path, *, lock: bytes | None = None) -> dict[str, str]:
    """A fake checkout holding every required surface file; returns {path: sha256}."""
    surface = {}
    for path in fz.REQUIRED_SURFACE_PATHS:
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        data = (lock or lock_bytes()) if path == fz.IMAGE_LOCK_PATH else f"fake {path}\n".encode()
        p.write_bytes(data)
        surface[path] = hashlib.sha256(data).hexdigest()
    return surface


class World:
    """One fake final campaign: a checkout, a campaign directory with freeze.json, and the
    evidence a later piece would gather, all consistent with each other."""

    def __init__(self, tmp: Path, *, commit: str = COMMIT) -> None:
        self.root = tmp / "checkout"
        self.campaign = tmp / "campaign"
        self.root.mkdir(parents=True)
        self.campaign.mkdir(parents=True)
        self.surface = write_repo(self.root)
        self.freeze_raw = fz.build_freeze(
            campaign_commit=commit,
            provider_identity=PROVIDER_ID,
            surface=self.surface,
            image_lock=lock_bytes(),
            platform=dict(PLATFORM),
        )
        (self.campaign / fz.FREEZE_FILENAME).write_bytes(self.freeze_raw)
        self.anchor = hashlib.sha256(self.freeze_raw).hexdigest()
        self.commit = commit
        self.proof = capacity_proof()

    @property
    def manifest(self) -> Path:
        return self.campaign / "manifest.jsonl"

    def evidence(self, *, hours_left: float = 24 * 6, **override) -> dict:
        doc = {
            "format": "safeops-m14-admission-evidence",
            "format_version": 1,
            "source": {"commit": self.commit, "tree_clean": True},
            "surface": dict(self.surface),
            "image_lock": dict(IMAGES),
            "images": dict(IMAGES),
            "platform": dict(PLATFORM),
            "config": {p: self.surface[p] for p in fz.FROZEN_CONFIG_PATHS},
            "cluster_credentials": credentials(hours_left=hours_left),
            "provider": {"name": "anthropic", "identity": PROVIDER_ID},
        }
        for key, value in override.items():
            doc[key] = value
        return copy.deepcopy(doc)


def stamp(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def credentials(*, hours_left: float = 24 * 6, now: datetime = NOW, issued_hours_ago=12) -> list:
    expires = now + timedelta(hours=hours_left)
    issued = now - timedelta(hours=issued_hours_ago)
    return [
        {"name": n, "issued_at": stamp(issued), "expires_at": stamp(expires)}
        for n in ("harness", "reader", "executor")
    ]


def capacity_proof(*, amount: str = "60.00", identity: str = PROVIDER_ID, at=None) -> bytes:
    from safeops.experiment.campaign.evidence import render_capacity_proof

    return render_capacity_proof(
        provider_identity=identity,
        capacity_usd=amount,
        established_at=at or stamp(NOW - timedelta(days=1)),
    )


class AnchoredLog(Log):
    """m14b1_fakes.Log whose campaign_opened carries a freeze anchor: a final-campaign manifest."""

    def __init__(self, anchor: str = "f" * 64, *, commit: str = COMMIT, **kw) -> None:
        self.events = []
        self.n = 0
        self.qualification = frozenset(kw.get("qualification", ()))
        self.instance = INSTANCE
        self.add(
            EventKind.CAMPAIGN_OPENED,
            campaign_commit=commit,
            model_id="claude-sonnet-5-5",
            phase_a_schedule_sha256=schedule_sha256(Role.PHASE_A),
            do_nothing_schedule_sha256=schedule_sha256(Role.DO_NOTHING),
            cluster_instance=INSTANCE,
            freeze_sha256=anchor,
        )

    def accounted(self, rid: str, accounting: str = "reconciled", cost: str | None = "0.05"):
        self.add(
            EventKind.ATTEMPT_ACCOUNTED, reservation_id=rid, accounting=accounting, cost_usd=cost
        )

    def write(self, path: Path) -> bytes:
        raw = self.raw()
        path.write_bytes(raw)
        return raw
