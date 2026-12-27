"""The one checkout observation (decision 0047 §9; the B3a focused review's N-R3). M14B-3b-1.

`observe_checkout` samples HEAD and the clean-tree state once each (`git rev-parse HEAD`,
`STATUS_ARGV`), with a fixed argv fixed to the repository (`git_argv`, `reader_env`; the M14
repair) and a timeout, and returns opening.CheckoutObservation,
the single object every provenance layer is then fed from (campaign opening; later the
qualification surface and the admission evidence). It lives in the execution layer because the
campaign core never starts a subprocess.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from safeops.experiment.campaign.opening import CheckoutObservation
from safeops.experiment.source_tree import STATUS_ARGV, git_argv, reader_env, status_clean

GIT_TIMEOUT_S = 60


def observe_checkout(repo_root: Path, *, runner=subprocess.run) -> CheckoutObservation:
    """One observation of the checkout at `repo_root`: `git rev-parse HEAD` and
    `STATUS_ARGV` (issue #11), each once, with a timeout and a fixed argv. A failure reads as an
    unreadable HEAD or a dirty tree (fail-closed), never as a clean pinned checkout."""

    def git(*args: str) -> str | None:
        try:
            proc = runner(
                list(git_argv(repo_root, *args)),
                cwd=str(repo_root),
                env=reader_env(),
                capture_output=True,
                text=True,
                timeout=GIT_TIMEOUT_S,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return proc.stdout if proc.returncode == 0 else None

    head = git("rev-parse", "HEAD")
    status = git(*STATUS_ARGV[1:])
    return CheckoutObservation(
        head_commit=None if head is None else head.strip() or None,
        tree_clean=status_clean(status),
    )
