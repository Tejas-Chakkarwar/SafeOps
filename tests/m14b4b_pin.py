"""The M14B-4b issue #11 change to the three authoritative clean-tree readers, as data (the owner's
issue #11 instruction; docs/decisions/0049 §1-§2; it does not amend Decision 0047). The
instruction authorizes changing only the clean-tree Git reading in those readers, with one shared
semantics. Every scope test that pinned one of these files unchanged since an earlier closure now
pins it to that closure's text with exactly these edits applied, so any other change to them
still fails those tests. Test-only data; nothing in safeops/ imports it.

M14 repair (MF-3; decision 0051): every history pin is a closed interval between two fixed commits
(a closure pin), read through `history_names` and `history_text` below, never the working tree; a
missing history object is skipped locally (a shallow checkout) and fails under GitHub Actions,
whose checkout fetches the whole history (OQ-17 (d))."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

RECORDS = "safeops/experiment/records.py"
HARNESS = "safeops/experiment/qualification/harness.py"
CHECKOUT = "safeops/experiment/campaign/execution/checkout.py"
READERS = (RECORDS, HARNESS, CHECKOUT)
SHARED = "safeops/experiment/source_tree.py"  # the one new production module of the semantics
FINAL_FREEZE = "safeops/experiment/campaign/execution/final_freeze.py"  # A19.8's tooling
DECISION_0049 = "docs/decisions/0049-m14b4b-clean-tree-and-final-freeze-tooling.md"
TESTS_NEW = (
    "tests/m14b4b_pin.py",
    "tests/test_m14b4b_final_freeze.py",
    "tests/test_m14b4b_issue11.py",
    "tests/test_m14b4b_scope.py",
)
# Existing files M14B-4b changes: the mutation table, the two tests that pinned the old status
# argv, and every "changed only since commit X" scope pin whose inventory the M14B-4b paths enter.
CHANGED_EXISTING = (
    "scripts/mutants.toml",
    "tests/test_m14b3b1_open.py",
    "tests/test_m11b4b_invalidation.py",
    "tests/test_m14b3a_classifier.py",
    "tests/test_m14b3b2a_scope.py",
    "tests/test_m14b3b2b1_scope.py",
    "tests/test_m14b3b2b2_scope.py",
    "tests/test_m14b4a2_scope.py",
    "tests/test_m5_records.py",
    "tests/test_perfn1_scope.py",
)
# Every path M14B-4b adds or changes, exactly.
PATHS = (
    RECORDS,
    HARNESS,
    CHECKOUT,
    SHARED,
    FINAL_FREEZE,
    DECISION_0049,
    *CHANGED_EXISTING,
    *TESTS_NEW,
)
IMPORT = "from safeops.experiment.source_tree import STATUS_ARGV, status_clean\n"

# rel -> ((old text, new text), ...), applied in order; each old occurs exactly once.
EDITS: dict[str, tuple[tuple[str, str], ...]] = {
    RECORDS: (
        (
            "        from safeops.environment.snapshot import SNAPSHOT_PROJECTION_VERSION\n",
            "        from safeops.environment.snapshot import SNAPSHOT_PROJECTION_VERSION\n"
            "        " + IMPORT,  # local, as the snapshot constant: replay's imports are unchanged
        ),
        (
            '        status = self._cmd("git", "status", "--porcelain")\n',
            "        status = self._cmd(*STATUS_ARGV)\n",
        ),
        (
            '            "safeops_tree_dirty": status is None or bool(status.strip()),\n',
            '            "safeops_tree_dirty": not status_clean(status),\n',
        ),
    ),
    HARNESS: (
        (
            "    verification_record,\n)\nfrom safeops.experiment.unit import RunUnit\n",
            "    verification_record,\n)\n"
            + IMPORT
            + "from safeops.experiment.unit import RunUnit\n",
        ),
        ('    status = git("status", "--porcelain")\n', "    status = git(*STATUS_ARGV[1:])\n"),
        (
            "    return commit, commit is not None and status is not None and not status.strip()\n",
            "    return commit, commit is not None and status_clean(status)\n",
        ),
    ),
    CHECKOUT: (
        (
            "(`git rev-parse HEAD`, `git\nstatus --porcelain`), with a fixed argv",
            "(`git rev-parse HEAD`,\n`STATUS_ARGV`), with a fixed argv",
        ),
        (
            "from safeops.experiment.campaign.opening import CheckoutObservation\n",
            "from safeops.experiment.campaign.opening import CheckoutObservation\n" + IMPORT,
        ),
        (
            "    `git status --porcelain`, each once, with a timeout",
            "    `STATUS_ARGV` (issue #11), each once, with a timeout",
        ),
        ('    status = git("status", "--porcelain")\n', "    status = git(*STATUS_ARGV[1:])\n"),
        (
            '        tree_clean=status is not None and status.strip() == "",\n',
            "        tree_clean=status_clean(status),\n",
        ),
    ),
}


def apply(rel: str, text: str) -> str:
    """`text` (the reader's pre-M14B-4b content) with exactly the M14B-4b edits applied."""
    for old, new in EDITS[rel]:
        assert text.count(old) == 1, (rel, old)
        text = text.replace(old, new, 1)
    return text


B4B_BASELINE = "03cc0f341c8322a8dc585407a5ad91643d3e300b"  # PERF-N1 closed
B4B_CLOSURE = "ffe2b7fbac4d01f38414ce3e1e2b353553c78cc7"  # M14B-4b closed


def history_unavailable(what: str) -> None:
    """A history object this pin needs is absent: a skip in a shallow local checkout, a failure
    under GitHub Actions (OQ-17 (d): CI fetches the whole history, so a skip there would hide a
    pin)."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail(f"{what} is not available in CI; the test job needs fetch-depth: 0")
    pytest.skip(f"{what} is not available here")


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, timeout=60, check=False
    )


def require_commit(repo: Path, rev: str) -> None:
    if _git(repo, "cat-file", "-e", f"{rev}^{{commit}}").returncode != 0:
        history_unavailable(f"commit {rev[:7]}")


def history_names(repo: Path, baseline: str, closure: str, *paths: str) -> list[str]:
    """The paths changed between two fixed commits (a closed interval), sorted."""
    require_commit(repo, baseline)
    require_commit(repo, closure)
    proc = _git(repo, "diff", "--name-only", baseline, closure, "--", *paths)
    assert proc.returncode == 0, proc.stderr
    return sorted(line for line in proc.stdout.splitlines() if line)


def history_text(repo: Path, rev: str, rel: str) -> str:
    """`rel`'s text at the fixed commit `rev` (a missing commit is history_unavailable; a path
    missing at an available commit is an assertion failure)."""
    require_commit(repo, rev)
    proc = _git(repo, "show", f"{rev}:{rel}")
    assert proc.returncode == 0, (rev, rel)
    return proc.stdout


def check(repo: Path, baseline: str = B4B_BASELINE, closure: str = B4B_CLOSURE) -> None:
    """Each reader at the B4b closure is `baseline`'s text with exactly the M14B-4b edits (a closed
    interval; the repair's later reader change is pinned by tests/test_m14_repair_scope.py)."""
    for rel in READERS:
        assert history_text(repo, closure, rel) == apply(rel, history_text(repo, baseline, rel)), (
            rel
        )
