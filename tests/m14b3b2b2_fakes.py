"""Shared fakes for the M14B-3b-2b-2 tests: campaign close, the replay population and the replay
boundary. Offline: no provider, no cluster, no Docker; every file lives under a pytest tmp_path.

`CWorld` is one fabricated, opened final campaign: a retained, reconciled, closed successful
qualification (B3a's own recording operations) and the campaign opened through B3b-1's
`opening.open_campaign` (never the legacy `freeze.open_campaign`, NB-2), exactly as PFlow does.
Later history is written with B1's committed event types through `Book` (B1's test `Log` over the
opened, anchored manifest): it is fabricated campaign evidence, validated by B1's own fold before
it is written, and never a production path.

**The B1-only do-nothing fixture** (`resolve_do_nothing`) resolves the do-nothing block with B1's
already committed event kinds and fold semantics only: reserve, admit, start and a completed outcome
(or a no-record outcome, its STOP and an owner `leave_missing`). It executes nothing, writes no
do-nothing record and lives in the tests only: it is not, and must never become, M14B-4's do-nothing
mechanism (the B3b-2a handover's items 14-15)."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from types import SimpleNamespace

from m14b1_fakes import COMMIT, INSTANCE, MODEL, Log
from m14b3a_fakes import QWorld

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import opening as op
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.evidence import CAPACITY_FILENAME
from safeops.experiment.campaign.schedule import Role, do_nothing_positions, phase_a_positions

PA = phase_a_positions()
DN = do_nothing_positions()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Book(Log):
    """B1's test `Log`, continuing an opened manifest already on disk. Events are built in
    memory with B1's own builders; `flush()` validates the whole history with B1's fold and writes
    it (it must extend the bytes on disk)."""

    def __init__(self, manifest: Path, qualification: frozenset[str]) -> None:  # noqa: D107
        self.path = Path(manifest)
        raw = self.path.read_bytes()
        self.events = [dict(e) for e in mf.parse_manifest(raw)]
        assert b"".join(mf.serialize_event(e) for e in self.events) == raw
        self.n = 0
        self.qualification = frozenset(qualification)
        self.instance = self.events[0]["cluster_instance"]

    def flush(self) -> bytes:
        raw = self.raw()
        old = self.path.read_bytes()
        assert raw.startswith(old), "a fixture write must extend the manifest"
        st.load(raw, qualification_run_ids=self.qualification)  # B1's fold first
        if raw != old:
            self.path.write_bytes(raw)
        return raw

    def reload(self) -> None:
        self.events = [dict(e) for e in mf.parse_manifest(self.path.read_bytes())]


class CWorld:
    """One fabricated opened final campaign (see the module docstring)."""

    def __init__(self, tmp: Path, *, commit: str = COMMIT) -> None:
        self.tmp = tmp
        self.qw = QWorld(tmp)
        self.w = self.qw.w
        self.campaign = self.w.campaign
        self.root = self.qw.root
        self.repo = self.w.root
        self.runs = self.campaign / "runs"
        (self.campaign / CAPACITY_FILENAME).write_bytes(self.w.proof)
        loaded = self.qw.open()
        loaded, aid, self.qrid = self.qw.started(loaded)
        loaded = self.qw.outcome(loaded, self.qrid, ok=True)
        loaded = self.qw.account(loaded, aid)
        q.close(loaded, at=self.qw.at())
        op.open_campaign(
            manifest_path=self.w.manifest,
            campaign_dir=self.campaign,
            qualification_root=self.root,
            observation=op.CheckoutObservation(head_commit=commit, tree_clean=True),
            cluster_instance=INSTANCE,
            at="2027-01-10T00:00:00Z",
        )
        self.book = Book(self.w.manifest, frozenset({self.qrid}))
        self.where = SimpleNamespace(
            campaign_dir=self.campaign, qualification_root=self.root, repo_root=self.repo
        )

    @property
    def manifest(self) -> Path:
        return self.w.manifest

    def raw(self) -> bytes:
        return self.manifest.read_bytes()

    def state(self) -> st.CampaignState:
        return st.load(self.raw(), qualification_run_ids=frozenset({self.qrid}))

    def events(self) -> list[dict]:
        return [json.loads(line) for line in self.raw().splitlines()]

    # --- fabricated Phase-A history (B1 event types; records optional) ----------------------

    def canonical(self, maker=None, *, run: str | None = None) -> str:
        """Complete the next Phase-A unit. With `maker(run_id, unit) -> bytes`, its record is
        written under runs/ and the manifest records those bytes' SHA-256."""
        book = self.book
        unit = book.state().next().position.unit
        rid = book.reserve(run=run)
        book.admit(rid)
        book.start(rid)
        run_id = book._run(rid)
        digest = "a" * 64
        if maker is not None:
            data = maker(run_id, unit)
            self.runs.mkdir(exist_ok=True)
            (self.runs / f"{run_id}.json").write_bytes(data)
            digest = sha(data)
        book.complete(rid, sha=digest)
        return run_id

    def complete_phase_a(self, maker=None) -> list[str]:
        out = []
        while (p := self.book.state().next().position) is not None and p.role is Role.PHASE_A:
            out.append(self.canonical(maker))
        return out

    def terminate(self, reason: str = "admission_or_budget") -> tuple[int, int]:
        """A signalled campaign-global STOP and the owner's terminate review of exactly it."""
        stop = self.book.stop(reason)
        review = self.book.review(stop, "terminate", note="offline termination")
        return stop, review


def resolve_do_nothing(book: Book, *, leave_missing: tuple[int, ...] = (), upto: int = 50) -> None:
    """THE B1-ONLY DO-NOTHING FIXTURE (tests only; see the module docstring). Resolves do-nothing
    positions 0..upto-1 through B1's committed event kinds: each a completed outcome (no record is
    written: the do-nothing record family is M14B-4's), or, for positions in `leave_missing`, a
    no-record attempt (a do-nothing attempt has no agent stage; reason `unknown`, outside the R1
    class, A16.1), its unit-specific owner-review STOP and the owner's `resume` +
    `leave_missing`."""
    for _ in range(upto):
        s = book.state()
        nxt = s.next()
        assert nxt.position is not None and nxt.position.role is Role.DO_NOTHING, nxt
        position = nxt.position.position
        if position in leave_missing:
            book.attempt("no_record", reason="unknown", entered=False)
            stop = book.stop(
                "no_record_owner_review", trigger=book.last, role="do_nothing", position=position
            )
            book.review(
                stop, "resume", "leave_missing", note="offline: do-nothing unit left missing"
            )
        else:
            book.attempt("complete")


def ident(n: int) -> str:
    return str(uuid.UUID(int=n, version=4))


__all__ = [
    "COMMIT",
    "DN",
    "MODEL",
    "PA",
    "Book",
    "CWorld",
    "ident",
    "resolve_do_nothing",
    "sha",
]
