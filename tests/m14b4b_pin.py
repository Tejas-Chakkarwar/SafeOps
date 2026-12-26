"""The M14B-4b issue #11 change to the three authoritative clean-tree readers, as data (the owner's
issue #11 instruction; docs/decisions/0049 §1-§2; it does not amend Decision 0047). The
instruction authorizes changing only the clean-tree Git reading in those readers, with one shared
semantics. Every scope test that pinned one of these files unchanged since an earlier closure now
pins it to that closure's text with exactly these edits applied, so any other change to them
still fails those tests. Test-only data; nothing in safeops/ imports it."""

from __future__ import annotations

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


def check(repo: Path, baseline: str) -> None:
    """Each reader is `baseline`'s text with exactly the M14B-4b edits (skips on a shallow
    checkout, as the other scope pins do)."""
    for rel in READERS:
        proc = subprocess.run(
            ["git", "show", f"{baseline}:{rel}"],
            cwd=repo,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip(f"the baseline {baseline[:7]} is not available here")
        assert (repo / rel).read_text() == apply(rel, proc.stdout), rel
