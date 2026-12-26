"""The one clean-tree semantics of every authoritative provenance reader (issue #11; M14B-4b;
docs/decisions/0049 §2).

Three readers decide whether the SafeOps checkout is clean: the run-record provenance
(`records.ProvenanceSource.collect`, `safeops_tree_dirty`), the M11C qualification and M11D smoke
surface (`qualification.harness.source_state`), and the campaign checkout observation
(`campaign.execution.checkout.observe_checkout`, which feeds campaign opening, the qualification
family surface and every admission's `source`). Each runs exactly STATUS_ARGV, through its own
process seam, and reads the result with `status_clean`. Nothing else changes in them.

**What counts as dirty.** Any line of `git status --porcelain` output: a staged change, an unstaged
change to a tracked file, or an untracked file. A git failure, a timeout or no output at all (None)
is dirty: fail closed, as before.

**Ignored files (existing policy, unchanged).** A path the repository's own `.gitignore` files (or
`$GIT_DIR/info/exclude`, repository-local state rather than Git configuration) ignore is not dirty:
`data/runs/`, `data/campaign/`, `data/qualification/`, `.safeops/`, `.venv/` and the rest are
generated or local by design (decisions 0006, 0019, 0047 A10).

**User configuration neutralized**, by options on the command line, which outrank every
configuration scope (system, global, local, worktree, and the `GIT_CONFIG_COUNT` /
`GIT_CONFIG_PARAMETERS` environment forms):
- `--untracked-files=all`: `status.showUntrackedFiles=no` can no longer hide untracked files;
- `-c core.fsmonitor=false`: a configured fsmonitor hook is never executed, and its answer never
  decides which files are examined;
- `-c core.untrackedCache=false`: no cached untracked-directory state is consulted;
- `-c core.excludesFile=<os.devnull>`: a user-level excludes file (including the default
  `$XDG_CONFIG_HOME/git/ignore`) can no longer make an untracked file invisible.

Only what issue #11 concerns is neutralized: untracked-file detection and the fsmonitor hook.
Configuration that affects tracked-file comparison (for example `core.fileMode`, `core.autocrlf`,
clean filters) is unchanged here and carried to the whole-project review (decision 0049 §2.4).
Standard library only; no I/O of its own.
"""

from __future__ import annotations

import os

STATUS_ARGV: tuple[str, ...] = (
    "git",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.untrackedCache=false",
    "-c",
    f"core.excludesFile={os.devnull}",
    "status",
    "--porcelain",
    "--untracked-files=all",
)


def status_clean(output: str | None) -> bool:
    """True only when STATUS_ARGV ran successfully and printed nothing. `output` is its stdout,
    or None when it failed, timed out or could not start: never a clean tree."""
    return type(output) is str and output.strip() == ""
