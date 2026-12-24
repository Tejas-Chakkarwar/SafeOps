"""Shared fakes for the M14B-3b-2b-1 tests (the `safeops campaign` CLI and its production wiring).
Offline: no provider, no cluster, no Docker. Every file lives under a pytest tmp_path; the real
checkout is never dirtied (dirty-checkout cases use a disposable git repository here).

`ProdWorld` is a disposable git repository holding a fabricated final surface: its committed
HEAD is the freeze's campaign commit, `data/` is ignored as in the real repository, and the
production locations (`production._repo_root`) point at it. The only live reader replaced is the
cluster-instance reader (Docker); the checkout reader is the real B3b-1 `observe_checkout`
(a real `git` read of the disposable repository). No value here is a real secret, digest or the
authoritative freeze."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path

from m14b1_fakes import INSTANCE
from m14b2_fakes import (
    IMAGES,
    NOW,
    PLATFORM,
    PROVIDER_ID,
    capacity_proof,
    credentials,
    lock_bytes,
    stamp,
    write_repo,
)
from m14b3a_fakes import surface
from offline_fs_guard import claim_synthetic_state
from typer.testing import CliRunner

from safeops.experiment import runner
from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.evidence import CAPACITY_FILENAME
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.execution.wiring import ProcessConditions
from safeops.experiment.campaign.manifest import Accounting, ReviewDisposition
from tests.conftest import scratch_cluster_config


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.name=offline", "-c", "user.email=offline@example.invalid", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return proc.stdout


def ident(n: int) -> str:
    return str(uuid.UUID(int=n, version=4))


class ProdWorld:
    """A disposable repository + fabricated freeze at the production locations."""

    def __init__(self, tmp: Path, monkeypatch, *, instance: str = INSTANCE) -> None:
        self.tmp = tmp
        self.repo = tmp / "repo"
        self.repo.mkdir()
        self.surface = write_repo(self.repo)
        (self.repo / ".gitignore").write_text("data/\n.safeops/\n")  # as the real repository
        git(self.repo, "init", "-q")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "fabricated final surface")
        self.head = git(self.repo, "rev-parse", "HEAD").strip()
        self.where = prod_mod.Locations(self.repo)
        self.campaign = self.where.campaign_dir
        self.root = self.where.qualification_root
        self.campaign.mkdir(parents=True)
        self.write_freeze()
        (self.campaign / CAPACITY_FILENAME).write_bytes(capacity_proof())
        self.instance = instance
        self.instance_reads = 0
        self.evidence_override: dict = {}
        self.n = 0
        self.t = NOW
        monkeypatch.setattr(prod_mod, "_repo_root", lambda: self.repo)
        # F-01: the once-bound cluster configuration's local state is this repository's own
        # synthetic `.safeops/` (registered with the offline filesystem guard), never the real one.
        self.state = claim_synthetic_state(self.repo / ".safeops", owner=tmp)
        cfg = scratch_cluster_config(self.state)
        monkeypatch.setattr(
            prod_mod,
            "ProcessConditions",
            lambda: ProcessConditions(
                lambda: dataclasses.replace(runner.bind_conditions(), cluster=cfg)
            ),
        )
        world = self

        def instance_reader(self_) -> str:
            world.instance_reads += 1
            return world.instance

        monkeypatch.setattr(prod_mod.LiveReaders, "instance", instance_reader)

    # --- the freeze ----------------------------------------------------------------------------

    def freeze_bytes(self, **override) -> bytes:
        kw = dict(
            campaign_commit=self.head,
            provider_identity=PROVIDER_ID,
            surface=self.surface,
            image_lock=lock_bytes(),
            platform=dict(PLATFORM),
        )
        kw.update(override)
        return fz.build_freeze(**kw)

    def write_freeze(self, raw: bytes | None = None) -> None:
        self.freeze_raw = self.freeze_bytes() if raw is None else raw
        (self.campaign / fz.FREEZE_FILENAME).write_bytes(self.freeze_raw)
        self.anchor = hashlib.sha256(self.freeze_raw).hexdigest()

    @property
    def manifest(self) -> Path:
        return self.where.manifest_path

    # --- the qualification (B3a's own recording operations) ------------------------------------

    def at(self) -> str:
        self.t += timedelta(seconds=1)
        return stamp(self.t)

    def evidence(self, **override) -> dict:
        doc = {
            "format": "safeops-m14-admission-evidence",
            "format_version": 1,
            "source": {"commit": self.head, "tree_clean": True},
            "surface": dict(self.surface),
            "image_lock": dict(IMAGES),
            "images": dict(IMAGES),
            "platform": dict(PLATFORM),
            "config": {p: self.surface[p] for p in fz.FROZEN_CONFIG_PATHS},
            "cluster_credentials": credentials(),
            "provider": {"name": "anthropic", "identity": PROVIDER_ID},
        }
        doc.update(override)
        return doc

    def q_open(self) -> q.Loaded:
        return q.open_qualification(
            self.root, self.campaign, surface=surface(head=self.head), at=self.at()
        )

    def q_started(self, loaded: q.Loaded) -> tuple[q.Loaded, str, str]:
        self.n += 1
        aid, rid = ident(1000 + self.n), ident(2000 + self.n)
        loaded = q.reserve(loaded, attempt_id=aid, run_id=rid, at=self.at())
        loaded = q.admit(
            loaded,
            campaign_dir=self.campaign,
            surface=surface(head=self.head),
            evidence=self.evidence(**self.evidence_override),
            capacity_proofs=(capacity_proof(),),
            now=NOW,
            at=self.at(),
        ).loaded
        return q.start(loaded, at=self.at()), aid, rid

    def q_outcome(self, loaded: q.Loaded, rid: str, *, ok: bool) -> q.Loaded:
        c = {k.value: True for k in q.CRITERIA}
        if not ok:
            c["valid_action_applied"] = False
        return q.record_outcome(
            loaded,
            at=self.at(),
            status="completed",
            record_path=q.record_relpath(rid),
            record_sha256="c" * 64,
            no_record=None,
            criteria=c,
            succeeded=ok,
            recovered=False,
        )

    def q_account(self, loaded, aid, accounting=Accounting.RECONCILED, cost="0.05") -> q.Loaded:
        return q.record_accounting(
            loaded, attempt_id=aid, accounting=accounting, cost_usd=cost, at=self.at()
        )

    # named qualification states (each built only through B3a's recording operations)

    def qualification_success(self) -> q.Loaded:
        loaded = self.q_open()
        loaded, aid, rid = self.q_started(loaded)
        loaded = self.q_outcome(loaded, rid, ok=True)
        loaded = self.q_account(loaded, aid)
        self.qrid = rid
        return q.close(loaded, at=self.at())

    def qualification_failed(self) -> q.Loaded:
        loaded = self.q_open()
        loaded, aid, rid = self.q_started(loaded)
        loaded = self.q_outcome(loaded, rid, ok=False)
        loaded = self.q_account(loaded, aid)
        return q.record_required_stop(loaded, at=self.at())

    def qualification_terminated(self) -> q.Loaded:
        loaded = self.qualification_failed()
        stop = max(loaded.state.unresolved)
        loaded = q.review(
            loaded,
            stop_seq=stop,
            disposition=ReviewDisposition.TERMINATE,
            note="offline",
            at=self.at(),
        )
        return q.close(loaded, at=self.at())

    def qualification_incomplete(self) -> q.Loaded:
        loaded = self.q_open()
        loaded, _aid, _rid = self.q_started(loaded)
        return loaded

    def qualification_unreconciled(self) -> q.Loaded:
        loaded = self.q_open()
        loaded, aid, rid = self.q_started(loaded)
        loaded = self.q_outcome(loaded, rid, ok=True)
        return self.q_account(loaded, aid, Accounting.UNRECONCILED, None)

    # --- observations ---------------------------------------------------------------------------

    def events(self) -> list[dict]:
        if not self.manifest.exists():
            return []
        return [json.loads(line) for line in self.manifest.read_bytes().splitlines()]

    def snapshot(self) -> dict:
        """Every file under data/ with its bytes' SHA-256 (durable effects, before/after)."""
        out = {}
        data = self.repo / "data"
        for p in sorted(data.rglob("*")) if data.exists() else ():
            if p.is_file() and p.name not in (".campaign-operation.lock",):
                out[str(p.relative_to(self.repo))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out


def invoke(*args: str):
    """`safeops <args>` through the real Typer app, in process."""
    from safeops.cli import app

    return CliRunner().invoke(app, list(args))
