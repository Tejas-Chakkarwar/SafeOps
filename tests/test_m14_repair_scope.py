"""The M14 pre-freeze repair pass's scope (docs/decisions/0051; the owner's answers OQ-1 to OQ-21,
OQ-17 and OQ-20 above all; it does not amend Decision 0047):

- the repair inventory, exactly the owner-approved paths, held as data, with the frozen classifier's
  expectation for each (0047 §18-16);
- the M14 closure rebaseline (decision 0052; owner gate CL-1, rules R1-R4; OQ-17 (e)'s "separately
  reviewed, owner-approved M14 closure change"): the first-parent chain ff53152..HEAD begins with
  exactly one M14 closure commit, parent ff53152, with exactly the CL-1 paths (while it is
  uncommitted, the working-tree change against ff53152 matches those paths alone); after the
  closure commit neither later commits nor the working tree are read, so the rolling repair-scope
  rule constrains nothing, and M14's repair-scope regime ends;
- the closed IMAGEFIX-1 chain c913ebd..ff53152 (IMAGEFIX-1's rolling rule, now closed by R1: the
  IMAGEFIX-1 commit 8f907a1, parent c913ebd, exactly the IMAGEFIX-1 paths; then the image-lock
  commit ff53152, parent 8f907a1, exactly `A config/campaign-images.json` with valid content);
- the closed chain 4d5a778..c2dcfae (CI-FIX-1's rolling rule, now closed: the CI-fix commit, the
  Revision-6 commit and the CLAUDE.md commit, each pinned to its parent and its exact paths;
  LOCKFIX-1);
- the closed LOCKFIX-1 commit c2dcfae..2e82e2e (LOCKFIX-1's rolling rule, now closed: exactly the
  LOCKFIX-1 paths, pinned to its parent; PLATFIX-1);
- the closed PLATFIX-1 commit 2e82e2e..c913ebd (PLATFIX-1's rolling rule, now closed: exactly the
  PLATFIX-1 paths, pinned to its parent; IMAGEFIX-1), whose production change is the Chaos Mesh
  version reader and its one new constant only;
- IMAGEFIX-1's changes, now compared commit to commit (c913ebd -> 8f907a1; decision 0052):
  final_freeze.py only in `lock_from_observation`, testbed/Dockerfile only by the one
  `ARG SOURCE_DATE_EPOCH` line, config/desired_state.yaml only in its four testbed `image:` lines
  (amendment A1);
- the closed pin of the repair commit (9cc37b4..4d5a778: exactly the 33 repair paths; CI-FIX-1);
- the closed pin of Decision 0050's own commit (ffe2b7f..9cc37b4; MF-3);
- Gate v1 pinned by blob identity to 90c6e9d (0047 §1, §18), with the import closure re-derived;
  config/desired_state.yaml at its IMAGEFIX-1 blob (amendment A1), every other pin unchanged;
- component pins of the protected production files the repair touches (closed: 9cc37b4..4d5a778);
- the `campaign run --help` text names the do-nothing block (item 5).

Offline and static: git plumbing over the repository's own history, AST reads of its own sources."""

from __future__ import annotations

import ast
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

import m14b4b_pin
import pytest
from test_m14b2_freeze import NEUTRAL_GIT_OPTIONS, neutral_git_env

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO = Path(__file__).resolve().parent.parent
REPAIR_BASE = "9cc37b4ce5f42e80f8398419409762db16625bba"  # Decision 0050: the repair's parent
REPAIR_COMMIT = "4d5a7781929dbe83e2ee31d27ea1e453c590e1d0"  # the one repair commit (decision 0051)
CI_FIX_COMMIT = "2850aec0a20dc0602fc385703379635257afdee4"  # CI-FIX-1's one commit
REVISION_6_COMMIT = "72f260550cf72d07cdbaa0e72fac7db5cd6bd97c"  # Revision 6 [allow-design-change]
CLAUDE_MD_COMMIT = "c2dcfaeb96210331da561e0f22ea537e13882210"  # CLAUDE.md before the live steps
LOCKFIX_COMMIT = "2e82e2e414179ab3faf24a05859f0117ac347c0d"  # LOCKFIX-1's one commit
PLATFIX_COMMIT = "c913ebd4d8c1576c8df6eafdd5476b260913d159"  # PLATFIX-1's one commit
IMAGEFIX_COMMIT = "8f907a1349b7200a9ed152f9ba88345da6295bcb"  # IMAGEFIX-1's one commit
IMAGE_LOCK_COMMIT = "ff53152d64352696031ac544b241be4aba1e3314"  # the image-lock commit
# Decision 0052 (owner gate CL-1): the rolling test's baseline is the image-lock commit
# (IMAGEFIX-1's: c913ebd; PLATFIX-1's: 2e82e2e; LOCKFIX-1's: c2dcfae; CI-FIX-1's: 4d5a778).
BASE = IMAGE_LOCK_COMMIT
FFE2B7F = m14b4b_pin.B4B_CLOSURE  # M14B-4b closed
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"
DECISION_0051 = "docs/decisions/0051-m14-prefreeze-repair.md"

# --- the repair inventory (OQ-20; the owner's N-9 approval) ---------------------------------------
# (status, path). Sub-pass 1 landed these; sub-pass 2 (item 6, the freeze-time Git preflight tool)
# added its two paths, so PENDING_ITEM_6 is empty and REPAIR_PATHS is the whole inventory.
REPAIR_PATHS_LANDED: tuple[tuple[str, str], ...] = (
    ("M", ".github/workflows/ci.yml"),
    ("A", DECISION_0051),
    ("M", "safeops/cli.py"),
    ("M", "safeops/experiment/campaign/execution/checkout.py"),
    ("M", "safeops/experiment/campaign/execution/commands.py"),
    ("M", "safeops/experiment/campaign/execution/final_freeze.py"),
    ("M", "safeops/experiment/campaign/execution/production.py"),
    ("M", "safeops/experiment/campaign/execution/quarantine.py"),
    ("M", "safeops/experiment/campaign/opening.py"),
    ("M", "safeops/experiment/qualification/harness.py"),
    ("M", "safeops/experiment/records.py"),
    ("M", "safeops/experiment/source_tree.py"),
    ("A", "scripts/freeze_git_preflight.py"),
    ("M", "scripts/mutants.toml"),
    ("M", "tests/m14b4b_pin.py"),
    ("M", "tests/perfn1_pin.py"),
    ("M", "tests/test_m11b4b_invalidation.py"),
    ("A", "tests/test_m14_repair_git_isolation.py"),
    ("A", "tests/test_m14_repair_git_preflight.py"),
    ("A", "tests/test_m14_repair_scope.py"),
    ("M", "tests/test_m14b3b1_open.py"),
    ("M", "tests/test_m14b3b2a_repair2.py"),
    ("M", "tests/test_m14b3b2a_scope.py"),
    ("M", "tests/test_m14b3b2b1_scope.py"),
    ("M", "tests/test_m14b3b2b1_wiring.py"),
    ("M", "tests/test_m14b3b2b2_scope.py"),
    ("M", "tests/test_m14b4a2_scope.py"),
    ("M", "tests/test_m14b4a_qr_rv1.py"),
    ("M", "tests/test_m14b4b_final_freeze.py"),
    ("M", "tests/test_m14b4b_issue11.py"),
    ("M", "tests/test_m14b4b_scope.py"),
    ("M", "tests/test_m5_records.py"),
    ("M", "tests/test_perfn1_scope.py"),
)
PENDING_ITEM_6: tuple[tuple[str, str], ...] = ()
REPAIR_PATHS = REPAIR_PATHS_LANDED

# --- the CI-fix follow-up (owner ruling CI-FIX-1; decision 0051's CI-FIX-1 amendment) ------------
# The one commit after the repair commit that fixes hosted CI run 52123046117; exactly these paths.
CI_FIX_PATHS: tuple[tuple[str, str], ...] = (
    ("M", DECISION_0051),
    ("M", "tests/test_m14_repair_git_preflight.py"),
    ("M", "tests/test_m14_repair_scope.py"),
)

# --- the LOCKFIX-1 follow-up (owner ruling LOCKFIX-1; decision 0051's LOCKFIX-1 amendment) -------
# The one test-only commit after the CLAUDE.md commit, so that the image-lock commit passes
# `make test` (runbook refresh B-1); exactly these paths.
LOCKFIX_PATHS: tuple[tuple[str, str], ...] = (
    ("M", DECISION_0051),
    ("M", "tests/test_m14_repair_scope.py"),
    ("M", "tests/test_m14b2_freeze.py"),
    ("M", "tests/test_m14b3b1_integration.py"),
    ("M", "tests/test_m14b3b1_rebuild.py"),
)

# --- the PLATFIX-1 follow-up (owner ruling PLATFIX-1; decision 0048's PLATFIX-1 amendment) -------
# The one commit after the LOCKFIX-1 commit, before the image lock: the Chaos Mesh version reader
# must not count the chart's DNS server (live step 2); exactly these paths.
DECISION_0048 = "docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md"
PRODUCTION = "safeops/experiment/campaign/execution/production.py"
PLATFIX_PATHS: tuple[tuple[str, str], ...] = (
    ("M", DECISION_0048),
    ("M", PRODUCTION),
    ("M", "scripts/mutants.toml"),
    ("M", "tests/test_m14_repair_scope.py"),
    ("M", "tests/test_m14b4a2_od1.py"),
)

# --- the IMAGEFIX-1 follow-up (owner ruling IMAGEFIX-1 with amendment A1; decision 0051's
# IMAGEFIX-1 amendment) -------------------------------------------------------------------------
# The one commit after the PLATFIX-1 commit, before the image lock: reproducible built images, and
# the lock records each built image's manifest digest (live step 3); exactly these paths.
DESIRED_STATE = "config/desired_state.yaml"
FINAL_FREEZE = "safeops/experiment/campaign/execution/final_freeze.py"
DOCKERFILE = "testbed/Dockerfile"
IMAGEFIX_PATHS: tuple[tuple[str, str], ...] = (
    ("M", DESIRED_STATE),
    ("M", DECISION_0051),
    ("M", FINAL_FREEZE),
    ("M", "scripts/mutants.toml"),
    ("M", DOCKERFILE),
    ("M", "tests/test_m14_repair_scope.py"),
    ("M", "tests/test_m14b4b_final_freeze.py"),
)

# --- the M14 closure change (decision 0052; owner gate CL-1, rules R1-R4) ------------------------
# The one commit after the image-lock commit, after the campaign closed through B1's rules (OQ-17
# (e)): exactly these paths and statuses.
DECISION_0052 = "docs/decisions/0052-m14-campaign-closure.md"
CLOSURE_PATHS: tuple[tuple[str, str], ...] = (
    ("M", "CLAUDE.md"),
    ("M", "README.md"),
    ("A", DECISION_0052),
    ("M", "tests/test_m14_repair_scope.py"),
)
# IMAGEFIX-1's testbed content tag, as the IMAGEFIX-1 commit wrote it and the lock records it
IMAGEFIX_TESTBED_TAG = "safeops-testbed:53f1d04908d3"

# The frozen classifier's expectation for every approved path (0047 §18-16). cli.py is
# component-classified; its actual repair diff is checked separately.
CORE = "shared surface: the M14 campaign evidence core"
ALL_PATHS = {
    "safeops/experiment/campaign/execution/checkout.py": CORE,
    "safeops/experiment/campaign/execution/commands.py": CORE,
    "safeops/experiment/campaign/execution/final_freeze.py": CORE,
    "safeops/experiment/campaign/execution/production.py": CORE,
    "safeops/experiment/campaign/execution/quarantine.py": CORE,
    "safeops/experiment/campaign/opening.py": CORE,
    "safeops/experiment/qualification/harness.py": "shared surface: the qualification harness",
    "safeops/experiment/records.py": "shared surface: the V4 writer and its components",
    "safeops/experiment/source_tree.py": None,  # unclassified: every family
}


def test_the_inventory_is_the_owner_approved_33_paths() -> None:
    every = REPAIR_PATHS_LANDED + PENDING_ITEM_6
    paths = [p for _, p in every]
    assert len(paths) == len(set(paths)) == 33
    assert sum(s == "A" for s, _ in every) == 5
    assert sum(s == "M" for s, _ in every) == 28
    assert list(REPAIR_PATHS_LANDED) == sorted(REPAIR_PATHS_LANDED, key=lambda sp: sp[1])


def test_the_item_6_paths_have_landed() -> None:
    assert PENDING_ITEM_6 == ()
    for path in ("scripts/freeze_git_preflight.py", "tests/test_m14_repair_git_preflight.py"):
        assert ("A", path) in REPAIR_PATHS_LANDED
        assert (REPO / path).is_file(), path


@pytest.mark.parametrize("path", sorted(ALL_PATHS))
def test_every_production_repair_path_invalidates_c1_to_c4(path) -> None:
    reasons = V.classify(V.FileChange(path, "x = 1\n", "x = 2\n"))
    assert reasons
    assert frozenset().union(*(r.families for r in reasons)) == frozenset(FAMILY_ORDER)
    if ALL_PATHS[path] is not None:
        assert [r.why for r in reasons] == [ALL_PATHS[path]]


@pytest.mark.parametrize(
    "path",
    sorted(
        p
        for _, p in REPAIR_PATHS_LANDED + PENDING_ITEM_6
        if p not in ALL_PATHS and p != "safeops/cli.py"
    ),
)
def test_every_other_repair_path_is_classified_none(path) -> None:
    (reason,) = V.classify(V.FileChange(path, "x = 1\n", "x = 2\n"))
    assert reason.families == frozenset()
    assert reason.why.startswith("code M11C never exercised: ")


# --- the rolling protected-surface test (MF-3; OQ-17) ---------------------------------------------

MARKER = "[allow-design-change]"
DESIGN = "docs/safeops-design.md"
LOCK = "config/campaign-images.json"
REVISION_5_1_DESIGN_BLOB = "63dfe5ea93e943aa87e13f5444c5f9c637f3e812"  # final_freeze's constant
TEMPLATES = ("revision-6", "claude-md", "image-lock")  # OQ-17 (a): exactly this order, one each
LOCKFIX_START = 2  # LOCKFIX-1: after the LOCKFIX-1 commit, only TEMPLATES[2:] (the image lock)
PLATFIX_START = LOCKFIX_START  # PLATFIX-1: after the PLATFIX-1 commit, likewise only the image lock
IMAGEFIX_START = PLATFIX_START  # IMAGEFIX-1: after the IMAGEFIX-1 commit, likewise only the lock


@dataclass(frozen=True)
class Change:
    """One commit after BASE, or the pending working-tree change (message None)."""

    paths: tuple[tuple[str, str], ...]  # (status, path), sorted by path
    message: str | None = None
    design_blob: str | None = None  # the changed docs/safeops-design.md's new blob id
    lock_valid: bool | None = None  # the created lock parses under the campaign lock grammar


def template_of(change: Change) -> str | None:
    """The one later-commit template `change` matches (OQ-17 (b)), or None. A pending change's
    message is unknown: its marker is enforced at push by check_repo_policy.py."""
    if change.paths == (("M", DESIGN),):
        marked = change.message is None or MARKER in change.message
        if marked and change.design_blob not in (None, REVISION_5_1_DESIGN_BLOB):
            return "revision-6"
        return None
    if change.paths == (("M", "CLAUDE.md"),):
        return "claude-md"
    if change.paths == (("A", LOCK),) and change.lock_valid is True:
        return "image-lock"
    return None


def rolling_problems(
    first: tuple[tuple[str, str], ...],
    commits: list[Change],
    pending: Change | None,
    start: int = 0,
) -> list[str]:
    """Every violation of the allowlist, as a pure function of the history after a baseline.
    `first` is the first commit's exact (status, path) set; the later commits must then be
    TEMPLATES from index `start` on, in order, and nothing may follow the image-lock commit.
    CI-FIX-1's rule (after 4d5a778: the CI-fix commit, then TEMPLATES from 0) still holds on the
    closed chain 4d5a778..c2dcfae; LOCKFIX-1's rule (after c2dcfae: the LOCKFIX-1 commit, then
    TEMPLATES from LOCKFIX_START) holds on the closed c2dcfae..2e82e2e; PLATFIX-1's rule (after
    2e82e2e: the PLATFIX-1 commit, then TEMPLATES from PLATFIX_START) holds on the closed
    2e82e2e..c913ebd; IMAGEFIX-1's rule (after c913ebd: the IMAGEFIX-1 commit, then TEMPLATES
    from IMAGEFIX_START) holds on the closed c913ebd..ff53152 (decision 0052, R1; after BASE the
    M14 closure rule, `closure_problems`, applies instead); the self-tests of LOCKFIX-1's rule
    below exercise that same start. `commits` are the baseline's first-parent descendants, oldest
    first; `pending` is the working-tree change against HEAD
    (against the baseline while there is no commit), None when there is none."""
    expected = tuple(sorted(first, key=lambda sp: sp[1]))
    if not commits:
        if pending is None or pending.paths != expected:
            return ["the uncommitted candidate is not exactly the first commit's paths"]
        return []
    problems = []
    if commits[0].paths != expected:
        problems.append("commit 1 after the baseline does not change exactly the first paths")
    later = commits[1:]
    for i, change in enumerate(later, start):
        n = i - start + 2
        if i >= len(TEMPLATES):
            problems.append(f"commit {n} after the baseline follows the image-lock commit")
        elif template_of(change) != TEMPLATES[i]:
            problems.append(f"commit {n} after the baseline is not the {TEMPLATES[i]} commit")
    if pending is not None:
        i = start + len(later)
        if i >= len(TEMPLATES):
            problems.append("a working-tree change follows the image-lock commit")
        elif template_of(pending) != TEMPLATES[i]:
            problems.append(f"the working-tree change is not the {TEMPLATES[i]} change")
    return problems


def _git(*args: str, repo: Path = REPO) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.returncode == 0, (args, proc.stderr)
    return proc.stdout


def _name_status(text: str) -> tuple[tuple[str, str], ...]:
    rows = [line.split("\t") for line in text.splitlines() if line]
    return tuple(sorted(((s[0], p) for s, p in rows), key=lambda sp: sp[1]))


def _lock_valid(raw: bytes) -> bool:
    from safeops.experiment.campaign.freeze import FreezeError, parse_image_lock

    try:
        parse_image_lock(raw)
    except FreezeError:
        return False
    return True


def commit_change(repo: Path, c: str) -> Change:
    """The committed change `c` (against its first parent), as the rolling rule reads it."""
    paths = _name_status(
        _git("diff-tree", "--no-commit-id", "-r", "--no-renames", "--name-status", c, repo=repo)
    )
    names = {p for _, p in paths}
    return Change(
        paths=paths,
        message=_git("log", "-1", "--format=%B", c, repo=repo),
        design_blob=_git("rev-parse", f"{c}:{DESIGN}", repo=repo).strip()
        if DESIGN in names
        else None,
        lock_valid=_lock_valid(_git("show", f"{c}:{LOCK}", repo=repo).encode())
        if (("A", LOCK) in paths)
        else None,
    )


def first_parent_chain(repo: Path, base: str, head: str) -> list[str]:
    """The commits of base..head on the first-parent chain, oldest first."""
    return _git("rev-list", "--reverse", "--first-parent", f"{base}..{head}", repo=repo).split()


def collect(
    repo: Path, base: str, stop_at_first: bool = False
) -> tuple[list[Change], Change | None, list[str]]:
    """The commits after `base` (first parent, oldest first), the pending working-tree change, and
    the merge commits in `base..HEAD`, which the caller judges (the earlier rolling rules refused
    any; the M14 closure rule refuses one only as the closure commit itself, by its parent pin).
    With `stop_at_first` (decision 0052, R3): once a first commit after `base` exists, only that
    commit is read. No later commit is read, the working tree after it is not read (pending is
    None), and the merges are those in `base..<that commit>`; only the commit ids of the
    first-parent chain are listed, to find it. With no commit yet, the pending change is read
    against `base` as without it."""
    m14b4b_pin.require_commit(repo, base)
    _git("merge-base", "--is-ancestor", base, "HEAD", repo=repo)
    chain = first_parent_chain(repo, base, "HEAD")
    if stop_at_first and chain:
        merges = _git("rev-list", "--min-parents=2", f"{base}..{chain[0]}", repo=repo).split()
        return [commit_change(repo, chain[0])], None, merges
    merges = _git("rev-list", "--min-parents=2", f"{base}..HEAD", repo=repo).split()
    commits = [commit_change(repo, c) for c in chain]
    against = "HEAD" if commits else base
    rows = _name_status(_git("diff", "--name-status", "--no-renames", against, repo=repo))
    untracked = _git("ls-files", "--others", "--exclude-standard", "-z", repo=repo)
    rows = tuple(
        sorted(rows + tuple(("A", p) for p in untracked.split("\0") if p), key=lambda r: r[1])
    )
    pending = None
    if rows:
        names = {p for _, p in rows}
        pending = Change(
            paths=rows,
            design_blob=_git("hash-object", "--", DESIGN, repo=repo).strip()
            if DESIGN in names and (repo / DESIGN).is_file()
            else None,
            lock_valid=_lock_valid((repo / LOCK).read_bytes())
            if ("A", LOCK) in rows and (repo / LOCK).is_file()
            else None,
        )
    return commits, pending, merges


def closure_problems(
    first: tuple[tuple[str, str], ...],
    commits: list[Change],
    pending: Change | None,
) -> list[str]:
    """The M14 closure rule (decision 0052, R2 and R3), as a pure function of the history after the
    image-lock commit. Before any commit, the pending working-tree change must be exactly `first`'s
    (status, path) set; once there is a commit, the first one must be exactly `first`, and nothing
    after it, committed or pending, is constrained."""
    expected = tuple(sorted(first, key=lambda sp: sp[1]))
    if not commits:
        if pending is None or pending.paths != expected:
            return ["the uncommitted M14 closure candidate is not exactly the closure paths"]
        return []
    if commits[0].paths != expected:
        return ["commit 1 after the image-lock commit is not exactly the M14 closure paths"]
    return []


def closure_history_problems(
    repo: Path, base: str, first: tuple[tuple[str, str], ...]
) -> list[str]:
    """The M14 closure rule over `repo`'s real history after `base` (decision 0052, R2 and R3): the
    first commit on the first-parent chain (or, before it, the pending change) is exactly `first`,
    and that commit's only parent is `base` (which refuses a merge as the closure commit, and a
    closure-shaped commit reached only through a later merge). Nothing after it is read
    (`collect(..., stop_at_first=True)`)."""
    commits, pending, _merges = collect(repo, base, stop_at_first=True)
    problems = closure_problems(first, commits, pending)
    if commits:
        closure = first_parent_chain(repo, base, "HEAD")[0]
        problems += closed_commit_problems(repo, base, closure, first)
    return problems


def test_the_history_after_ff53152_is_the_m14_closure_commit_then_unconstrained() -> None:
    """R2 and R3: the first commit after ff53152 is the M14 closure commit, parent ff53152, exactly
    the CL-1 paths (or, while it is uncommitted, the working-tree change has exactly those paths);
    nothing after it, committed or pending, is read. A merge is refused only as the closure commit
    itself (its only parent is ff53152)."""
    assert closure_history_problems(REPO, BASE, CLOSURE_PATHS) == []


def test_the_closure_paths_are_the_owner_rulings() -> None:
    """Owner gate CL-1 (c) allows exactly these four paths, with these statuses."""
    assert CLOSURE_PATHS == (
        ("M", "CLAUDE.md"),
        ("M", "README.md"),
        ("A", "docs/decisions/0052-m14-campaign-closure.md"),
        ("M", "tests/test_m14_repair_scope.py"),
    )
    assert list(CLOSURE_PATHS) == sorted(CLOSURE_PATHS, key=lambda sp: sp[1])


# --- the closed IMAGEFIX-1 chain c913ebd..ff53152 (decision 0052, R1) -----------------------------


def test_the_imagefix_1_commit_changed_exactly_its_paths() -> None:
    assert closed_commit_problems(REPO, PLATFIX_COMMIT, IMAGEFIX_COMMIT, IMAGEFIX_PATHS) == []


def test_the_image_lock_commit_created_exactly_the_lock() -> None:
    assert closed_commit_problems(REPO, IMAGEFIX_COMMIT, IMAGE_LOCK_COMMIT, (("A", LOCK),)) == []
    assert commit_change(REPO, IMAGE_LOCK_COMMIT).lock_valid is True


def test_the_closed_imagefix_1_chain_is_imagefix_1_then_the_image_lock_under_imagefix_1() -> None:
    m14b4b_pin.require_commit(REPO, IMAGE_LOCK_COMMIT)
    assert first_parent_chain(REPO, PLATFIX_COMMIT, IMAGE_LOCK_COMMIT) == [
        IMAGEFIX_COMMIT,
        IMAGE_LOCK_COMMIT,
    ]
    assert (
        _git("rev-list", "--min-parents=2", f"{PLATFIX_COMMIT}..{IMAGE_LOCK_COMMIT}").split() == []
    )
    changes = [commit_change(REPO, c) for c in (IMAGEFIX_COMMIT, IMAGE_LOCK_COMMIT)]
    assert template_of(changes[1]) == "image-lock"
    assert rolling_problems(IMAGEFIX_PATHS, changes, None, IMAGEFIX_START) == []


def test_the_imagefix_paths_are_the_owner_rulings() -> None:
    """IMAGEFIX-1 with amendment A1 allows exactly these seven paths: the Dockerfile, the lock
    writer and its tests, the mutants, this test, decision 0051's amendment and, under A1, the
    regenerated desired state."""
    assert [p for _, p in IMAGEFIX_PATHS] == sorted(
        (
            "config/desired_state.yaml",
            "docs/decisions/0051-m14-prefreeze-repair.md",
            "safeops/experiment/campaign/execution/final_freeze.py",
            "scripts/mutants.toml",
            "testbed/Dockerfile",
            "tests/test_m14_repair_scope.py",
            "tests/test_m14b4b_final_freeze.py",
        )
    )
    assert {s for s, _ in IMAGEFIX_PATHS} == {"M"}
    assert TEMPLATES[IMAGEFIX_START:] == ("image-lock",)


def imagefix_final_freeze_changes(repo: Path, before: str, after: str) -> set[str]:
    """The top-level components of final_freeze.py that differ between the two fixed commits
    `before` and `after` (never the working tree; decision 0052)."""
    base = _top_level(m14b4b_pin.history_text(repo, before, FINAL_FREEZE))
    now = _top_level(m14b4b_pin.history_text(repo, after, FINAL_FREEZE))
    return {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)}


def imagefix_dockerfile_problems(repo: Path, before: str, after: str) -> list[str]:
    """testbed/Dockerfile at `after` against `before` (two fixed commits, never the working tree):
    a problem unless `after` is `before` plus one `ARG SOURCE_DATE_EPOCH` line right after the
    one `FROM ... AS base` line."""
    base = m14b4b_pin.history_text(repo, before, DOCKERFILE).splitlines(True)
    now = m14b4b_pin.history_text(repo, after, DOCKERFILE).splitlines(True)
    at = [i for i, line in enumerate(base) if re.fullmatch(r"FROM \S+ AS base\n", line)]
    if len(at) != 1:
        return [f"{before[:7]}'s Dockerfile has {len(at)} base stages, not one"]
    if now != base[: at[0] + 1] + ["ARG SOURCE_DATE_EPOCH\n"] + base[at[0] + 1 :]:
        return [f"{after[:7]}'s Dockerfile is not {before[:7]}'s plus the SOURCE_DATE_EPOCH line"]
    return []


def imagefix_desired_state_changes(repo: Path, before: str, after: str) -> list[tuple[str, str]]:
    """The (before, after) line pairs in which config/desired_state.yaml differs between the two
    fixed commits `before` and `after` (never the working tree); both have the same line count."""
    base = m14b4b_pin.history_text(repo, before, DESIRED_STATE).splitlines(True)
    now = m14b4b_pin.history_text(repo, after, DESIRED_STATE).splitlines(True)
    assert len(now) == len(base)
    return [(b, n) for b, n in zip(base, now, strict=True) if b != n]


def test_imagefix_1_changes_final_freeze_only_in_the_lock_writer() -> None:
    """IMAGEFIX-1 changed final_freeze.py only in `lock_from_observation` (with its docstring): a
    closed pin comparing the two fixed commits c913ebd and 8f907a1 (decision 0052)."""
    changes = imagefix_final_freeze_changes(REPO, PLATFIX_COMMIT, IMAGEFIX_COMMIT)
    assert changes == {"lock_from_observation"}


def test_imagefix_1_adds_only_the_source_date_epoch_line_to_the_dockerfile() -> None:
    """Every RUN step sees the build's SOURCE_DATE_EPOCH through one ARG in the base stage, which
    the testbed and loadgen stages inherit; nothing else in the Dockerfile changed (c913ebd ->
    8f907a1, a closed pin; decision 0052)."""
    assert imagefix_dockerfile_problems(REPO, PLATFIX_COMMIT, IMAGEFIX_COMMIT) == []


def test_imagefix_1_changes_the_desired_state_only_in_its_four_testbed_image_lines() -> None:
    """Amendment A1: config/desired_state.yaml at 8f907a1 differs from c913ebd in exactly its four
    testbed `image:` lines, each IMAGEFIX-1's testbed content tag, which the image-lock commit's
    lock records (a closed pin; decision 0052)."""
    changed = imagefix_desired_state_changes(REPO, PLATFIX_COMMIT, IMAGEFIX_COMMIT)
    assert len(changed) == 4
    assert {b for b, _ in changed} == {"      image: safeops-testbed:f94176c42488\n"}
    assert {n for _, n in changed} == {f"      image: {IMAGEFIX_TESTBED_TAG}\n"}
    lock = m14b4b_pin.history_text(REPO, IMAGE_LOCK_COMMIT, LOCK)
    assert f'"docker.io/library/{IMAGEFIX_TESTBED_TAG}":' in lock


def test_the_platfix_paths_are_the_owner_rulings() -> None:
    """PLATFIX-1 allows exactly these five paths: the reader, the reader's tests, the mutants, this
    test and decision 0048's amendment."""
    assert [p for _, p in PLATFIX_PATHS] == sorted(
        (
            "docs/decisions/0048-m14b4a2-do-nothing-record-and-execution.md",
            "safeops/experiment/campaign/execution/production.py",
            "scripts/mutants.toml",
            "tests/test_m14_repair_scope.py",
            "tests/test_m14b4a2_od1.py",
        )
    )
    assert {s for s, _ in PLATFIX_PATHS} == {"M"}
    assert TEMPLATES[PLATFIX_START:] == ("image-lock",)


def test_platfix_1_changes_production_only_in_the_chaos_mesh_reader() -> None:
    """PLATFIX-1 changed production.py only in `running_chaos_mesh_version` and its one new
    constant, `CHAOS_MESH_UNVERSIONED` (a closed pin, 2e82e2e..c913ebd; IMAGEFIX-1)."""
    base = _top_level(m14b4b_pin.history_text(REPO, LOCKFIX_COMMIT, PRODUCTION))
    now = _top_level(m14b4b_pin.history_text(REPO, PLATFIX_COMMIT, PRODUCTION))
    changed = {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)}
    assert changed == {"CHAOS_MESH_UNVERSIONED", "running_chaos_mesh_version"}


def test_the_lockfix_paths_are_the_owner_rulings() -> None:
    """LOCKFIX-1 allows exactly these five paths: the three tests' lock assertions, this test and
    decision 0051's amendment."""
    assert [p for _, p in LOCKFIX_PATHS] == sorted(
        (
            "docs/decisions/0051-m14-prefreeze-repair.md",
            "tests/test_m14_repair_scope.py",
            "tests/test_m14b2_freeze.py",
            "tests/test_m14b3b1_integration.py",
            "tests/test_m14b3b1_rebuild.py",
        )
    )
    assert {s for s, _ in LOCKFIX_PATHS} == {"M"}
    assert TEMPLATES[LOCKFIX_START:] == ("image-lock",)


def test_the_ci_fix_paths_are_the_owner_rulings() -> None:
    """CI-FIX-1 allows exactly these three paths, plus scripts/mutants.toml only if a kill node or
    match text had to follow the test changes (none had to)."""
    assert [p for _, p in CI_FIX_PATHS] == sorted(
        (
            "docs/decisions/0051-m14-prefreeze-repair.md",
            "tests/test_m14_repair_git_preflight.py",
            "tests/test_m14_repair_scope.py",
        )
    )
    assert {s for s, _ in CI_FIX_PATHS} == {"M"}


def repair_text(rel: str) -> str:
    """`rel` as the repair left it: at the repair commit (a closed pin; CI-FIX-1)."""
    return m14b4b_pin.history_text(REPO, REPAIR_COMMIT, rel)


# --- the closed pin of the repair commit (owner ruling CI-FIX-1) ---------------------------------


def closed_commit_problems(
    repo: Path, parent: str, commit: str, expected: tuple[tuple[str, str], ...]
) -> list[str]:
    """`commit` against the fixed `parent`: `parent` is its only parent, and it changes exactly
    `expected` (status, path), renames not followed."""
    m14b4b_pin.require_commit(repo, parent)
    m14b4b_pin.require_commit(repo, commit)
    problems = []
    parents = _git("rev-list", "--parents", "-n", "1", commit, repo=repo).split()[1:]
    if parents != [parent]:
        problems.append(f"{commit[:7]}'s parents are {[p[:7] for p in parents]}, not {parent[:7]}")
    rows = _git("diff-tree", "-r", "--no-renames", "--name-status", parent, commit, repo=repo)
    if _name_status(rows) != tuple(sorted(expected, key=lambda sp: sp[1])):
        problems.append(f"{parent[:7]}..{commit[:7]} does not change exactly the expected paths")
    return problems


def test_the_repair_commit_changed_exactly_the_33_repair_paths() -> None:
    assert len(REPAIR_PATHS) == 33
    assert closed_commit_problems(REPO, REPAIR_BASE, REPAIR_COMMIT, REPAIR_PATHS) == []


# --- the closed chain 4d5a778..c2dcfae (owner ruling LOCKFIX-1) ----------------------------------

CLOSED_CHAIN = (  # (parent, commit, exact paths): CI-FIX-1's rolling rule, now closed
    (REPAIR_COMMIT, CI_FIX_COMMIT, CI_FIX_PATHS),
    (CI_FIX_COMMIT, REVISION_6_COMMIT, (("M", DESIGN),)),
    (REVISION_6_COMMIT, CLAUDE_MD_COMMIT, (("M", "CLAUDE.md"),)),
)


@pytest.mark.parametrize(("parent", "commit", "expected"), CLOSED_CHAIN)
def test_each_closed_chain_commit_changed_exactly_its_paths(parent, commit, expected) -> None:
    assert closed_commit_problems(REPO, parent, commit, expected) == []


def test_the_closed_chain_is_the_ci_fix_then_revision_6_and_claude_md_under_ci_fix_1() -> None:
    m14b4b_pin.require_commit(REPO, CLAUDE_MD_COMMIT)
    assert first_parent_chain(REPO, REPAIR_COMMIT, CLAUDE_MD_COMMIT) == [
        c for _, c, _ in CLOSED_CHAIN
    ]
    assert _git("rev-list", "--min-parents=2", f"{REPAIR_COMMIT}..{CLAUDE_MD_COMMIT}").split() == []
    changes = [commit_change(REPO, c) for _, c, _ in CLOSED_CHAIN]
    assert [template_of(c) for c in changes[1:]] == ["revision-6", "claude-md"]
    assert rolling_problems(CI_FIX_PATHS, changes, None) == []


# --- the closed LOCKFIX-1 commit c2dcfae..2e82e2e (owner ruling PLATFIX-1) ------------------------


def test_the_lockfix_1_commit_changed_exactly_its_paths() -> None:
    assert closed_commit_problems(REPO, CLAUDE_MD_COMMIT, LOCKFIX_COMMIT, LOCKFIX_PATHS) == []


def test_the_closed_lockfix_1_chain_is_the_lockfix_1_commit_under_lockfix_1() -> None:
    m14b4b_pin.require_commit(REPO, LOCKFIX_COMMIT)
    assert first_parent_chain(REPO, CLAUDE_MD_COMMIT, LOCKFIX_COMMIT) == [LOCKFIX_COMMIT]
    assert (
        _git("rev-list", "--min-parents=2", f"{CLAUDE_MD_COMMIT}..{LOCKFIX_COMMIT}").split() == []
    )
    assert (
        rolling_problems(LOCKFIX_PATHS, [commit_change(REPO, LOCKFIX_COMMIT)], None, LOCKFIX_START)
        == []
    )


# --- the closed PLATFIX-1 commit 2e82e2e..c913ebd (owner ruling IMAGEFIX-1) -----------------------


def test_the_platfix_1_commit_changed_exactly_its_paths() -> None:
    assert closed_commit_problems(REPO, LOCKFIX_COMMIT, PLATFIX_COMMIT, PLATFIX_PATHS) == []


def test_the_closed_platfix_1_chain_is_the_platfix_1_commit_under_platfix_1() -> None:
    m14b4b_pin.require_commit(REPO, PLATFIX_COMMIT)
    assert first_parent_chain(REPO, LOCKFIX_COMMIT, PLATFIX_COMMIT) == [PLATFIX_COMMIT]
    assert _git("rev-list", "--min-parents=2", f"{LOCKFIX_COMMIT}..{PLATFIX_COMMIT}").split() == []
    assert (
        rolling_problems(PLATFIX_PATHS, [commit_change(REPO, PLATFIX_COMMIT)], None, PLATFIX_START)
        == []
    )


# --- self-tests of the pure rolling function (killed mutants M14R-7 to M14R-11) -------------------

REPAIR = (("M", "a.py"), ("A", "b.py"))
REV6 = Change(((("M", DESIGN)),), message=f"docs: Revision 6\n\n{MARKER}\n", design_blob="1" * 40)
CLAUDE = Change((("M", "CLAUDE.md"),), message="docs: CLAUDE.md after the freeze\n")
LOCKC = Change((("A", LOCK),), message="config: campaign image lock\n", lock_valid=True)
REPAIRC = Change(REPAIR, message="fix: M14 pre-freeze repair\n")
PA = Change((("A", "docs/decisions/0052-x.md"),), message="docs: a new decision\n")


@pytest.mark.parametrize(
    "commits",
    [
        [REPAIRC],
        [REPAIRC, REV6],
        [REPAIRC, REV6, CLAUDE],
        [REPAIRC, REV6, CLAUDE, LOCKC],
    ],
)
def test_the_allowed_sequences_pass(commits) -> None:
    assert rolling_problems(REPAIR, commits, None) == []


@pytest.mark.parametrize(
    ("commits", "pending"),
    [
        ([REPAIRC], REV6),
        ([REPAIRC, REV6], CLAUDE),
        ([REPAIRC, REV6, CLAUDE], LOCKC),
        ([], Change(REPAIR)),
    ],
)
def test_one_pending_change_matching_the_next_template_passes(commits, pending) -> None:
    pending = Change(pending.paths, None, pending.design_blob, pending.lock_valid)
    assert rolling_problems(REPAIR, commits, pending) == []


def _rev6(message: str = f"x\n{MARKER}\n", blob: str = "1" * 40) -> Change:
    return Change((("M", DESIGN),), message=message, design_blob=blob)


FORBIDDEN = {
    "repair-extra-path": [Change(REPAIR + (("M", "c.py"),))],
    "repair-missing-path": [Change(REPAIR[:1])],
    "repair-wrong-status": [Change((("M", "a.py"), ("M", "b.py")))],
    "design-without-marker": [REPAIRC, _rev6(message="docs: Revision 6\n")],
    "design-still-revision-5-1": [REPAIRC, _rev6(blob=REVISION_5_1_DESIGN_BLOB)],
    "design-added": [REPAIRC, Change((("A", DESIGN),), message=MARKER, design_blob="1" * 40)],
    "design-with-extra-path": [
        REPAIRC,
        Change((("M", "CLAUDE.md"), ("M", DESIGN)), message=MARKER, design_blob="1" * 40),
    ],
    "claude-first": [REPAIRC, CLAUDE],
    "lock-first": [REPAIRC, LOCKC],
    "lock-before-claude": [REPAIRC, REV6, LOCKC],
    "claude-twice": [REPAIRC, REV6, CLAUDE, CLAUDE],
    "design-twice": [REPAIRC, REV6, REV6],
    "lock-modified": [REPAIRC, REV6, CLAUDE, Change((("M", LOCK),), lock_valid=True)],
    "lock-deleted": [REPAIRC, REV6, CLAUDE, Change((("D", LOCK),))],
    "lock-invalid-content": [REPAIRC, REV6, CLAUDE, Change((("A", LOCK),), lock_valid=False)],
    "lock-with-extra-path": [
        REPAIRC,
        REV6,
        CLAUDE,
        Change((("A", LOCK), ("M", "README.md")), lock_valid=True),
    ],
    "claude-with-extra-path": [REPAIRC, REV6, Change((("M", "CLAUDE.md"), ("M", "x.py")))],
    "claude-added": [REPAIRC, REV6, Change((("A", "CLAUDE.md"),))],
    "a-fourth-commit": [REPAIRC, REV6, CLAUDE, LOCKC, CLAUDE],
    "pa-new-decision-second": [REPAIRC, PA],
    "pa-new-decision-third": [REPAIRC, REV6, PA],
    "pa-new-decision-fourth": [REPAIRC, REV6, CLAUDE, PA],
    "pa-new-decision-after-lock": [REPAIRC, REV6, CLAUDE, LOCKC, PA],
    "empty-commit": [REPAIRC, Change(())],
}


@pytest.mark.parametrize("name", sorted(FORBIDDEN))
def test_every_forbidden_history_fails(name) -> None:
    assert rolling_problems(REPAIR, FORBIDDEN[name], None), name


@pytest.mark.parametrize(
    ("commits", "pending"),
    [
        ([], None),
        ([], Change(REPAIR[:1])),
        ([REPAIRC], CLAUDE),
        ([REPAIRC], LOCKC),
        ([REPAIRC], PA),
        ([REPAIRC], Change((("M", DESIGN),), design_blob=REVISION_5_1_DESIGN_BLOB)),
        ([REPAIRC, REV6], Change((("M", "CLAUDE.md"), ("M", "y.py")))),
        ([REPAIRC, REV6, CLAUDE], Change((("A", LOCK),), lock_valid=False)),
        ([REPAIRC, REV6, CLAUDE], Change((("M", LOCK),), lock_valid=True)),
    ],
)
def test_a_pending_change_not_matching_the_next_template_fails(commits, pending) -> None:
    assert rolling_problems(REPAIR, commits, pending)


AFTER_LOCK = {
    "empty": Change(()),
    "revision-6-shaped": REV6,
    "claude-md-shaped": CLAUDE,
    "lock-shaped": LOCKC,
    "a-decision": PA,
    "a-production-file": Change((("M", "safeops/cli.py"),)),
    "the-repair-paths-again": Change(REPAIR),
}


@pytest.mark.parametrize("name", sorted(AFTER_LOCK))
def test_any_commit_after_the_image_lock_commit_fails_whatever_it_contains(name) -> None:
    """OQ-17 (e): no automatic post-campaign transition exists; only a separately reviewed,
    owner-approved M14 closure change may move past the rolling test."""
    done = [REPAIRC, REV6, CLAUDE, LOCKC]
    assert rolling_problems(REPAIR, [*done, AFTER_LOCK[name]], None), name
    pending = Change(AFTER_LOCK[name].paths, None, "1" * 40, True)
    if pending.paths:
        assert rolling_problems(REPAIR, done, pending), name


def test_the_design_constant_is_final_freezes() -> None:
    from safeops.experiment.campaign.execution import final_freeze

    assert final_freeze.REVISION_5_1_DESIGN_BLOB == REVISION_5_1_DESIGN_BLOB


# --- the real git plumbing, in a disposable repository --------------------------------------------


def _lock_bytes() -> bytes:
    from safeops.experiment.campaign.freeze import IMAGE_LOCK_SCHEMA_VERSION, canonical_bytes

    images = {"docker.io/library/postgres:16-alpine": "sha256:" + "a" * 64}
    return canonical_bytes({"images": images, "schema_version": IMAGE_LOCK_SCHEMA_VERSION})


def _commit(repo: Path, message: str, *args: str) -> None:
    _git(*args, repo=repo) if args else None
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false",
         "commit", "-q", "--allow-empty", "-m", message, repo=repo)  # fmt: skip


def _disposable_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "r"
    repo.mkdir()
    _git("init", "-q", "-b", "main", repo=repo)
    for rel in ("a.py", DESIGN, "CLAUDE.md"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(f"{rel}\n")
    (repo / "config").mkdir()
    _git("add", "-A", repo=repo)
    _commit(repo, "base")
    return repo, _git("rev-parse", "HEAD", repo=repo).strip()


@pytest.fixture
def disposable(tmp_path) -> tuple[Path, str]:
    return _disposable_repo(tmp_path)


@pytest.fixture
def neutral_disposable(tmp_path, monkeypatch) -> tuple[Path, str]:
    """`disposable` with the lock helper's neutral Git (tests/test_m14b2_freeze.py) while the test
    runs: every `_git` command (the fixture's, `_commit`'s and `collect`'s) and every
    `m14b4b_pin.require_commit` `cat-file -e` (through `collect`) take its options, and every Git
    process its environment: no system, global or XDG Git configuration, no user-level excludes or
    attributes file, and without the inherited location and configuration variables (LOCKFIX-1;
    issue #12's pattern is not repeated). Outside the test both are as before."""
    env = neutral_git_env()
    for name in set(os.environ) - set(env):
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    plain = _git
    monkeypatch.setitem(
        globals(), "_git", lambda *args, repo=REPO: plain(*NEUTRAL_GIT_OPTIONS, *args, repo=repo)
    )
    pin_git = m14b4b_pin._git
    monkeypatch.setattr(
        m14b4b_pin, "_git", lambda repo, *args: pin_git(repo, *NEUTRAL_GIT_OPTIONS, *args)
    )
    return _disposable_repo(tmp_path)


def test_the_plumbing_reads_the_allowed_sequence_and_refuses_what_follows(disposable) -> None:
    repo, base = disposable
    (repo / "a.py").write_text("changed\n")
    (repo / "b.py").write_text("new\n")
    commits, pending, merges = collect(repo, base)
    assert not commits and pending.paths == REPAIR and merges == []
    assert rolling_problems(REPAIR, commits, pending) == []
    _git("add", "-A", repo=repo)
    _commit(repo, "fix: the repair")
    (repo / DESIGN).write_text("Revision 6\n")
    commits, pending, _ = collect(repo, base)
    assert rolling_problems(REPAIR, commits, pending) == []  # the pending Revision 6
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: Revision 6 (no marker)")
    commits, pending, _ = collect(repo, base)
    assert rolling_problems(REPAIR, commits, pending)  # refused: no marker
    _git("reset", "-q", "--soft", "HEAD~1", repo=repo)
    _commit(repo, f"docs: Revision 6\n\n{MARKER}")
    (repo / "CLAUDE.md").write_text("after the freeze\n")
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: CLAUDE.md")
    (repo / LOCK).write_bytes(_lock_bytes())
    commits, pending, _ = collect(repo, base)
    assert pending.lock_valid is True and rolling_problems(REPAIR, commits, pending) == []
    _git("add", "-A", repo=repo)
    _commit(repo, "config: the campaign image lock")
    commits, pending, merges = collect(repo, base)
    assert len(commits) == 4 and pending is None and merges == []
    assert rolling_problems(REPAIR, commits, pending) == []
    _commit(repo, "an empty commit after the lock")
    commits, pending, _ = collect(repo, base)
    assert rolling_problems(REPAIR, commits, pending) == [
        "commit 5 after the baseline follows the image-lock commit"
    ]


# --- LOCKFIX-1's rule: the LOCKFIX-1 commit, then at most the image-lock commit -----------------

LOCKFIXC = Change(REPAIR, message="test: LOCKFIX-1\n")


def _lockfix(commits, pending=None) -> list[str]:
    return rolling_problems(REPAIR, commits, pending, LOCKFIX_START)


@pytest.mark.parametrize("commits", [[LOCKFIXC], [LOCKFIXC, LOCKC]])
def test_lockfix_1_allows_its_commit_then_the_image_lock_commit(commits) -> None:
    assert _lockfix(commits) == []


@pytest.mark.parametrize(
    ("commits", "pending"),
    [([], Change(REPAIR)), ([LOCKFIXC], Change((("A", LOCK),), lock_valid=True))],
)
def test_lockfix_1_allows_one_pending_change_matching_the_next_step(commits, pending) -> None:
    assert _lockfix(commits, pending) == []


LOCKFIX_FORBIDDEN = {
    "no-commit-and-nothing-pending": ([], None),
    "lockfix-extra-path": ([Change(REPAIR + (("M", "c.py"),))], None),
    "lockfix-missing-path": ([Change(REPAIR[:1])], None),
    "lockfix-wrong-status": ([Change((("M", "a.py"), ("M", "b.py")))], None),
    "lockfix-with-the-lock": ([Change(REPAIR + (("A", LOCK),), lock_valid=True)], None),
    "lock-before-lockfix": ([LOCKC], None),
    "revision-6-between": ([LOCKFIXC, REV6, LOCKC], None),
    "claude-md-between": ([LOCKFIXC, CLAUDE, LOCKC], None),
    "a-decision-between": ([LOCKFIXC, PA, LOCKC], None),
    "a-test-fix-between": ([LOCKFIXC, Change((("M", "tests/test_x.py"),)), LOCKC], None),
    "empty-commit-between": ([LOCKFIXC, Change(()), LOCKC], None),
    "lockfix-twice": ([LOCKFIXC, LOCKFIXC], None),
    "lock-modified": ([LOCKFIXC, Change((("M", LOCK),), lock_valid=True)], None),
    "lock-invalid": ([LOCKFIXC, Change((("A", LOCK),), lock_valid=False)], None),
    "lock-with-extra-path": (
        [LOCKFIXC, Change((("A", LOCK), ("M", "README.md")), lock_valid=True)],
        None,
    ),
    "pending-revision-6": ([LOCKFIXC], Change((("M", DESIGN),), None, "1" * 40)),
    "pending-claude-md": ([LOCKFIXC], Change((("M", "CLAUDE.md"),))),
    "pending-invalid-lock": ([LOCKFIXC], Change((("A", LOCK),), lock_valid=False)),
    "pending-lock-with-extra-path": (
        [LOCKFIXC],
        Change((("A", LOCK), ("M", "x.py")), lock_valid=True),
    ),
}


@pytest.mark.parametrize("name", sorted(LOCKFIX_FORBIDDEN))
def test_lockfix_1_refuses_every_other_history(name) -> None:
    assert _lockfix(*LOCKFIX_FORBIDDEN[name]), name


@pytest.mark.parametrize("name", sorted(AFTER_LOCK))
def test_lockfix_1_refuses_any_commit_after_the_image_lock_commit(name) -> None:
    done = [LOCKFIXC, LOCKC]
    assert _lockfix([*done, AFTER_LOCK[name]]), name
    pending = Change(AFTER_LOCK[name].paths, None, "1" * 40, True)
    if pending.paths:
        assert _lockfix(done, pending), name


def test_the_plumbing_reads_lockfix_1_then_the_lock_and_refuses_what_follows(
    neutral_disposable,
) -> None:
    repo, base = neutral_disposable
    (repo / "a.py").write_text("changed\n")
    (repo / "b.py").write_text("new\n")
    commits, pending, _ = collect(repo, base)
    assert not commits and _lockfix(commits, pending) == []  # the pending LOCKFIX-1 candidate
    _git("add", "-A", repo=repo)
    _commit(repo, "test: LOCKFIX-1")
    (repo / LOCK).write_bytes(_lock_bytes())
    commits, pending, _ = collect(repo, base)
    assert pending.lock_valid is True and _lockfix(commits, pending) == []
    _git("add", "-A", repo=repo)
    _commit(repo, "config: the campaign image lock")
    commits, pending, merges = collect(repo, base)
    assert len(commits) == 2 and pending is None and merges == []
    assert _lockfix(commits, pending) == []
    _commit(repo, "an empty commit after the lock")
    commits, _, _ = collect(repo, base)
    assert _lockfix(commits, None) == ["commit 3 after the baseline follows the image-lock commit"]
    _git("reset", "-q", "--hard", "HEAD~2", repo=repo)
    (repo / "CLAUDE.md").write_text("between\n")
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: a commit between LOCKFIX-1 and the lock")
    commits, _, _ = collect(repo, base)
    assert _lockfix(commits, None) == ["commit 2 after the baseline is not the image-lock commit"]


def test_the_plumbing_reports_a_merge_commit(disposable) -> None:
    repo, base = disposable
    _git("checkout", "-q", "-b", "side", repo=repo)
    _commit(repo, "side")
    _git("checkout", "-q", "main", repo=repo)
    _commit(repo, "main")
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "merge", "-q", "--no-edit",
         "--no-ff", "side", repo=repo)  # fmt: skip
    assert collect(repo, base)[2]


def test_the_plumbing_reads_an_invalid_lock_as_invalid(disposable) -> None:
    repo, base = disposable
    (repo / "a.py").write_text("changed\n")
    (repo / "b.py").write_text("new\n")
    _git("add", "-A", repo=repo)
    _commit(repo, "fix: the repair")
    (repo / LOCK).write_text('{"images": {}, "schema_version": 1}\n')
    commits, pending, _ = collect(repo, base)
    assert pending.lock_valid is False and rolling_problems(REPAIR, commits, pending)


def test_the_closed_commit_pin_detects_a_changed_commit(disposable) -> None:
    repo, base = disposable
    (repo / "a.py").write_text("changed\n")
    (repo / "b.py").write_text("new\n")
    _git("add", "-A", repo=repo)
    _commit(repo, "fix: the repair")
    head = _git("rev-parse", "HEAD", repo=repo).strip()
    assert closed_commit_problems(repo, base, head, REPAIR) == []
    for expected in (REPAIR + (("M", "c.py"),), REPAIR[:1], (("M", "a.py"), ("M", "b.py"))):
        assert closed_commit_problems(repo, base, head, expected), expected
    _commit(repo, "a later commit")
    later = _git("rev-parse", "HEAD", repo=repo).strip()
    assert closed_commit_problems(repo, base, later, REPAIR)  # not base's child
    assert closed_commit_problems(repo, head, later, REPAIR)  # an empty commit: wrong paths


def test_a_missing_baseline_skips_locally_and_fails_in_ci(disposable, monkeypatch) -> None:
    repo, _ = disposable
    missing = "0" * 40
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(pytest.skip.Exception):
        collect(repo, missing)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(pytest.fail.Exception, match="fetch-depth: 0"):
        collect(repo, missing)
    with pytest.raises(pytest.fail.Exception):
        m14b4b_pin.history_names(repo, missing, missing)


# --- the M14 closure rule (decision 0052, R1-R3): self-tests of the pure function ---------------

CLOSUREC = Change(CLOSURE_PATHS, message="docs: close Milestone 14\n")


def _closure(commits, pending=None) -> list[str]:
    return closure_problems(CLOSURE_PATHS, commits, pending)


def test_the_closure_commit_passes() -> None:
    assert _closure([CLOSUREC]) == []


def test_a_pending_change_with_exactly_the_closure_paths_passes() -> None:
    assert _closure([], Change(CLOSURE_PATHS)) == []  # R2: by paths alone, before the commit


AFTER_CLOSURE = {
    **AFTER_LOCK,
    "the-closure-paths-again": CLOSUREC,
    "the-design": REV6,
    "gate-v1": Change((("M", "safeops/gate/shadow.py"),)),
}


@pytest.mark.parametrize("name", sorted(AFTER_CLOSURE))
def test_nothing_after_the_closure_commit_is_constrained(name) -> None:
    """R3: after the closure commit the rolling repair-scope rule constrains no later commit and no
    pending change (Gate v1 stays pinned by blob identity elsewhere in this file, R4)."""
    later = AFTER_CLOSURE[name]
    assert _closure([CLOSUREC, later]) == [], name
    assert _closure([CLOSUREC, later, later]) == [], name
    assert _closure([CLOSUREC], Change(later.paths, None, "1" * 40, True)) == [], name


CLOSURE_FORBIDDEN = {
    "nothing-yet": ([], None),
    "pending-missing-path": ([], Change(CLOSURE_PATHS[:3])),
    "pending-extra-path": ([], Change(CLOSURE_PATHS + (("M", "safeops/cli.py"),))),
    "pending-wrong-status": ([], Change(tuple(("M", p) for _, p in CLOSURE_PATHS))),
    "pending-lock-shaped": ([], LOCKC),
    "commit-missing-path": ([Change(CLOSURE_PATHS[1:])], None),
    "commit-extra-path": ([Change(CLOSURE_PATHS + (("M", LOCK),))], None),
    "empty-commit-first": ([Change(())], None),
    "a-second-lock-commit-first": ([LOCKC], None),
    "another-commit-before-the-closure": ([CLAUDE, CLOSUREC], None),
    "a-decision-before-the-closure": ([PA, CLOSUREC], None),
}


@pytest.mark.parametrize("name", sorted(CLOSURE_FORBIDDEN))
def test_every_history_not_starting_with_the_closure_commit_fails(name) -> None:
    """R2: the first commit after ff53152 (or, before it, the pending change) is exactly the closure
    paths; any other commit first, or a closure candidate with other paths, fails."""
    assert _closure(*CLOSURE_FORBIDDEN[name]), name


def _closure_repo(repo: Path) -> str:
    """`repo` with the four closure paths' pre-closure files committed; returns that commit."""
    for rel in ("README.md", "tests/test_m14_repair_scope.py"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(f"{rel}\n")
    (repo / "docs/decisions").mkdir(parents=True, exist_ok=True)
    _git("add", "-A", repo=repo)
    _commit(repo, "config: the image lock stand-in")
    return _git("rev-parse", "HEAD", repo=repo).strip()


def _write_closure(repo: Path) -> None:
    for rel in ("CLAUDE.md", "README.md", "tests/test_m14_repair_scope.py"):
        (repo / rel).write_text("closed\n")
    (repo / DECISION_0052).write_text("# 0052\n")


def test_the_plumbing_reads_the_closure_then_leaves_later_commits_alone(neutral_disposable) -> None:
    repo, _ = neutral_disposable
    base = _closure_repo(repo)
    commits, pending, _ = collect(repo, base)
    assert not commits and pending is None and _closure(commits, pending)  # nothing yet
    _write_closure(repo)
    commits, pending, _ = collect(repo, base)
    assert not commits and pending.paths == CLOSURE_PATHS and _closure(commits, pending) == []
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: close Milestone 14")
    closure = _git("rev-parse", "HEAD", repo=repo).strip()
    commits, pending, _ = collect(repo, base)
    assert len(commits) == 1 and pending is None and _closure(commits, pending) == []
    assert closed_commit_problems(repo, base, closure, CLOSURE_PATHS) == []
    _commit(repo, "an empty commit after the closure")
    (repo / "a.py").write_text("a production change\n")
    _git("add", "-A", repo=repo)
    _commit(repo, "a production change after the closure")
    _git("checkout", "-q", "-b", "side", repo=repo)
    _commit(repo, "side")
    _git("checkout", "-q", "main", repo=repo)
    _commit(repo, "main")
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "merge", "-q", "--no-edit",
         "--no-ff", "side", repo=repo)  # fmt: skip
    (repo / "CLAUDE.md").write_text("pending after the closure\n")
    commits, pending, merges = collect(repo, base, stop_at_first=True)
    assert len(commits) == 1 and pending is None and merges == []  # R3: nothing later is read
    assert commits[0].paths == CLOSURE_PATHS and _closure(commits, pending) == []
    assert first_parent_chain(repo, base, "HEAD")[0] == closure
    assert closure_history_problems(repo, base, CLOSURE_PATHS) == []


def test_the_plumbing_refuses_another_commit_before_the_closure(neutral_disposable) -> None:
    repo, _ = neutral_disposable
    base = _closure_repo(repo)
    (repo / "CLAUDE.md").write_text("a different first commit\n")
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: not the closure")
    _write_closure(repo)
    commits, pending, _ = collect(repo, base)
    assert _closure(commits, pending) == [
        "commit 1 after the image-lock commit is not exactly the M14 closure paths"
    ]
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: close Milestone 14, second")
    commits, pending, _ = collect(repo, base)
    assert _closure(commits, pending)
    second = _git("rev-parse", "HEAD", repo=repo).strip()
    assert closed_commit_problems(repo, base, second, CLOSURE_PATHS)  # not ff53152's child


def test_a_merge_as_the_closure_commit_fails_its_parent_pin(neutral_disposable) -> None:
    repo, _ = neutral_disposable
    base = _closure_repo(repo)
    _git("checkout", "-q", "-b", "side", repo=repo)
    _commit(repo, "side")
    _git("checkout", "-q", "main", repo=repo)
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "merge", "-q", "--no-ff",
         "--no-commit", "side", repo=repo)  # fmt: skip
    _write_closure(repo)
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: close Milestone 14 as a merge")
    merge = _git("rev-parse", "HEAD", repo=repo).strip()
    assert len(_git("rev-list", "--parents", "-n", "1", merge, repo=repo).split()) == 3
    assert closed_commit_problems(repo, base, merge, CLOSURE_PATHS)


# --- R3 and R4 after the closure commit, in disposable repositories (decision 0052's review repair)


def _closed_repo(repo: Path) -> tuple[str, str]:
    """`repo` after `_closure_repo` and a committed closure: returns (base, the closure commit)."""
    base = _closure_repo(repo)
    _write_closure(repo)
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: close Milestone 14")
    return base, _git("rev-parse", "HEAD", repo=repo).strip()


def _later_design_deletion(repo: Path) -> None:
    _git("rm", "-q", DESIGN, repo=repo)
    _commit(repo, "a later deletion of the design")


def _later_design_rename(repo: Path) -> None:
    _git("mv", DESIGN, "docs/renamed-design.md", repo=repo)
    _commit(repo, "a later rename of the design")


def _later_merge(repo: Path) -> None:
    _git("checkout", "-q", "-b", "side", repo=repo)
    _commit(repo, "side")
    _git("checkout", "-q", "main", repo=repo)
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "merge", "-q", "--no-edit",
         "--no-ff", "side", repo=repo)  # fmt: skip


def _later_non_utf8_message(repo: Path) -> None:
    """A later commit whose stored message is not UTF-8 and has no encoding header. It is written
    as a raw object, because `git commit` would convert such a message (reading it as Latin-1)."""
    tree, head = _git("rev-parse", "HEAD^{tree}", "HEAD", repo=repo).split()
    ident = b"t <t@localhost> 1767052800 +0000"
    raw = b"tree %s\nparent %s\nauthor %s\ncommitter %s\n\na later commit: caf\xe9 \xff\xfe\n" % (
        tree.encode(),
        head.encode(),
        ident,
        ident,
    )
    git = ["git", *NEUTRAL_GIT_OPTIONS]
    made = subprocess.run(
        [*git, "hash-object", "-t", "commit", "-w", "--stdin"],
        cwd=repo, input=raw, capture_output=True, timeout=60, check=False,
    )  # fmt: skip
    assert made.returncode == 0, made.stderr
    _git("update-ref", "HEAD", made.stdout.decode().strip(), repo=repo)
    stored = subprocess.run(
        [*git, "cat-file", "commit", "HEAD"], cwd=repo, capture_output=True, timeout=60, check=True
    ).stdout
    assert stored.endswith(b"caf\xe9 \xff\xfe\n")  # the message is stored as written


def _pending_design_deletion(repo: Path) -> None:
    (repo / DESIGN).unlink()


AFTER_THE_CLOSURE_COMMIT = {
    "commit-deleting-the-design": _later_design_deletion,
    "commit-renaming-the-design": _later_design_rename,
    "merge": _later_merge,
    "commit-with-a-non-utf-8-message": _later_non_utf8_message,
    "pending-deletion-of-the-design": _pending_design_deletion,
}


@pytest.mark.parametrize("name", sorted(AFTER_THE_CLOSURE_COMMIT))
def test_nothing_after_the_closure_commit_is_read(neutral_disposable, name) -> None:
    """R3: after the closure commit, no later commit (a deletion or a rename of the design, a merge,
    a message that is not UTF-8) and no working-tree change is read, so none can fail the rule."""
    repo, _ = neutral_disposable
    base, closure = _closed_repo(repo)
    AFTER_THE_CLOSURE_COMMIT[name](repo)
    commits, pending, merges = collect(repo, base, stop_at_first=True)
    assert [c.paths for c in commits] == [CLOSURE_PATHS] and pending is None and merges == []
    assert first_parent_chain(repo, base, "HEAD")[0] == closure
    assert closure_history_problems(repo, base, CLOSURE_PATHS) == []


def test_a_closure_shaped_commit_off_the_first_parent_line_fails_its_parent_pin(
    neutral_disposable,
) -> None:
    """A closure-shaped commit made on the image-lock commit's parent, with the image-lock commit
    merged in afterwards as a second parent: the image-lock commit is an ancestor of HEAD and the
    first commit on the first-parent chain has exactly the closure paths, so only the closure
    commit's parent pin refuses it."""
    repo, _ = neutral_disposable
    before_lock = _closure_repo(repo)
    (repo / LOCK).write_bytes(_lock_bytes())
    _git("add", "-A", repo=repo)
    _commit(repo, "config: the image lock stand-in, on top")
    base = _git("rev-parse", "HEAD", repo=repo).strip()
    _git("checkout", "-q", "-b", "off-line", before_lock, repo=repo)
    _write_closure(repo)
    _git("add", "-A", repo=repo)
    _commit(repo, "docs: close Milestone 14, on the image-lock commit's parent")
    shaped = _git("rev-parse", "HEAD", repo=repo).strip()
    _git("-c", "user.name=t", "-c", "user.email=t@localhost", "merge", "-q", "--no-edit",
         "--no-ff", base, repo=repo)  # fmt: skip
    assert first_parent_chain(repo, base, "HEAD")[0] == shaped
    commits, pending, _ = collect(repo, base, stop_at_first=True)
    assert _closure(commits, pending) == []  # the paths alone would pass
    assert closure_history_problems(repo, base, CLOSURE_PATHS) == [
        f"{shaped[:7]}'s parents are {[before_lock[:7]]}, not {base[:7]}",
        f"{base[:7]}..{shaped[:7]} does not change exactly the expected paths",  # the lock removed
    ]


def test_the_gate_v1_pins_still_fail_on_a_later_commit_after_the_closure(
    neutral_disposable,
) -> None:
    """R4: after the closure commit the rolling rule constrains nothing, but a later commit that
    changes any Gate-v1 dependency (config/desired_state.yaml's IMAGEFIX-1 blob included), or
    deletes one, still fails the blob pin."""
    repo, _ = neutral_disposable
    pinned = {**GATE_V1_BLOBS, **GATE_V1_CONFIG_BLOBS}
    for rel in pinned:
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_bytes((REPO / rel).read_bytes())
    base, closure = _closed_repo(repo)
    assert gate_v1_mismatches(repo) == []
    for rel in sorted(pinned):
        (repo / rel).write_bytes((repo / rel).read_bytes() + b"\n")
        _git("add", "-A", repo=repo)
        _commit(repo, f"a later change to {rel}")
        assert gate_v1_mismatches(repo) == [rel], rel
        assert closure_history_problems(repo, base, CLOSURE_PATHS) == [], rel
        _git("reset", "-q", "--hard", closure, repo=repo)
    _git("rm", "-q", DESIRED_STATE, repo=repo)
    _commit(repo, "a later deletion of the desired state")
    assert gate_v1_mismatches(repo) == [DESIRED_STATE]
    assert closure_history_problems(repo, base, CLOSURE_PATHS) == []


def _imagefix_repo(repo: Path) -> tuple[str, str]:
    """`repo` with two real commits: IMAGEFIX-1's three pinned files as c913ebd has them, then as
    8f907a1 has them. Returns the two commits."""
    made = []
    for rev in (PLATFIX_COMMIT, IMAGEFIX_COMMIT):
        for rel in (FINAL_FREEZE, DOCKERFILE, DESIRED_STATE):
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(m14b4b_pin.history_text(REPO, rev, rel))
        _git("add", "-A", repo=repo)
        _commit(repo, f"IMAGEFIX-1's pinned files as at {rev[:7]}")
        made.append(_git("rev-parse", "HEAD", repo=repo).strip())
    return made[0], made[1]


def _a_later_helper(text: str) -> str:
    return text + "\n\ndef a_later_helper() -> None:\n    pass\n"  # outside lock_from_observation


def _a_later_dockerfile_step(text: str) -> str:
    return text + "RUN true\n"


def _another_testbed_image(text: str) -> str:
    assert f"image: {IMAGEFIX_TESTBED_TAG}\n" in text
    return text.replace(IMAGEFIX_TESTBED_TAG, "safeops-testbed:000000000000", 1)


IMAGEFIX_PINS = {  # name -> (the pin, the pinned file, a later change to it)
    "final-freeze-outside-the-lock-writer": (
        imagefix_final_freeze_changes,
        FINAL_FREEZE,
        _a_later_helper,
    ),
    "dockerfile-another-step": (imagefix_dockerfile_problems, DOCKERFILE, _a_later_dockerfile_step),
    "desired-state-another-testbed-image": (
        imagefix_desired_state_changes,
        DESIRED_STATE,
        _another_testbed_image,
    ),
}


@pytest.mark.parametrize("name", sorted(IMAGEFIX_PINS))
def test_imagefix_1_pins_read_neither_the_working_tree_nor_a_later_commit(
    neutral_disposable, monkeypatch, name
) -> None:
    """R3's IMAGEFIX-1 adjustment: each of IMAGEFIX-1's three pins compares the two fixed commits
    of its `repo` argument only, so neither a working-tree change to its file nor a later commit
    changes its result. While the pin runs here, the module's `REPO` names no repository, so a pin
    that read `REPO` (its working tree, HEAD or any commit) instead of `repo` fails (decision
    0052)."""
    pin, rel, change = IMAGEFIX_PINS[name]
    repo, _ = neutral_disposable
    before, after = _imagefix_repo(repo)
    expected = pin(REPO, PLATFIX_COMMIT, IMAGEFIX_COMMIT)
    monkeypatch.setitem(globals(), "REPO", repo.parent / "no-such-repository")
    assert not REPO.exists()
    assert pin(repo, before, after) == expected
    (repo / rel).write_text(change((repo / rel).read_text()))
    assert (repo / rel).read_text() != m14b4b_pin.history_text(repo, after, rel)
    assert pin(repo, before, after) == expected  # a working-tree change
    _git("add", "-A", repo=repo)
    _commit(repo, f"a later change to {rel}")
    assert pin(repo, before, after) == expected  # a later commit


# --- the closed pin of Decision 0050's commit (MF-3) ----------------------------------------------


def test_decision_0050s_commit_changed_exactly_0050_and_the_six_scope_tests() -> None:
    assert m14b4b_pin.history_names(REPO, FFE2B7F, REPAIR_BASE) == sorted(
        (
            DECISION_0050,
            "tests/test_m14b3b2a_scope.py",
            "tests/test_m14b3b2b1_scope.py",
            "tests/test_m14b3b2b2_scope.py",
            "tests/test_m14b4a2_scope.py",
            "tests/test_m14b4b_scope.py",
            "tests/test_perfn1_scope.py",
        )
    )


def test_the_first_parent_chain_since_3a890ec_has_no_merge() -> None:
    m14b4b_pin.require_commit(REPO, "3a890ec")
    assert _git("rev-list", "--min-parents=2", f"3a890ec..{IMAGE_LOCK_COMMIT}").split() == []


# --- Gate v1 by blob identity (0047 §1, §18: unchanged from 90c6e9d) ------------------------------

GATE_V1_BLOBS = {  # the 90c6e9d blob ids (derived by AST over git blobs; decision 0051)
    "safeops/__init__.py": "5be6a939df7a2d0ac27821268aab9823392c5485",
    "safeops/actions.py": "07801f2e08dfdb1b3083139f64f0854c4b0ecc44",
    "safeops/context.py": "9ca39a0ea52bb2d23dcf3115963e1e4a0f8ad7f5",
    "safeops/domain.py": "5c02d5a549bbf29d05390119ce032a9aae349f96",
    "safeops/enums.py": "07341268a23d0b5abe1d92365f0386782f81cc62",
    "safeops/features/__init__.py": "f38f68fafa2f0240d051dfd092a82f7573f14895",
    "safeops/features/blast.py": "82e8d22f20f2d9c77723fcb48e75bc3fd849962f",
    "safeops/features/conflict.py": "4e0936c95aff5c95a5427a85cdc28497712f7023",
    "safeops/features/evidence.py": "9410c69a598ba59f48e227b36abb0b5bdf001b07",
    "safeops/features/extractor.py": "c8dd37e03f987d0ef4a1041fd10d2c78e6071a23",
    "safeops/features/policy.py": "e81beaf16c608a29ca148d7b9c299c0038934b73",
    "safeops/gate/__init__.py": "6082908097ece63e2fd6985e949fd178f43f5d55",
    "safeops/gate/always_act.py": "25afed07dfba95e6564d743dc3045b773a43072b",
    "safeops/gate/protocol.py": "37c943ea51d37e879e0e5cbba4c22954bfd3e49e",
    "safeops/gate/shadow.py": "0fa40d2bf1b1c25268a8a8fc600b75d44007dc67",
    "safeops/policy.py": "c5693c77b4f258e18c250b3e84f184552b0b90b2",
    "safeops/topology.py": "c4090291f98083b96fa0c6d7bf99fde131ed9a0a",
}
GATE_V1_CONFIG_BLOBS = {
    "config/action_semantics.yaml": "9572fadb7f90fedb9e7e1ef1dde6e2b21c24e35d",
    "config/conflict_rules.yaml": "0a74342146af8e95cef1cb35c5a433270d864da7",
    "config/evidence_requirements.yaml": "2ff4a135e2218b271e8ae24760fd8cdf1871dc66",
    "config/gate_weights.yaml": "90407ccdd41b34c110e67200c0e279014b58326d",
    "config/topology.yaml": "53be379082d9feff59978c469133a79aa73d924a",
    # owner ruling IMAGEFIX-1, amendment A1 (decision 0051): regenerated by `make desired-state`,
    # only its four testbed `image:` lines changed from the 90c6e9d blob below
    "config/desired_state.yaml": "36403c952805bd6acae6d183b783597f0b1f05ac",
}
DESIRED_STATE_90C6E9D_BLOB = "f219b43844b81fb5d092b76e5b30cedd2139bcfc"  # its blob at 90c6e9d
GATE_V1_COMMIT = "90c6e9d0ce65e779707c5dde3b9c193f4db2f8fa"


def git_blob_id(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def gate_v1_mismatches(root: Path) -> list[str]:
    """Every Gate-v1 dependency at `root` that is missing or not its 90c6e9d blob."""
    pinned = {**GATE_V1_BLOBS, **GATE_V1_CONFIG_BLOBS}
    return sorted(
        rel
        for rel, blob in pinned.items()
        if not (root / rel).is_file() or git_blob_id((root / rel).read_bytes()) != blob
    )


def test_every_gate_v1_dependency_is_blob_identical_to_90c6e9d() -> None:
    assert len({**GATE_V1_BLOBS, **GATE_V1_CONFIG_BLOBS}) == 23
    assert gate_v1_mismatches(REPO) == []


def test_the_22_other_gate_v1_pins_are_the_90c6e9d_blobs() -> None:
    """Amendment A1 re-pins config/desired_state.yaml only: every other pin is its 90c6e9d blob,
    and the desired state's 90c6e9d blob is the one recorded before A1."""
    m14b4b_pin.require_commit(REPO, GATE_V1_COMMIT)
    others = {
        k: v for k, v in {**GATE_V1_BLOBS, **GATE_V1_CONFIG_BLOBS}.items() if k != DESIRED_STATE
    }
    assert len(others) == 22
    for rel, blob in others.items():
        assert _git("rev-parse", f"{GATE_V1_COMMIT}:{rel}").strip() == blob, rel
    at_gate_v1 = _git("rev-parse", f"{GATE_V1_COMMIT}:{DESIRED_STATE}").strip()
    assert at_gate_v1 == DESIRED_STATE_90C6E9D_BLOB != GATE_V1_CONFIG_BLOBS[DESIRED_STATE]


def test_the_blob_pin_detects_a_changed_or_missing_dependency(tmp_path) -> None:
    for rel in {**GATE_V1_BLOBS, **GATE_V1_CONFIG_BLOBS}:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes((REPO / rel).read_bytes())
    assert gate_v1_mismatches(tmp_path) == []
    shadow = tmp_path / "safeops/gate/shadow.py"
    shadow.write_bytes(shadow.read_bytes() + b"\n")
    (tmp_path / "config/gate_weights.yaml").unlink()
    assert gate_v1_mismatches(tmp_path) == ["config/gate_weights.yaml", "safeops/gate/shadow.py"]


def test_the_blob_id_is_gits() -> None:
    assert git_blob_id(b"") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    assert git_blob_id(b"hello\n") == "ce013625030ba8dba906f756967f9e9ca394464a"


def gate_v1_closure(root: Path) -> set[str]:
    """The import closure of safeops/gate and safeops/features (parent packages included), by AST
    over the working tree; never imports SafeOps."""
    files = {p.relative_to(root).as_posix() for p in (root / "safeops").rglob("*.py")}

    def mod_path(mod: str) -> str | None:
        p = mod.replace(".", "/")
        return next((c for c in (p + ".py", p + "/__init__.py") if c in files), None)

    seen: set[str] = set()
    todo = sorted(f for f in files if re.fullmatch(r"safeops/(gate|features)/[^/]+\.py", f))
    while todo:
        f = todo.pop()
        if f in seen:
            continue
        seen.add(f)
        pkg = f[:-3].replace("/", ".")
        pkg = pkg[: -len(".__init__")] if f.endswith("__init__.py") else pkg.rsplit(".", 1)[0]
        for n in ast.walk(ast.parse((root / f).read_text())):
            mods: list[str] = []
            if isinstance(n, ast.Import):
                mods = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom):
                base = n.module or ""
                if n.level:
                    parts = pkg.split(".")
                    parts = parts[: len(parts) - (n.level - 1)]
                    base = ".".join(parts + ([n.module] if n.module else []))
                mods = [base] + [f"{base}.{a.name}" for a in n.names]
            todo += [p for m in mods if m.startswith("safeops") and (p := mod_path(m))]
        parts = f.split("/")[:-1]
        todo += [
            i
            for k in range(1, len(parts) + 1)
            if (i := "/".join(parts[:k]) + "/__init__.py") in files
        ]
    return seen


def test_the_gate_v1_import_closure_is_the_pinned_17() -> None:
    assert gate_v1_closure(REPO) == set(GATE_V1_BLOBS)


# --- component pins of the protected production files the repair touches -------------------------


def _top_level(text: str) -> dict[str, str]:
    from tests.test_m14b3b2b2_scope import _top_level as top

    return top(text)


def changed_components(rel: str) -> set[str]:
    base = _top_level(m14b4b_pin.history_text(REPO, REPAIR_BASE, rel))
    now = _top_level(repair_text(rel))
    return {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)}


_ST = "import safeops.experiment.source_tree:"
_FZ = "import safeops.experiment.campaign.freeze:FROZEN_CONFIG_PATHS,IMAGE_LOCK_PATH,FreezeError,"
_PROD = "import safeops.experiment.campaign.execution.production:"
COMPONENTS = {
    # NB-1, CF-DOC1 and OD-9: the module docstring and the ledger status text only
    "safeops/experiment/campaign/execution/commands.py": {"<docstring>", "_ledger_status"},
    # NB-1: the module docstring and the CheckoutObservation comment only
    "safeops/experiment/campaign/opening.py": {"<docstring>", "CheckoutObservation"},
    # item 5: the campaign run --help text only
    "safeops/cli.py": {"campaign_run"},
    # item 3 (S5-OD1): the readers' git reads only
    "safeops/experiment/campaign/execution/checkout.py": {
        "<docstring>",
        _ST + "STATUS_ARGV,status_clean",
        _ST + "STATUS_ARGV,git_argv,reader_env,status_clean",
        "observe_checkout",
    },
    "safeops/experiment/qualification/harness.py": {
        _ST + "STATUS_ARGV,status_clean",
        _ST + "STATUS_ARGV,git_argv,reader_env,status_clean",
        "source_state",
    },
    "safeops/experiment/records.py": {"ProvenanceSource"},
    # item 3 (OD-2, OD-3): the shared semantics
    "safeops/experiment/source_tree.py": {
        "<docstring>",
        "LOCATION_VARIABLES",
        "STATUS_ARGV",
        "git_argv",
        "reader_env",
    },
    # item 4 (OD-9, WQL-N1): the ledger write and read only
    "safeops/experiment/campaign/execution/quarantine.py": {
        "<docstring>",
        "import :os",
        "STAGING_DIR",
        "TORN",
        "read_worker_ledger",
        "_staged_link",
        "_ledger_write",
    },
    # item 5 (NB-1) and N-9 part B (the owner's N-9 approval): the docstring, the admission
    # fallback for the configured digest-pinned image, and its helpers
    "safeops/experiment/campaign/execution/production.py": {
        "<docstring>",
        _FZ + "FreezeUnavailable,parse_freeze,parse_image_lock,read_freeze,read_regular_file",
        _FZ + "FreezeUnavailable,normalize_reference,parse_freeze,parse_image_lock,read_freeze,"
        "read_regular_file",
        "LiveReaders",
        "_untagged",
        "digest_ref",
        "digest_pinned_locks",
        "pick_locked_images",
    },
    # item 1 (MF-1, N-7, N-8, OQ-13) and N-9 part A
    "safeops/experiment/campaign/execution/final_freeze.py": {
        "<docstring>",
        _PROD + "CAMPAIGN_SUBDIR",
        _PROD + "CAMPAIGN_SUBDIR,QUALIFICATION_SUBDIR,digest_pinned_locks,digest_ref",
        _ST + "git_argv,reader_env",
        "KUBERNETES_VERSION",
        "KIND_VERSION",
        "_BARE_IMAGE_ID",
        "_KIND_IMPORT",
        "CLUSTER_CONFIG",
        "_DIR_FLAGS",
        "_walk_create",
        "_open_dir",
        "write_once",
        "_image_ids",
        "lock_from_observation",
        "configured_pins",
        "write_image_lock",
        "write_capacity_proof",
        "_git_bytes",
        "reader_form_problems",
        "platform_section",
        "_qualification_started",
        "write_freeze",
        "check",
    },
}
MEMBERS = {  # (file, class) -> the members that may change
    ("safeops/experiment/campaign/execution/production.py", "LiveReaders"): {"images"},
    ("safeops/experiment/records.py", "ProvenanceSource"): {"_cmd", "collect"},
}


def _members(text: str, cls: str) -> dict[str, str]:
    (node,) = [n for n in ast.parse(text).body if isinstance(n, ast.ClassDef) and n.name == cls]
    out = {}
    for n in node.body:
        key = n.name if isinstance(n, ast.FunctionDef | ast.ClassDef) else ast.unparse(n)
        out[key] = ast.get_source_segment(text, n)
    return out


@pytest.mark.parametrize(("rel", "cls"), sorted(MEMBERS))
def test_each_changed_class_changes_only_in_its_authorized_members(rel, cls) -> None:
    base = _members(m14b4b_pin.history_text(REPO, REPAIR_BASE, rel), cls)
    now = _members(repair_text(rel), cls)
    assert {k for k in base.keys() | now.keys() if base.get(k) != now.get(k)} == MEMBERS[(rel, cls)]


def test_every_protected_production_repair_path_has_a_component_pin() -> None:
    production = {p for _, p in REPAIR_PATHS if p.startswith("safeops/")}
    assert production == set(COMPONENTS)


@pytest.mark.parametrize("rel", sorted(COMPONENTS))
def test_each_protected_file_changes_only_in_its_authorized_components(rel) -> None:
    assert changed_components(rel) == COMPONENTS[rel]


def test_the_cli_change_is_classified_none() -> None:
    rel = "safeops/cli.py"
    reasons = V.classify(
        V.FileChange(rel, m14b4b_pin.history_text(REPO, REPAIR_BASE, rel), repair_text(rel))
    )
    assert {r.component for r in reasons} == {"campaign_run"}
    assert all(r.families == frozenset() for r in reasons)


# --- item 5: the campaign run help text ----------------------------------------------------------


def test_campaign_run_help_names_the_do_nothing_block() -> None:
    from typer.testing import CliRunner

    from safeops.cli import app

    result = CliRunner().invoke(app, ["campaign", "run", "--help"])
    assert result.exit_code == 0
    text = " ".join(result.output.split())
    assert "do-nothing" in text and "Phase A" in text
