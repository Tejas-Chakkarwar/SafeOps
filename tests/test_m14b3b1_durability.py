"""M14B-3b-1 step 2: the two B3a focused-review durability carry-forwards.

1. (R2-1) The provider-call journal's `calls/` directory: before the journal is relied on for a
   later provider request, `calls/` exists, is fsynced, and the attempt directory holding its
   entry is fsynced; a failure of either fails the journal, so no further request is possible,
   and the attempt's accounting stays fail-closed (never a false $0).
2. (R2-2) The qualification root `data/qualification/m14/<freeze_sha256>/`: the directory and its
   entry in its parent are durable before the opening event is published into it; a failure
   leaves nothing that could pass for an opened qualification or for opening authority.

Offline: the provider is the in-process SDK transport behind the real client and adapter (the B3a
rig); every file is under tmp_path; fsync failures are injected at durable.sync_directory."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from m14b2_fakes import NOW
from m14b3a_fakes import QWorld, Server, offline_reader, surface
from m14b3b1_fakes import CWorld, FakeBackend, clock_from, ids
from test_m14b3a_execution import AID, RID, Rig

from safeops.experiment.campaign import durable as du
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign.execution import provider as pv
from safeops.experiment.campaign.execution import rebuild as xr
from safeops.experiment.campaign.execution.qualify import QualificationService
from safeops.experiment.campaign.manifest import Accounting, RebuildResult
from safeops.experiment.runner import PostAgentDiscard
from safeops.models.request import surface_provenance
from tests.m11b4c_fakes import tool_use, usage, valid_action
from tests.test_m9b1_adapter import Clock


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    offline_reader(monkeypatch)


class SyncSpy:
    """Records every durable.sync_directory call (path, and whether `probe` existed then), and
    raises for the paths `fail` selects."""

    def __init__(self, monkeypatch, *, fail=lambda path: False, probe: Path | None = None):
        self.calls: list[tuple[Path, bool]] = []
        real = du.sync_directory

        def spy(directory):
            path = Path(directory)
            self.calls.append((path, probe is not None and probe.exists()))
            if fail(path):
                raise OSError(f"injected fsync failure on {path.name}")
            return real(directory)

        monkeypatch.setattr(du, "sync_directory", spy)

    def paths(self) -> list[Path]:
        return [p for p, _ in self.calls]


# --- the shared primitive ------------------------------------------------------------------------


def test_durable_directory_creates_syncs_itself_and_its_parent(tmp_path, monkeypatch) -> None:
    target = tmp_path / "a" / "b" / "c"
    spy = SyncSpy(monkeypatch)
    assert du.durable_directory(target, exist_ok=False) is True
    assert target.is_dir()
    # every new ancestor and the parent gaining it, then the directory and its own parent
    assert spy.paths()[-2:] == [target, target.parent]
    assert tmp_path / "a" in spy.paths() and tmp_path / "a" / "b" in spy.paths()


def test_durable_directory_syncs_an_existing_directory_and_its_parent(tmp_path, monkeypatch):
    target = tmp_path / "x"
    target.mkdir()
    spy = SyncSpy(monkeypatch)
    assert du.durable_directory(target, exist_ok=True) is False
    assert spy.paths() == [target, tmp_path]


def test_durable_directory_exclusive_refuses_an_existing_directory(tmp_path) -> None:
    (tmp_path / "x").mkdir()
    with pytest.raises(FileExistsError):
        du.durable_directory(tmp_path / "x", exist_ok=False)


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_durable_directory_refuses_a_non_directory(tmp_path, kind) -> None:
    target = tmp_path / "x"
    if kind == "symlink":
        (tmp_path / "real").mkdir()
        target.symlink_to(tmp_path / "real")
    else:
        target.write_text("x")
    with pytest.raises(du.DurableEvidenceError):
        du.durable_directory(target, exist_ok=True)


@pytest.mark.parametrize("which", ["self", "parent"])
def test_durable_directory_failure_removes_what_it_created(tmp_path, monkeypatch, which):
    target = tmp_path / "x"
    SyncSpy(monkeypatch, fail=lambda p: p == (target if which == "self" else tmp_path))
    with pytest.raises(OSError, match="injected"):
        du.durable_directory(target, exist_ok=False)
    assert not target.exists()


# --- carry-forward 1: the journal's calls/ directory ---------------------------------------------


def _journal(adir: Path) -> du.CallJournal:
    return du.CallJournal(adir, attempt_id=AID, run_id=RID, clock=lambda: "2027-01-10T12:00:00Z")


def _row(i: int) -> dict:
    return {
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "call_index": i,
        "latency_ms": 1,
        "outcome": "response",
        "refusal_category": None,
        "stop_reason": "end_turn",
        "tokens_in": 1,
        "tokens_out": 1,
    }


def test_first_calls_creation_syncs_calls_and_its_parent_before_any_row(tmp_path, monkeypatch):
    adir = tmp_path / "attempts" / AID
    adir.mkdir(parents=True)  # as the durable marker leaves it
    calls = adir / du.CALLS_DIR
    spy = SyncSpy(monkeypatch, probe=calls / "000000.json")
    j = _journal(adir)
    j.append(_row(0))
    assert (calls / "000000.json").is_file() and j.count == 1 and j.failed is None
    before_row = [p for p, row_existed in spy.calls if not row_existed]
    assert before_row == [calls, adir]  # calls/ itself, then the entry naming it
    assert du.read_journal(adir, attempt_id=AID, run_id=RID) == (_row(0),)


def test_calls_directory_is_made_durable_once_per_journal(tmp_path, monkeypatch) -> None:
    adir = tmp_path / "attempts" / AID
    adir.mkdir(parents=True)
    spy = SyncSpy(monkeypatch)
    j = _journal(adir)
    j.append(_row(0))
    j.append(_row(1))
    assert spy.paths().count(adir) == 1  # the parent once; each row still syncs calls/
    assert spy.paths().count(adir / du.CALLS_DIR) == 3


def test_an_existing_calls_directory_is_still_synced_with_its_parent(tmp_path, monkeypatch):
    adir = tmp_path / "attempts" / AID
    (adir / du.CALLS_DIR).mkdir(parents=True)  # created earlier, its entry's durability unknown
    spy = SyncSpy(monkeypatch, probe=adir / du.CALLS_DIR / "000000.json")
    _journal(adir).append(_row(0))
    assert [p for p, row_existed in spy.calls if not row_existed] == [adir / du.CALLS_DIR, adir]


@pytest.mark.parametrize("which", ["parent", "calls"])
def test_a_calls_directory_fsync_failure_fails_the_journal(tmp_path, monkeypatch, which) -> None:
    adir = tmp_path / "attempts" / AID
    adir.mkdir(parents=True)
    calls = adir / du.CALLS_DIR
    SyncSpy(monkeypatch, fail=lambda p: p == (adir if which == "parent" else calls))
    j = _journal(adir)
    with pytest.raises(du.JournalWriteError):
        j.append(_row(0))
    assert j.failed is not None and j.count == 0
    assert not calls.exists()  # the directory this append created is gone; no row was written
    monkeypatch.undo()
    with pytest.raises(du.JournalWriteError, match="already failed"):
        j.append(_row(0))  # failed for good, even once the disk recovers


@pytest.mark.parametrize("which", ["parent", "calls"])
def test_at_the_real_seam_a_calls_fsync_failure_allows_no_further_request(
    tmp_path, monkeypatch, which
) -> None:
    clock = Clock()
    server = Server(tool_use(1, usage(5)), valid_action(), clock=clock)
    rig = Rig(tmp_path, server, clock)
    calls = rig.adir / du.CALLS_DIR
    # Only once calls/ exists: the marker's own directory syncs (before it) must succeed.
    target = rig.adir if which == "parent" else calls
    SyncSpy(monkeypatch, fail=lambda p: p == target and calls.exists())
    with pytest.raises(PostAgentDiscard):
        rig.run()
    monkeypatch.undo()
    assert len(server.bodies) == 1  # the first response was never journaled: no second request
    assert rig.journal.failed is not None
    assert du.read_journal(rig.adir, attempt_id=AID, run_id=RID) == ()
    with pytest.raises(pv.ProviderRequestRefused):
        rig.factory.gate.check()  # the gate stays shut
    assert len(server.bodies) == 1
    # The accounting stays fail-closed: the marker proves the agent stage began, and the
    # record's provider calls are not the (empty) durable journal, so the attempt is
    # UNRECONCILED, never a reconciled $0 (A19.3, A19.4).
    assert rig.marker.state() is du.MarkerState.PRESENT
    (record_path,) = (tmp_path / "records").glob("*.json")
    raw = record_path.read_bytes()
    assert len(json.loads(raw)["model_calls"]) == 1
    service = object.__new__(QualificationService)
    service.qdir = tmp_path
    service._clock = lambda: NOW
    service.conditions = SimpleNamespace(
        bound=lambda: SimpleNamespace(adapter=surface_provenance())
    )
    service._rate_rows = lambda: ()
    priced = service._price(SimpleNamespace(attempt_id=AID, run_id=RID), raw, None)
    assert priced.accounting is Accounting.UNRECONCILED


def test_restart_after_durable_calls_creation_reads_the_journal_back(tmp_path, monkeypatch):
    adir = tmp_path / "attempts" / AID
    adir.mkdir(parents=True)
    j = _journal(adir)
    j.append(_row(0))
    j.append(_row(1))
    del j  # a new process: only the disk remains
    assert du.read_journal(adir, attempt_id=AID, run_id=RID) == (_row(0), _row(1))


# --- carry-forward 2: the qualification root ----------------------------------------------------


@pytest.fixture
def qw(tmp_path) -> QWorld:
    return QWorld(tmp_path)


def _qdir(qw: QWorld) -> Path:
    return q.qualification_dir(qw.root, qw.w.anchor)


def test_first_root_creation_is_durable_before_the_opening_event(qw, monkeypatch) -> None:
    qdir = _qdir(qw)
    spy = SyncSpy(monkeypatch, probe=qdir / q.MANIFEST_NAME)
    loaded = qw.open()
    assert loaded.qdir == qdir
    before_manifest = [p for p, manifest_existed in spy.calls if not manifest_existed]
    assert before_manifest[-2:] == [qdir, qdir.parent]  # the root, then its entry in its parent
    assert all(not manifest_existed for _, manifest_existed in spy.calls)


@pytest.mark.parametrize("which", ["parent", "root"])
def test_a_root_fsync_failure_opens_nothing(qw, monkeypatch, which) -> None:
    qdir = _qdir(qw)
    target = qdir.parent if which == "parent" else qdir
    SyncSpy(monkeypatch, fail=lambda p: p == target and qdir.exists())
    with pytest.raises(OSError, match="injected"):
        qw.open()
    monkeypatch.undo()
    assert not qdir.exists()  # nothing that could pass for an opened qualification
    with pytest.raises(q.QualificationError):
        q.read(qdir)
    with pytest.raises((q.QualificationError, q.QualificationRefused)):
        q.require_qualification_success(qw.root, qw.w.anchor)  # no false opening authority
    assert qw.open().state.opened is not None  # once the disk recovers it opens normally


def test_an_existing_root_is_refused_and_left_untouched(qw, monkeypatch) -> None:
    qdir = _qdir(qw)
    qdir.mkdir(parents=True)
    spy = SyncSpy(monkeypatch)
    with pytest.raises(q.QualificationRefused, match="already exists"):
        qw.open()
    assert spy.calls == [] and os.listdir(qdir) == []


def test_a_partially_created_root_never_masquerades_as_authoritative(qw) -> None:
    """A crash after the directory became durable but before the opening event was published
    leaves an empty root: it is not a qualification, grants nothing, and is never reopened over."""
    qdir = _qdir(qw)
    du.durable_directory(qdir, exist_ok=False)
    with pytest.raises(q.QualificationError):
        q.read(qdir)
    with pytest.raises((q.QualificationError, q.QualificationRefused)):
        q.require_qualification_success(qw.root, qw.w.anchor)
    with pytest.raises(q.QualificationRefused, match="already exists"):
        qw.open()


def test_restart_after_durable_root_creation_reads_the_same_qualification(qw) -> None:
    loaded = qw.open()
    again = q.read(loaded.qdir)  # a new process: only the disk remains
    assert again.raw == loaded.raw and again.state.freeze_sha256 == qw.w.anchor


def test_a_publication_failure_after_durable_creation_leaves_no_root(qw, monkeypatch) -> None:
    qdir = _qdir(qw)

    def failing(*a, **k):
        raise OSError("injected publication failure")

    monkeypatch.setattr(q, "_publish", failing)
    with pytest.raises(OSError, match="injected publication"):
        qw.open()
    assert not qdir.exists()


def test_open_with_an_unqualified_surface_creates_no_root(qw) -> None:
    with pytest.raises(q.QualificationRefused):
        q.open_qualification(qw.root, qw.w.campaign, surface=surface(families=()), at=qw.at())
    assert not _qdir(qw).exists()


# --- Repair 1, NB-3: rebuilds/ is durable before a binding can authorize a mutation --------------


def _rebuild_world(tmp_path: Path) -> tuple[CWorld, FakeBackend, xr.CampaignRebuild, str]:
    cw = CWorld(tmp_path / "rebuild")
    stop = cw.credential_stop()
    cw.write()
    backend = FakeBackend(cw)
    rebuild = xr.CampaignRebuild(
        campaign_dir=cw.campaign,
        repo_root=cw.w.root,
        backend=backend,
        topology_sha256=cw.topology_sha256,
        qualification_run_ids=cw.qrids,
        clock=clock_from(),
        new_id=ids(),
    )
    return cw, backend, rebuild, f"stop-{stop:06d}"  # the credential STOP's binding stem


def _journal_rebuild(monkeypatch, cw: CWorld, backend: FakeBackend) -> list[tuple]:
    """One ordered journal: every directory fsync (and whether rebuilds/ existed then), every
    write-once file creation in the rebuild core, and the physical mutation."""
    journal: list[tuple] = []
    rebuilds = cw.campaign / rb.REBUILDS_DIR
    real_sync, real_write = du.sync_directory, rb.write_once

    def sync(directory):
        journal.append(("sync", Path(directory), rebuilds.is_dir()))
        return real_sync(directory)

    def write(path, data):
        journal.append(("create", Path(path).name))
        return real_write(path, data)

    monkeypatch.setattr(du, "sync_directory", sync)
    monkeypatch.setattr(rb, "write_once", write)
    backend.on_rebuild = lambda: journal.append(("mutation",))
    return journal


def _assert_durable_before_binding(journal: list[tuple], cw: CWorld, stem: str) -> None:
    rebuilds = cw.campaign / rb.REBUILDS_DIR
    bind = journal.index(("create", f"{stem}.json"))
    before = journal[:bind]
    # 1-2: rebuilds/ exists and is fsynced itself; 3: then the campaign directory holding its entry
    own = before.index(("sync", rebuilds, True))
    parent = before.index(("sync", cw.campaign, True))
    assert own < parent
    # 4: the binding is created only after both; its own directory sync, then `started`, then the
    # mutation
    started = journal.index(("create", f"{stem}.started.json"))
    mutation = journal.index(("mutation",))
    assert bind < journal.index(("sync", rebuilds, True), bind) < started < mutation


def test_nb3_rebuilds_and_its_parent_entry_are_durable_before_the_binding(tmp_path, monkeypatch):
    cw, backend, rebuild, stem = _rebuild_world(tmp_path)
    journal = _journal_rebuild(monkeypatch, cw, backend)
    out = rebuild.run()
    assert out.result is RebuildResult.VERIFIED and backend.mutations == 1
    _assert_durable_before_binding(journal, cw, stem)


def test_nb3_an_existing_rebuilds_directory_is_made_durable_again_before_binding(
    tmp_path, monkeypatch
) -> None:
    """A rebuilds/ an earlier process created (its entry perhaps never made durable) is fsynced,
    with its parent, before anything is relied on inside it."""
    cw, backend, rebuild, stem = _rebuild_world(tmp_path)
    (cw.campaign / rb.REBUILDS_DIR).mkdir()
    journal = _journal_rebuild(monkeypatch, cw, backend)
    assert rebuild.run().result is RebuildResult.VERIFIED
    _assert_durable_before_binding(journal, cw, stem)


@pytest.mark.parametrize("which", ["rebuilds", "campaign"])
def test_nb3_a_rebuilds_fsync_failure_binds_nothing_and_never_mutates(
    tmp_path, monkeypatch, which
) -> None:
    cw, backend, rebuild, stem = _rebuild_world(tmp_path)
    rebuilds = cw.campaign / rb.REBUILDS_DIR
    target = rebuilds if which == "rebuilds" else cw.campaign
    real = du.sync_directory

    def failing(directory):  # only the syncs that precede any binding file
        if Path(directory) == target and not list(rebuilds.glob("*.json")):
            raise OSError(f"injected fsync failure on {Path(directory).name}")
        return real(directory)

    monkeypatch.setattr(du, "sync_directory", failing)
    with pytest.raises(OSError, match="injected"):
        rebuild.run()
    assert backend.mutations == 0  # no physical mutation can begin
    assert rb.read_bindings(cw.campaign) == ()  # nothing bound, nothing consumed
    monkeypatch.undo()
    offline_reader(monkeypatch)
    out = rebuild.run()  # once the disk recovers, the same authority binds once
    assert out.result is RebuildResult.VERIFIED and backend.mutations == 1
