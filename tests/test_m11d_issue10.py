"""Issue #10 (decision 0040, 2026-12-06 amendment): a `repair` failure review satisfies the
review boundary only while its commit is proved in the current HEAD (YES) and proved absent from
the failed attempt's own recorded qualified commit (NO). Commit ancestry is three-valued: UNKNOWN
(malformed, missing, unreadable) never proves either side. The rule is enforced when the review
is written and re-derived from git at every later status and admission scan.

Offline: real temporary git repositories and fake runners only; no provider, no cluster, no
credential."""

from __future__ import annotations

import os
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import safeops.tools.reader
from safeops.experiment import runner as runner_module
from safeops.experiment.qualification.bundle import persist
from safeops.experiment.smoke import accounting as A
from safeops.experiment.smoke import coordinator as C
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import protocol as S
from tests.m11b4b_fakes import COMMIT
from tests.m11b4c_fakes import SmokeRig, build_qualified, review
from tests.test_m6_tools import FakeReader
from tests.test_m9b2_loop import cluster

YES, NO, UNKNOWN = A.Relation.YES, A.Relation.NO, A.Relation.UNKNOWN
SHA_A, SHA_D = "a" * 40, "d" * 40


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "offline-placeholder-not-a-credential")

    def reader(cfg, phase):
        return FakeReader(cluster)

    monkeypatch.setattr(safeops.tools.reader, "Kubectl", reader)
    monkeypatch.setattr(runner_module, "Kubectl", reader)


@pytest.fixture(scope="module")
def qualified_m11c(tmp_path_factory):
    return build_qualified(tmp_path_factory)


@pytest.fixture
def rig(tmp_path, qualified_m11c):
    r = SmokeRig(tmp_path, qualified_m11c)
    r.declare()
    return r


# --- helpers --------------------------------------------------------------------------------------


def fail(rig) -> C.AttemptResult:
    from tests.m11b4c_fakes import fail_parse, no_action

    rig.mutate = fail_parse
    rig.script(no_action())
    result = rig.new_coordinator().attempt()
    rig.mutate = None
    assert not result.close.succeeded
    return result


def problems(rig) -> list[str]:
    c = rig.new_coordinator()
    return c.admission(c.scan(), c.surface())


def awaiting(rig) -> list[str]:
    return rig.new_coordinator().status()["awaiting_failure_review"]


def no_review_written(rig) -> bool:
    return not (rig.root / S.OWNER / "failure-review").exists()


def forge(rig, attempt_id: str, repair_commit: str):
    """A repair review written to disk past the coordinator (an old or hand-written record)."""
    record = _review(repair=repair_commit).model_copy(
        update={"attempt_id": attempt_id, "review_id": str(uuid.uuid4())}
    )
    path = rig.root / S.OWNER / "failure-review" / f"{record.review_id}.json"
    persist(record, path, E.OWNER_MODELS["failure-review"])
    return record


# --- a real git history ---------------------------------------------------------------------------


def git(repo: Path, *args: str, when: int | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    if when is not None:  # deterministic, increasing commit dates
        stamp = f"{1_700_000_000 + when * 1000} +0000"
        env |= {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false"]
    return subprocess.run(
        [*cmd, *args], cwd=repo, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture(scope="module")
def dag(tmp_path_factory) -> SimpleNamespace:
    """A real repository:

        A -- B -- C -- D ------- M        main (M merges the side branch)
              \\    \\           /
               \\    X          /         X: off C, never merged
                R1 -- R2 ------          side: off B, merged into M

    Commit dates increase in creation order: A B C D R1 R2 X M."""
    repo = tmp_path_factory.mktemp("dag")
    git(repo, "init", "-q", "-b", "main")
    out = {"repo": repo}
    for n, name in enumerate("ABCD", start=1):
        git(repo, "commit", "-q", "--allow-empty", "-m", name, when=n)
        out[name] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "-c", "side", out["B"])
    git(repo, "commit", "-q", "--allow-empty", "-m", "R1", when=5)
    out["R1"] = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--allow-empty", "-m", "R2", when=6)
    out["R2"] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "-c", "stray", out["C"])
    git(repo, "commit", "-q", "--allow-empty", "-m", "X", when=7)
    out["X"] = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "M", "side", when=8)
    out["M"] = git(repo, "rev-parse", "HEAD")
    return SimpleNamespace(**out)


def real(rig, dag, *, runner=subprocess.run) -> None:
    """The rig's coordinators read ancestry from the real repository, through the production
    primitive."""
    rig.relation = lambda a, d: C.commit_relation(a, d, dag.repo, runner=runner)


def fail_at(rig, commit: str) -> C.AttemptResult:
    rig.surface.source = (commit, True)
    return fail(rig)


# --- the tri-state primitive, directly ------------------------------------------------------------


class FakeGit:
    """A scripted git: a return code (or an exception) per call kind."""

    def __init__(self, *, cat_a=0, cat_d=0, merge=0) -> None:
        self.script = {"cat_a": cat_a, "cat_d": cat_d, "merge": merge}
        self.calls: list[list[str]] = []

    def __call__(self, args, **kw):
        self.calls.append(list(args))
        if args[1] == "cat-file":
            step = "cat_a" if args[3].startswith(SHA_A) else "cat_d"
        else:
            assert args[1:] == ["merge-base", "--is-ancestor", SHA_A, SHA_D]
            step = "merge"
        result = self.script[step]
        if isinstance(result, BaseException):
            raise result
        return SimpleNamespace(returncode=result, stdout="", stderr="")


def relation(git: FakeGit, a: str = SHA_A, d: str = SHA_D) -> A.Relation:
    return C.commit_relation(a, d, Path("."), runner=git)


def test_both_commits_proved_and_merge_base_0_is_yes() -> None:
    g = FakeGit()
    assert relation(g) is YES
    assert [c[1] for c in g.calls] == ["cat-file", "cat-file", "merge-base"]
    assert g.calls[0][3] == f"{SHA_A}^{{commit}}" and g.calls[1][3] == f"{SHA_D}^{{commit}}"


def test_both_commits_proved_and_merge_base_1_is_no() -> None:
    assert relation(FakeGit(merge=1)) is NO


@pytest.mark.parametrize("rc", [1, 128])
def test_an_ancestor_that_isn_t_a_readable_commit_is_unknown(rc) -> None:
    g = FakeGit(cat_a=rc, merge=1)
    assert relation(g) is UNKNOWN
    assert all(c[1] != "merge-base" for c in g.calls)


@pytest.mark.parametrize("rc", [1, 128])
def test_a_descendant_that_isn_t_a_readable_commit_is_unknown_never_no(rc) -> None:
    """merge-base exit 1 is a proved NO only after both objects are proved commits."""
    g = FakeGit(cat_d=rc, merge=1)
    assert relation(g) is UNKNOWN
    assert all(c[1] != "merge-base" for c in g.calls)


@pytest.mark.parametrize("rc", [2, 128, -9, 255, None, True, False, "1"])
def test_any_other_merge_base_result_is_unknown(rc) -> None:
    assert relation(FakeGit(merge=rc)) is UNKNOWN


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(["git"], 30),
        OSError("git missing"),
        subprocess.SubprocessError("boom"),
        RuntimeError("unexpected runner failure"),
    ],
    ids=["timeout", "oserror", "subprocesserror", "runtimeerror"],
)
@pytest.mark.parametrize("step", ["cat_a", "cat_d", "merge"])
def test_a_git_call_that_raises_is_unknown(exc, step) -> None:
    assert relation(FakeGit(**{step: exc})) is UNKNOWN


@pytest.mark.parametrize(
    "bad", ["a" * 39, "a" * 12, "a" * 41, "A" * 40, "g" * 40, " " + "a" * 39, "", None, 7]
)
def test_a_malformed_sha_on_either_side_is_unknown_without_any_git_call(bad) -> None:
    g = FakeGit()
    assert relation(g, a=bad) is UNKNOWN and relation(g, d=bad) is UNKNOWN
    assert g.calls == []


def test_the_primitive_reads_the_real_history(dag) -> None:
    def rel(a, d):
        return C.commit_relation(a, d, dag.repo)

    assert rel(dag.A, dag.D) is YES and rel(dag.C, dag.C) is YES  # equality counts
    assert rel(dag.D, dag.C) is NO and rel(dag.R2, dag.C) is NO and rel(dag.R2, dag.M) is YES
    assert rel(dag.X, dag.M) is NO  # older than M, never merged: dates prove nothing
    assert rel(dag.R1, dag.M) is YES and rel(dag.D, dag.R1) is NO
    assert rel("0" * 40, dag.M) is UNKNOWN and rel(dag.A, "0" * 40) is UNKNOWN  # missing
    assert rel(dag.A[:12], dag.M) is UNKNOWN and rel(dag.A.upper(), dag.M) is UNKNOWN
    tree = git(dag.repo, "rev-parse", f"{dag.A}^{{tree}}")
    assert rel(tree, dag.M) is UNKNOWN and rel(dag.A, tree) is UNKNOWN  # an object, not a commit


def test_relation_of_accepts_only_an_exact_yes_or_no() -> None:
    for answer in ("yes", "no", True, False, None, 0, 1, UNKNOWN):
        assert A.relation_of(lambda a, d, r=answer: r, SHA_A, SHA_D) is UNKNOWN

    def broken(a, d):
        raise OSError("git unavailable")

    assert A.relation_of(broken, SHA_A, SHA_D) is UNKNOWN
    assert A.relation_of(lambda a, d: YES, SHA_A, None) is UNKNOWN
    assert A.relation_of(lambda a, d: YES, "a" * 7, SHA_D) is UNKNOWN
    assert A.relation_of(lambda a, d: NO, SHA_A, SHA_D) is NO


# --- the predicate: only YES / NO holds -----------------------------------------------------------


def _review(disposition="repair", repair=SHA_A):
    return E.FailureReview(
        kind="m11d_failure_review",
        format_version=1,
        review_id=str(uuid.UUID(int=1, version=4)),
        at=datetime(2026, 12, 6, tzinfo=UTC),
        attempt_id=str(uuid.UUID(int=2, version=4)),
        disposition=disposition,
        repair_commit=repair if disposition == "repair" else None,
        reason=None if disposition == "repair" else "no repair is required",
    )


HEAD, FAILED = "e" * 40, "f" * 40


@pytest.mark.parametrize("to_head", [YES, NO, UNKNOWN])
@pytest.mark.parametrize("to_failed", [YES, NO, UNKNOWN])
def test_only_head_yes_and_failed_no_satisfies_a_repair_review(to_head, to_failed) -> None:
    answers = {HEAD: to_head, FAILED: to_failed}
    holds = A.repair_review_holds(_review(), FAILED, HEAD, lambda a, d: answers[d])
    assert holds is (to_head is YES and to_failed is NO)


def test_a_relation_that_raises_on_either_side_never_satisfies() -> None:
    def failed_breaks(a, d):
        if d == FAILED:
            raise subprocess.TimeoutExpired(["git"], 30)
        return YES

    def head_breaks(a, d):
        if d == HEAD:
            raise OSError("git unavailable")
        return NO

    assert not A.repair_review_holds(_review(), FAILED, HEAD, failed_breaks)
    assert not A.repair_review_holds(_review(), FAILED, HEAD, head_breaks)


def test_no_head_never_satisfies_a_repair_review() -> None:
    assert not A.repair_review_holds(_review(), FAILED, None, lambda a, d: YES if d else NO)


def test_no_repair_is_unchanged_whatever_git_says() -> None:
    def broken(a, d):
        raise AssertionError("no_repair never consults git")

    for head in (HEAD, None):
        assert A.repair_review_holds(_review("no_repair"), FAILED, head, broken) is True


# --- the required DAGs, end to end through the coordinator (real git) -----------------------------


@pytest.mark.parametrize("repair", ["A", "B", "C"])
def test_linear_a_repair_already_in_the_failed_attempt_is_refused(rig, dag, repair) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.D, True)
    with pytest.raises(C.SmokeRefused, match="already in the failed attempt"):
        review(rig, failed.attempt_id, "repair", repair_commit=getattr(dag, repair))
    assert no_review_written(rig) and awaiting(rig) == [failed.attempt_id]


def test_linear_a_repair_absent_from_the_failed_attempt_and_in_head_is_allowed(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.D, True)
    record = review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert record.repair_commit == dag.D
    assert awaiting(rig) == [] and problems(rig) == []


def test_a_merged_side_branch_repair_is_allowed(rig, dag) -> None:
    """No failed <= repair requirement: R2 branched from B, before the failed attempt's C."""
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    assert C.commit_relation(dag.R2, dag.C, dag.repo) is NO
    assert C.commit_relation(dag.R2, dag.M, dag.repo) is YES
    assert C.commit_relation(dag.C, dag.R2, dag.repo) is NO  # not built on the failed commit
    review(rig, failed.attempt_id, "repair", repair_commit=dag.R2)
    assert awaiting(rig) == [] and problems(rig) == []


def test_a_repair_absent_from_the_failed_attempt_but_not_in_head_is_refused(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    with pytest.raises(C.SmokeRefused, match="ancestor of the current HEAD"):
        review(rig, failed.attempt_id, "repair", repair_commit=dag.X)
    assert no_review_written(rig)
    forge(rig, failed.attempt_id, dag.X)  # and on disk it never holds either
    assert awaiting(rig) == [failed.attempt_id]


def test_a_repair_lost_from_a_later_head_stops_holding(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert awaiting(rig) == [] and problems(rig) == []
    rig.surface.source = (dag.R2, True)  # a HEAD whose history lacks D
    assert awaiting(rig) == [failed.attempt_id]
    assert any("failure review" in p for p in problems(rig))
    rig.script()
    with pytest.raises(C.SmokeRefused, match="failure review"):
        rig.new_coordinator().attempt()
    rig.surface.source = (dag.M, True)
    assert awaiting(rig) == []


def test_a_missing_repair_object_is_unknown_and_refused(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    ghost = "0123456789abcdef0123456789abcdef01234567"
    with pytest.raises(C.SmokeRefused, match=r"ancestor of the current HEAD \(unknown\)"):
        review(rig, failed.attempt_id, "repair", repair_commit=ghost)
    assert no_review_written(rig)


def test_a_missing_failed_commit_object_is_unknown_never_proof_of_absence(rig, dag) -> None:
    """The failed attempt's qualified commit isn't in this history: nothing is proved absent."""
    real(rig, dag)
    failed = fail_at(rig, COMMIT)  # a commit this repository doesn't hold
    rig.surface.source = (dag.M, True)
    assert C.commit_relation(dag.D, COMMIT, dag.repo) is UNKNOWN
    with pytest.raises(C.SmokeRefused, match=r"can't be proved \(unknown\)"):
        review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert no_review_written(rig)
    forge(rig, failed.attempt_id, dag.D)
    assert awaiting(rig) == [failed.attempt_id]


def _failing_on(target: str, exc: BaseException):
    """subprocess.run, except that the merge-base against ``target`` alone fails."""

    def runner(args, **kw):
        if args[1] == "merge-base" and args[-1] == target:
            raise exc
        return subprocess.run(args, **kw)

    return runner


@pytest.mark.parametrize(
    "exc",
    [subprocess.TimeoutExpired(["git"], 30), OSError("git unavailable")],
    ids=["timeout", "oserror"],
)
def test_only_the_failed_commit_relation_failing_is_unknown_and_refused(rig, dag, exc) -> None:
    """repair -> HEAD is a clean YES; only repair -> failed fails: never read as absence."""
    real(rig, dag, runner=_failing_on(dag.C, exc))
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    assert rig.relation(dag.D, dag.M) is YES and rig.relation(dag.D, dag.C) is UNKNOWN
    with pytest.raises(C.SmokeRefused, match=r"can't be proved \(unknown\)"):
        review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert no_review_written(rig)
    forge(rig, failed.attempt_id, dag.D)
    assert awaiting(rig) == [failed.attempt_id]


def test_a_merge_base_exit_above_one_on_the_failed_side_is_refused(rig, dag) -> None:
    def runner(args, **kw):
        if args[1] == "merge-base" and args[-1] == dag.C:
            return SimpleNamespace(returncode=128, stdout="", stderr="fatal")
        return subprocess.run(args, **kw)

    real(rig, dag, runner=runner)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    with pytest.raises(C.SmokeRefused, match=r"can't be proved \(unknown\)"):
        review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert no_review_written(rig)


def test_only_the_current_head_relation_failing_is_unknown_and_refused(rig, dag) -> None:
    real(rig, dag, runner=_failing_on(dag.M, OSError("git unavailable")))
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    assert rig.relation(dag.D, dag.C) is NO and rig.relation(dag.D, dag.M) is UNKNOWN
    with pytest.raises(C.SmokeRefused, match=r"ancestor of the current HEAD \(unknown\)"):
        review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert no_review_written(rig)
    forge(rig, failed.attempt_id, dag.D)
    assert awaiting(rig) == [failed.attempt_id]


def test_an_unreadable_head_refuses_a_repair_review(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (None, False)
    with pytest.raises(C.SmokeRefused, match="ancestor of the current HEAD"):
        review(rig, failed.attempt_id, "repair", repair_commit=dag.D)
    assert no_review_written(rig)


@pytest.mark.parametrize("sha", ["d" * 12, "z" * 40])
def test_a_malformed_repair_sha_is_refused_and_never_holds(rig, sha) -> None:
    failed = fail(rig)
    rig.land(SHA_D)
    with pytest.raises(C.SmokeRefused, match="full 40-hex"):
        review(rig, failed.attempt_id, "repair", repair_commit=sha)
    assert no_review_written(rig)
    assert not A.repair_review_holds(
        _review(repair=SHA_D).model_copy(update={"repair_commit": sha}),
        COMMIT,
        SHA_D,
        rig.relation,
    )


# --- creation and re-derivation agree; a fresh scan trusts nothing --------------------------------


def test_each_attempt_is_judged_against_its_own_qualified_commit(rig, dag) -> None:
    """Two failed attempts at C and then D: D repairs the first and can't repair the second."""
    real(rig, dag)
    first = fail_at(rig, dag.C)
    rig.surface.source = (dag.D, True)
    review(rig, first.attempt_id, "repair", repair_commit=dag.D)
    second = fail(rig)  # admitted at D, recorded at D
    assert rig.state().by_id()[second.attempt_id].opened.qualified_commit == dag.D
    rig.surface.source = (dag.M, True)
    with pytest.raises(C.SmokeRefused, match="already in the failed attempt"):
        review(rig, second.attempt_id, "repair", repair_commit=dag.D)
    forge(rig, second.attempt_id, dag.D)
    assert awaiting(rig) == [second.attempt_id]
    review(rig, second.attempt_id, "repair", repair_commit=dag.R2)
    assert awaiting(rig) == []


def test_a_forged_review_naming_the_failed_commit_never_holds_on_a_fresh_scan(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    forge(rig, failed.attempt_id, dag.C)
    fresh = rig.new_coordinator()
    assert fresh.status()["awaiting_failure_review"] == [failed.attempt_id]
    assert any("failure review" in p for p in fresh.admission(fresh.scan(), fresh.surface()))


def test_a_fresh_coordinator_reaches_the_same_result_from_disk_and_git(rig, dag) -> None:
    real(rig, dag)
    failed = fail_at(rig, dag.C)
    rig.surface.source = (dag.M, True)
    review(rig, failed.attempt_id, "repair", repair_commit=dag.R2)
    for _ in range(2):
        fresh = rig.new_coordinator()
        assert fresh.status()["awaiting_failure_review"] == []
        assert fresh.admission(fresh.scan(), fresh.surface()) == []
    stored = (rig.root / S.OWNER / "failure-review").glob("*.json")
    text = "".join(p.read_text() for p in stored)
    assert dag.R2 in text and "holds" not in text and "postdates" not in text  # no stored result


# --- no_repair is unchanged -----------------------------------------------------------------------


def test_no_repair_still_clears_the_review_by_itself(rig) -> None:
    failed = fail(rig)  # HEAD unchanged: still the failed attempt's own commit

    def broken(a, d):
        raise AssertionError("no_repair never consults git")

    rig.relation = broken
    review(rig, failed.attempt_id)
    assert awaiting(rig) == [] and problems(rig) == []
