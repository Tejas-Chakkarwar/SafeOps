"""The one clean-tree semantics of every authoritative provenance reader (issue #11; M14B-4b;
docs/decisions/0049 §2).

Three readers decide whether the SafeOps checkout is clean: the run-record provenance
(`records.ProvenanceSource.collect`, `safeops_tree_dirty`), the M11C qualification and M11D smoke
surface (`qualification.harness.source_state`), and the campaign checkout observation
(`campaign.execution.checkout.observe_checkout`, which feeds campaign opening, the qualification
family surface and every admission's `source`). Each runs `git rev-parse HEAD` and exactly
STATUS_ARGV, both through `git_argv(root, ...)` with `env=reader_env()` (the M14 repair, decision
0051; 0050 §9, S5-OD1), through its own process seam, and reads the status with `status_clean`.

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
  `$XDG_CONFIG_HOME/git/ignore`) can no longer make an untracked file invisible;
- `-c core.attributesFile=<os.devnull>` (the M14 repair; OD-2): a user-level attributes file
  (including the default `$XDG_CONFIG_HOME/git/attributes`) can no longer assign a clean filter
  that hides a tracked modification.

**The repository is fixed explicitly, never discovered** (the M14 repair; OD-2, S5-MF1 to MF3):
`git_argv` names `--git-dir=<root>/.git` and `--work-tree=<root>` before the subcommand, so a
local `core.worktree` or an inherited location variable cannot point the read at another
repository or work tree, and `reader_env` removes exactly the seven location variables
(`LOCATION_VARIABLES`) from the child's environment. `--no-optional-locks` keeps the read from
writing a refreshed index, so no `post-index-change` hook runs and the index is left as it was.

**The documented boundary (OD-3).** What the read cannot neutralize stays outside it:
repository-local clean filters, `$GIT_DIR/info/attributes` and other deliberate local
configuration (`.git/config`, `.git/hooks`, `.git/info/*`, index flags). The freeze-time Git
preflight (0050 §8) inspects those at the freeze and before the qualification. `core.fileMode` is
deliberately not overridden (OD-3, OD-A).
Standard library only; no I/O of its own.
"""

from __future__ import annotations

import os

# OD-2's location variables, exactly: removed from every reader's child environment (OQ-14).
LOCATION_VARIABLES: tuple[str, ...] = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
)

STATUS_ARGV: tuple[str, ...] = (
    "git",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.untrackedCache=false",
    "-c",
    f"core.excludesFile={os.devnull}",
    "-c",
    f"core.attributesFile={os.devnull}",
    "status",
    "--porcelain",
    "--untracked-files=all",
)


def reader_env(environ: dict[str, str] | None = None) -> dict[str, str]:
    """A copy of the mapping `environ` (default: this process's environment) without
    LOCATION_VARIABLES."""
    source = os.environ if environ is None else environ
    return {k: v for k, v in source.items() if k not in LOCATION_VARIABLES}


def git_argv(root: str | os.PathLike, *args: str) -> tuple[str, ...]:
    """`git` fixed to the repository at `root` (its `.git` directory and work tree), with
    `--no-optional-locks`, then `args` (global options and the subcommand)."""
    root = os.fspath(root)
    return ("git", f"--git-dir={root}/.git", f"--work-tree={root}", "--no-optional-locks", *args)


def status_clean(output: str | None) -> bool:
    """True only when STATUS_ARGV ran successfully and printed nothing. `output` is its stdout,
    or None when it failed, timed out or could not start: never a clean tree."""
    return type(output) is str and output.strip() == ""
