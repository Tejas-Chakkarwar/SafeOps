"""Issue #11 (M14B-4b; docs/decisions/0049 §2): every authoritative clean-tree reader detects
staged, unstaged and untracked changes independently of user Git configuration, never executes a
configured fsmonitor hook, treats ignored files by the existing policy, and all of them agree.

The three readers are exercised exactly as production runs them, against real throwaway Git
repositories under tmp_path (git is the only process started; anything else is refused):
- run-record provenance: `records.ProvenanceSource.collect()["safeops_tree_dirty"]`;
- the M11C qualification and M11D smoke surface: `qualification.harness.source_state`;
- the campaign checkout observation (campaign opening, the qualification family surface and every
  admission's `source`): `campaign.execution.checkout.observe_checkout`.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

import pytest

from safeops.experiment import source_tree as st
from safeops.experiment.campaign.execution import checkout as co
from safeops.experiment.qualification import harness as hz
from safeops.experiment.records import ProvenanceSource

REPO = Path(__file__).resolve().parent.parent
_GIT_ENV = (
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
)


def git_only(argv, **kw):
    """The production seam with only git allowed: every other program is refused offline."""
    if not argv or argv[0] != "git":
        raise OSError("offline: only git may run here")
    return subprocess.run(argv, **kw)


class _NoCluster:
    def read(self, *args):
        raise RuntimeError("offline")


def _desired_state(root: Path) -> None:
    """The one committed file run provenance hashes (topology_hash is supplied)."""
    (root / "config").mkdir(exist_ok=True)
    (root / "config" / "desired_state.yaml").write_text("{}\n")


def records_clean(root: Path) -> bool:
    p = ProvenanceSource(repo_root=root, runner=git_only, kubectl=_NoCluster(), topology_hash="x")
    return p.collect()["safeops_tree_dirty"] is False


def harness_clean(root: Path) -> bool:
    return hz.source_state(root, runner=git_only)[1]


def checkout_clean(root: Path) -> bool:
    return co.observe_checkout(root, runner=git_only).tree_clean


READERS = {"records": records_clean, "harness": harness_clean, "checkout": checkout_clean}


def verdicts(root: Path) -> dict[str, bool]:
    return {name: reader(root) for name, reader in READERS.items()}


@pytest.fixture
def isolated(tmp_path, monkeypatch) -> Path:
    """No inherited Git configuration: an empty global file of our own, no system file, and no
    configuration or repository selection through the environment."""
    for name in _GIT_ENV:
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    (home / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("HOME", str(home))
    return home


def run_git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false"]
        + list(args),
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


@pytest.fixture
def repo(tmp_path, isolated) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-q")
    (root / "tracked.txt").write_text("one\n")
    (root / ".gitignore").write_text("ignored-by-policy/\n*.pyc\n")
    _desired_state(root)
    run_git(root, "add", "tracked.txt", ".gitignore", "config/desired_state.yaml")
    run_git(root, "commit", "-q", "-m", "initial")
    return root


ALL_CLEAN = {"records": True, "harness": True, "checkout": True}
ALL_DIRTY = {"records": False, "harness": False, "checkout": False}


# --- the shared semantics -------------------------------------------------------------------------


def test_the_status_argv_is_exactly_the_issue_11_semantics() -> None:
    assert st.STATUS_ARGV == (
        "git",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        f"core.excludesFile={os.devnull}",
        "-c",  # the M14 repair (OD-2; decision 0051)
        f"core.attributesFile={os.devnull}",
        "status",
        "--porcelain",
        "--untracked-files=all",
    )


@pytest.mark.parametrize(
    ("output", "clean"),
    [("", True), ("\n", True), (None, False), (" M x\n", False), ("?? y\n", False), (b"", False)],
)
def test_status_clean_is_clean_only_for_empty_successful_output(output, clean) -> None:
    assert st.status_clean(output) is clean


@pytest.mark.parametrize("name", sorted(READERS))
def test_each_reader_runs_exactly_the_shared_argv(tmp_path, name) -> None:
    _desired_state(tmp_path)
    seen = []

    def runner(argv, **kw):
        seen.append((list(argv), kw.get("env")))
        out = "f" * 40 + "\n" if "rev-parse" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    {
        "records": lambda: ProvenanceSource(
            repo_root=tmp_path, runner=runner, kubectl=_NoCluster(), topology_hash="x"
        ).collect(),
        "harness": lambda: hz.source_state(tmp_path, runner=runner),
        "checkout": lambda: co.observe_checkout(tmp_path, runner=runner),
    }[name]()
    # The M14 repair (S5-OD1; decision 0051): both git reads are fixed to the repository and
    # run with the location variables removed; the status read is exactly STATUS_ARGV's options.
    git_calls = [(a, env) for a, env in seen if a[0] == "git"]
    assert [a for a, _ in git_calls] == [
        list(st.git_argv(tmp_path, "rev-parse", "HEAD")),
        list(st.git_argv(tmp_path, *st.STATUS_ARGV[1:])),
    ]
    for _, env in git_calls:
        assert env is not None and not set(env) & set(st.LOCATION_VARIABLES)


def test_no_production_module_reads_git_status_except_through_the_shared_argv() -> None:
    """One semantics: `--porcelain` appears in exactly one production module, and each of the
    three authoritative readers uses STATUS_ARGV and status_clean."""
    holders = sorted(
        str(p.relative_to(REPO))
        for p in (REPO / "safeops").rglob("*.py")
        if any(
            isinstance(n, ast.Constant) and n.value == "--porcelain"
            for n in ast.walk(ast.parse(p.read_text()))
        )
    )
    assert holders == ["safeops/experiment/source_tree.py"]
    for rel in (
        "safeops/experiment/records.py",
        "safeops/experiment/qualification/harness.py",
        "safeops/experiment/campaign/execution/checkout.py",
    ):
        names = {
            n.id for n in ast.walk(ast.parse((REPO / rel).read_text())) if isinstance(n, ast.Name)
        }
        assert {"STATUS_ARGV", "status_clean"} <= names, rel


def test_the_smoke_and_campaign_paths_reach_only_these_readers() -> None:
    """The M11D smoke reads its surface through the harness's `source` (source_state); the
    campaign's opening and admissions through observe_checkout (production's CheckoutFeed)."""
    harness = (REPO / "safeops/experiment/qualification/harness.py").read_text()
    assert "return source_state(REPO_ROOT)" in harness
    coordinator = (REPO / "safeops/experiment/smoke/coordinator.py").read_text()
    assert "source=harness.source" in coordinator
    production = (REPO / "safeops/experiment/campaign/execution/production.py").read_text()
    assert "observe: Callable[[Path], CheckoutObservation] = observe_checkout" in production
    calls = [
        n
        for n in ast.walk(ast.parse(production))
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "observe_checkout"
    ]
    assert len(calls) == 1  # opening's one observation; admissions use CheckoutFeed


# --- real repositories: every reader, one verdict -------------------------------------------------


def test_a_clean_tree_is_clean_for_every_reader(repo) -> None:
    assert verdicts(repo) == ALL_CLEAN


def test_a_staged_change_is_dirty_for_every_reader(repo) -> None:
    (repo / "new.txt").write_text("x\n")
    run_git(repo, "add", "new.txt")
    assert verdicts(repo) == ALL_DIRTY


def test_an_unstaged_change_is_dirty_for_every_reader(repo) -> None:
    (repo / "tracked.txt").write_text("two\n")
    assert verdicts(repo) == ALL_DIRTY


def test_an_untracked_file_is_dirty_for_every_reader(repo) -> None:
    (repo / "untracked.txt").write_text("x\n")
    assert verdicts(repo) == ALL_DIRTY


def test_an_untracked_file_in_an_untracked_directory_is_dirty(repo) -> None:
    (repo / "d" / "e").mkdir(parents=True)
    (repo / "d" / "e" / "f.txt").write_text("x\n")
    assert verdicts(repo) == ALL_DIRTY


def test_a_repository_git_cannot_read_is_dirty_for_every_reader(tmp_path, isolated) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    _desired_state(plain)
    assert verdicts(plain) == ALL_DIRTY  # not a repository: fail closed


# --- status.showUntrackedFiles=no in every configuration scope ------------------------------------


def _hidden_by_plain_status(root: Path) -> bool:
    """The control: the pre-issue-#11 probe (`git status --porcelain`) hides the file."""
    return run_git(root, "status", "--porcelain") == ""


def test_local_show_untracked_files_no_cannot_hide_an_untracked_file(repo) -> None:
    (repo / "untracked.txt").write_text("x\n")
    run_git(repo, "config", "status.showUntrackedFiles", "no")
    assert _hidden_by_plain_status(repo)
    assert verdicts(repo) == ALL_DIRTY


def test_global_show_untracked_files_no_cannot_hide_an_untracked_file(repo, isolated) -> None:
    (repo / "untracked.txt").write_text("x\n")
    (isolated / "gitconfig").write_text("[status]\n\tshowUntrackedFiles = no\n")
    assert _hidden_by_plain_status(repo)
    assert verdicts(repo) == ALL_DIRTY


def test_environment_show_untracked_files_no_cannot_hide_an_untracked_file(
    repo, monkeypatch
) -> None:
    (repo / "untracked.txt").write_text("x\n")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "status.showUntrackedFiles")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "no")
    assert _hidden_by_plain_status(repo)
    assert verdicts(repo) == ALL_DIRTY


def test_command_parameter_show_untracked_files_no_cannot_hide_an_untracked_file(
    repo, monkeypatch
) -> None:
    (repo / "untracked.txt").write_text("x\n")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'status.showuntrackedfiles'='no'")
    assert _hidden_by_plain_status(repo)
    assert verdicts(repo) == ALL_DIRTY


# --- user excludes files cannot hide an untracked file --------------------------------------------


def test_a_global_excludes_file_cannot_hide_an_untracked_file(repo, isolated) -> None:
    (repo / "untracked.txt").write_text("x\n")
    (isolated / "ignore").write_text("untracked.txt\n")
    (isolated / "gitconfig").write_text(f"[core]\n\texcludesFile = {isolated / 'ignore'}\n")
    assert _hidden_by_plain_status(repo)
    assert verdicts(repo) == ALL_DIRTY


def test_the_default_xdg_excludes_file_cannot_hide_an_untracked_file(repo, isolated) -> None:
    (repo / "untracked.txt").write_text("x\n")
    (isolated / "xdg" / "git").mkdir(parents=True)
    (isolated / "xdg" / "git" / "ignore").write_text("untracked.txt\n")
    assert _hidden_by_plain_status(repo)
    assert verdicts(repo) == ALL_DIRTY


# --- ignored files: the existing policy -----------------------------------------------------------


def test_a_file_the_repository_gitignore_ignores_is_not_dirty(repo) -> None:
    (repo / "ignored-by-policy").mkdir()
    (repo / "ignored-by-policy" / "run.json").write_text("{}\n")
    (repo / "x.pyc").write_bytes(b"\0")
    assert verdicts(repo) == ALL_CLEAN


def test_a_file_the_repository_info_exclude_ignores_is_not_dirty(repo) -> None:
    (repo / "local-only.txt").write_text("x\n")
    with open(repo / ".git" / "info" / "exclude", "a") as f:
        f.write("local-only.txt\n")
    assert verdicts(repo) == ALL_CLEAN


def test_an_ignored_file_beside_an_untracked_one_is_still_dirty(repo) -> None:
    (repo / "x.pyc").write_bytes(b"\0")
    (repo / "untracked.txt").write_text("x\n")
    assert verdicts(repo) == ALL_DIRTY


# --- a configured fsmonitor hook is never executed ------------------------------------------------


def _hook(root: Path, tmp_path: Path) -> tuple[Path, Path]:
    sentinel = tmp_path / "HOOK-RAN"
    hook = tmp_path / "fsmonitor-hook.sh"
    hook.write_text(f'#!/bin/sh\necho ran >> "{sentinel}"\nexit 1\n')
    hook.chmod(0o755)
    return hook, sentinel


def test_a_locally_configured_fsmonitor_hook_is_never_executed(repo, tmp_path) -> None:
    hook, sentinel = _hook(repo, tmp_path)
    run_git(repo, "config", "core.fsmonitor", str(hook))
    run_git(repo, "status", "--porcelain")  # the control: plain status does run it
    assert sentinel.exists()
    sentinel.unlink()
    assert verdicts(repo) == ALL_CLEAN
    (repo / "untracked.txt").write_text("x\n")
    assert verdicts(repo) == ALL_DIRTY
    assert not sentinel.exists()


def test_an_environment_configured_fsmonitor_hook_is_never_executed(
    repo, tmp_path, monkeypatch
) -> None:
    hook, sentinel = _hook(repo, tmp_path)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(hook))
    run_git(repo, "status", "--porcelain")
    assert sentinel.exists()
    sentinel.unlink()
    (repo / "untracked.txt").write_text("x\n")
    assert verdicts(repo) == ALL_DIRTY
    assert not sentinel.exists()


# --- all hostile configuration at once ------------------------------------------------------------


def test_every_reader_agrees_under_every_hostile_setting_together(
    repo, isolated, tmp_path, monkeypatch
) -> None:
    hook, sentinel = _hook(repo, tmp_path)
    (isolated / "ignore").write_text("*\n")
    (isolated / "gitconfig").write_text(
        f"[status]\n\tshowUntrackedFiles = no\n[core]\n\texcludesFile = {isolated / 'ignore'}\n"
        f"\tfsmonitor = {hook}\n\tuntrackedCache = true\n"
    )
    run_git(repo, "config", "status.showUntrackedFiles", "no")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'status.showuntrackedfiles'='no'")
    assert verdicts(repo) == ALL_CLEAN
    (repo / "untracked.txt").write_text("x\n")
    assert verdicts(repo) == ALL_DIRTY
    (repo / "untracked.txt").unlink()
    (repo / "tracked.txt").write_text("changed\n")
    assert verdicts(repo) == ALL_DIRTY
    assert not sentinel.exists()
