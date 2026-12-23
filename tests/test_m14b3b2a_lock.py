"""M14B-3b-2a: the exclusive campaign operation lock and the campaign lock hierarchy (N-8;
decision 0047 §13, A19.6, A19.9). Offline: real processes and threads over tmp_path files only;
deterministic synchronization, no sleep."""

from __future__ import annotations

import ast
import threading
from pathlib import Path

import pytest
from m14b3b2a_fakes import other_process_holding

from safeops.experiment.campaign import oplock
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import qualify as qs
from safeops.experiment.campaign.execution import rebuild as er
from safeops.experiment.campaign.execution import wiring as wi

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def dirs(tmp_path) -> tuple[Path, Path]:
    campaign = tmp_path / "data" / "campaign" / "m14"
    campaign.mkdir(parents=True)
    return campaign, tmp_path / "data" / "qualification" / "m14"


# --- semantics -------------------------------------------------------------------------------


def test_the_campaign_lock_then_the_qualification_lock_succeeds(dirs) -> None:
    campaign, root = dirs
    with oplock.campaign_lock(campaign):
        assert oplock.campaign_lock_path(campaign).is_file()
        with oplock.qualification_lock(root, campaign_dir=campaign):
            assert [k for k, _ in oplock.held()] == [oplock.CAMPAIGN, oplock.QUALIFICATION]
            assert oplock.qualification_lock_path(root).is_file()
        assert not oplock.qualification_lock_path(root).exists()
    assert not oplock.campaign_lock_path(campaign).exists() and oplock.held() == ()


def test_the_lock_locations_are_deterministic(dirs) -> None:
    campaign, root = dirs
    assert oplock.campaign_lock_path(campaign) == campaign / ".campaign-operation.lock"
    assert oplock.qualification_lock_path(root) == root / ".qualification-operation.lock"


def test_the_qualification_lock_alone_is_refused_at_once(dirs) -> None:
    campaign, root = dirs
    with pytest.raises(oplock.LockOrderError):
        with oplock.qualification_lock(root, campaign_dir=campaign):
            pass
    assert not oplock.qualification_lock_path(root).exists() and oplock.held() == ()


def test_the_qualification_lock_needs_the_campaign_lock_of_its_own_campaign(dirs, tmp_path) -> None:
    campaign, root = dirs
    other = tmp_path / "other"
    other.mkdir()
    with oplock.campaign_lock(other):
        with pytest.raises(oplock.LockOrderError):
            with oplock.qualification_lock(root, campaign_dir=campaign):
                pass


def test_the_inverse_order_is_refused_without_waiting(dirs) -> None:
    """Qualification -> campaign: refused immediately (no lock ever waits, so nothing hangs)."""
    campaign, root = dirs
    with oplock.campaign_lock(campaign):
        with oplock.qualification_lock(root, campaign_dir=campaign):
            with pytest.raises(oplock.LockOrderError):
                with oplock.campaign_lock(campaign):
                    pass
            with pytest.raises(oplock.LockOrderError):  # another campaign: still inverse
                with oplock.campaign_lock(campaign.parent):
                    pass
    assert oplock.held() == ()


def test_an_already_held_lock_is_refused_explicitly(dirs) -> None:
    campaign, root = dirs
    with oplock.campaign_lock(campaign):
        with pytest.raises(oplock.LockAlreadyHeld):
            with oplock.campaign_lock(campaign):
                pass
        assert oplock.campaign_lock_path(campaign).is_file()  # the outer hold is intact
        with oplock.qualification_lock(root, campaign_dir=campaign):
            with pytest.raises(oplock.LockOrderError):
                with oplock.qualification_lock(root, campaign_dir=campaign):
                    pass
    assert not oplock.campaign_lock_path(campaign).exists()


@pytest.mark.parametrize("exc", [RuntimeError("boom"), KeyboardInterrupt()])
def test_an_exception_releases_every_lock(dirs, exc) -> None:
    campaign, root = dirs
    with pytest.raises(type(exc)):
        with oplock.campaign_lock(campaign):
            with oplock.qualification_lock(root, campaign_dir=campaign):
                raise exc
    assert not oplock.campaign_lock_path(campaign).exists()
    assert not oplock.qualification_lock_path(root).exists()
    assert oplock.held() == ()
    with oplock.campaign_lock(campaign):  # and it can be taken again
        pass


def test_a_left_lock_is_never_broken(dirs) -> None:
    """A lock left by a process that died stays: refused, untouched (no stale-lock break)."""
    campaign, _root = dirs
    path = oplock.campaign_lock_path(campaign)
    path.write_text("pid 1 left-by-a-dead-process\n")
    with pytest.raises(oplock.OperationLocked):
        with oplock.campaign_lock(campaign):
            pass
    assert path.read_text() == "pid 1 left-by-a-dead-process\n"


def test_release_never_removes_a_lock_it_does_not_own(dirs) -> None:
    campaign, _root = dirs
    path = oplock.campaign_lock_path(campaign)
    with oplock.campaign_lock(campaign):
        path.unlink()
        path.write_text("pid 2 someone-else\n")
    assert path.read_text() == "pid 2 someone-else\n"


def test_a_symlinked_lock_path_is_never_followed(dirs, tmp_path) -> None:
    campaign, _root = dirs
    target = tmp_path / "elsewhere"
    oplock.campaign_lock_path(campaign).symlink_to(target)
    with pytest.raises(oplock.OperationLocked):
        with oplock.campaign_lock(campaign):
            pass
    assert not target.exists()


# --- across processes and threads ------------------------------------------------------------


def test_another_process_holding_the_lock_refuses_this_one(dirs) -> None:
    campaign, root = dirs
    with other_process_holding(campaign):
        with pytest.raises(oplock.OperationLocked):
            with oplock.campaign_lock(campaign):
                pass
    with oplock.campaign_lock(campaign):  # released by the other process: free again
        pass


def test_two_processes_in_the_hierarchy_never_deadlock(dirs) -> None:
    """The other process holds campaign -> qualification; this one is refused at its first
    (outermost) acquisition, never blocked, and never holds the inner lock first."""
    campaign, root = dirs
    with other_process_holding(campaign, root):
        with pytest.raises(oplock.OperationLocked):
            with oplock.campaign_lock(campaign):
                pass
        with pytest.raises(oplock.LockOrderError):
            with oplock.qualification_lock(root, campaign_dir=campaign):
                pass
    with oplock.campaign_lock(campaign):
        with oplock.qualification_lock(root, campaign_dir=campaign):
            pass


def test_another_thread_is_refused_while_one_holds(dirs) -> None:
    campaign, _root = dirs
    seen: list[type] = []
    with oplock.campaign_lock(campaign):

        def other() -> None:
            try:
                with oplock.campaign_lock(campaign):
                    seen.append(type(None))
            except oplock.LockError as exc:
                seen.append(type(exc))

        t = threading.Thread(target=other)
        t.start()
        t.join(timeout=60)
        assert not t.is_alive()
    assert seen == [oplock.OperationLocked]


# --- production wiring ------------------------------------------------------------------------


QUALIFICATION_MUTATORS = ("open", "attempt", "recover", "review", "reconcile", "close_failed")


@pytest.mark.parametrize("name", QUALIFICATION_MUTATORS)
def test_every_qualification_mutator_takes_campaign_then_qualification(name) -> None:
    method = getattr(qs.QualificationService, name)
    assert getattr(method, "__campaign_lock__", None) == oplock.QUALIFICATION, name


def test_the_qualification_service_acquires_in_hierarchy_order(dirs, monkeypatch) -> None:
    campaign, root = dirs
    seen = []

    def fake_open(r, c, *, surface, at):
        seen.append(oplock.held())
        raise q.QualificationRefused("stop here")

    monkeypatch.setattr(q, "open_qualification", fake_open)
    svc = qs.QualificationService(
        root=root,
        campaign_dir=campaign,
        conditions=wi.ProcessConditions(lambda: None),
        surface=lambda: None,
        evidence=dict,
        replay_integrity=lambda *a: True,
        rate_rows=tuple,
    )
    with pytest.raises(q.QualificationRefused):
        svc.open()
    assert seen == [
        (
            (oplock.CAMPAIGN, oplock.campaign_lock_path(campaign)),
            (oplock.QUALIFICATION, oplock.qualification_lock_path(root)),
        )
    ]
    assert oplock.held() == () and not oplock.campaign_lock_path(campaign).exists()


def test_a_qualification_mutation_is_refused_while_another_process_operates(dirs) -> None:
    campaign, root = dirs
    svc = qs.QualificationService(
        root=root,
        campaign_dir=campaign,
        conditions=wi.ProcessConditions(lambda: None),
        surface=lambda: None,
        evidence=dict,
        replay_integrity=lambda *a: True,
        rate_rows=tuple,
    )
    with other_process_holding(campaign):
        with pytest.raises(oplock.OperationLocked):
            svc.open()
    assert not root.exists() or list(root.iterdir()) == []


def test_the_campaign_rebuild_and_opening_are_campaign_operations() -> None:
    assert getattr(er.CampaignRebuild.run, "__campaign_lock__", None) == oplock.CAMPAIGN
    from safeops.experiment.campaign import opening

    assert getattr(opening.open_campaign, "__campaign_lock__", None) == oplock.CAMPAIGN


def _production() -> list[Path]:
    return sorted((REPO / "safeops").rglob("*.py"))


def test_no_production_code_acquires_a_lock_outside_the_hierarchy_helpers() -> None:
    """Only oplock.py itself calls campaign_lock / qualification_lock; every other user goes
    through the decorators, which acquire campaign first. No campaign module takes the M11D
    smoke lock or the M11C family-run lock."""
    for path in _production():
        rel = path.relative_to(REPO).as_posix()
        tree = ast.parse(path.read_text(), filename=rel)
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                name = (
                    n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                )
                if name in ("campaign_lock", "qualification_lock", "_exclusive"):
                    assert rel == "safeops/experiment/campaign/oplock.py", rel
        if rel.startswith("safeops/experiment/campaign/"):
            text = path.read_text()
            assert "experiment.smoke" not in text and "qualification.state" not in text, rel


def test_the_qualification_decorator_takes_the_campaign_lock_first() -> None:
    tree = ast.parse((REPO / "safeops/experiment/campaign/oplock.py").read_text())
    (fn,) = [
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "qualification_operation"
    ]
    withs = [n for n in ast.walk(fn) if isinstance(n, ast.With)]
    calls = [w.items[0].context_expr.func.id for w in withs]
    assert calls == ["campaign_lock", "qualification_lock"]
    assert withs[1] in list(ast.walk(withs[0]))  # nested inside the campaign lock
