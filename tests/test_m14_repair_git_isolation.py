"""The M14 repair's Git isolation of the three authoritative clean-tree readers (OD-2, OD-3, S5-OD1,
S5-MF1 to MF3; 0050 §9; docs/decisions/0051): the system review's §5.5 items 1-8, each against
all three readers through their real process seams, in disposable repositories under a synthetic
HOME and XDG configuration directory. Every hostile setting is first shown to fool a plain git
command (the control), so each test proves the reader's own isolation, not a harmless setting.

Offline: only git runs (the readers' seams refuse every other program)."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_m14b4b_issue11 import (  # noqa: F401 - pytest fixtures
    _NoCluster,
    git_only,
    isolated,
    repo,
    run_git,
)

from safeops.experiment import source_tree as st
from safeops.experiment.campaign.execution import checkout as co
from safeops.experiment.qualification import harness as hz
from safeops.experiment.records import ProvenanceSource

NAMES = ("records", "harness", "checkout")


def observe(root: Path, runner=git_only) -> dict[str, tuple[str | None, bool]]:
    """Each reader's (HEAD it reports, tree clean)."""
    p = ProvenanceSource(repo_root=root, runner=runner, kubectl=_NoCluster(), topology_hash="x")
    prov = p.collect()
    commit, clean = hz.source_state(root, runner=runner)
    obs = co.observe_checkout(root, runner=runner)
    return {
        "records": (prov["safeops_commit"], prov["safeops_tree_dirty"] is False),
        "harness": (commit, clean),
        "checkout": (obs.head_commit, obs.tree_clean),
    }


def head(root: Path) -> str:
    return run_git(root, "rev-parse", "HEAD").strip()


def all_(value) -> dict:
    return dict.fromkeys(NAMES, value)


def plain(root: Path, *args: str) -> subprocess.CompletedProcess:
    """A plain git command, as an unisolated reader would run it: the control."""
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, timeout=60, check=False
    )


@pytest.fixture
def decoy(tmp_path, isolated) -> Path:  # noqa: F811
    """A clean, unrelated repository with a different HEAD."""
    root = tmp_path / "decoy"
    root.mkdir()
    run_git(root, "init", "-q")
    (root / "other.txt").write_text("decoy\n")
    run_git(root, "add", "other.txt")
    run_git(root, "commit", "-q", "-m", "decoy")
    return root


def capture(root: Path) -> list[tuple[list[str], dict | None]]:
    """Every git call each reader makes, with the environment it passes."""
    seen: list[tuple[list[str], dict | None]] = []

    def runner(argv, **kw):
        seen.append((list(argv), kw.get("env")))
        return git_only(argv, **kw)

    observe(root, runner)
    return [(a, env) for a, env in seen if a and a[0] == "git"]


def assert_isolated_calls(root: Path) -> None:
    calls = capture(root)
    assert len(calls) == 2 * len(NAMES)  # HEAD and status, once each, per reader
    for argv, env in calls:
        assert argv[1:4] == [f"--git-dir={root}/.git", f"--work-tree={root}", "--no-optional-locks"]
        assert env is not None and not set(env) & set(LOCATIONS), argv  # the literal seven


# --- 1. each location variable inherited, pointing at a decoy -------------------------------------


def _alternate_index(root: Path, tmp_path: Path) -> Path:
    """An alternate index in which tracked.txt is skip-worktree: a modification is invisible."""
    alt = tmp_path / "alt-index"
    shutil.copyfile(root / ".git" / "index", alt)
    env = {**os.environ, "GIT_INDEX_FILE": str(alt)}
    subprocess.run(
        ["git", "update-index", "--skip-worktree", "tracked.txt"],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        timeout=60,
    )
    return alt


def _value(name: str, root: Path, decoy_root: Path, tmp_path: Path) -> str:
    return {
        "GIT_DIR": str(decoy_root / ".git"),
        "GIT_WORK_TREE": str(decoy_root),
        "GIT_INDEX_FILE": str(_alternate_index(root, tmp_path)),
        "GIT_OBJECT_DIRECTORY": str(decoy_root / ".git" / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(decoy_root / ".git" / "objects"),
        "GIT_COMMON_DIR": str(decoy_root / ".git"),
        "GIT_CEILING_DIRECTORIES": str(root.parent),
    }[name]


def test_the_location_variables_are_exactly_od2s_seven() -> None:
    assert st.LOCATION_VARIABLES == LOCATIONS


LOCATIONS = (  # literal, not st.LOCATION_VARIABLES: a node per variable survives its removal
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CEILING_DIRECTORIES",
)


@pytest.mark.parametrize("name", LOCATIONS)
def test_an_inherited_location_variable_never_reaches_a_reader(
    name,
    repo,  # noqa: F811
    decoy,
    tmp_path,
    monkeypatch,
) -> None:
    intended = head(repo)
    monkeypatch.setenv(name, _value(name, repo, decoy, tmp_path))
    assert_isolated_calls(repo)
    assert all(name not in env for _, env in capture(repo))  # this variable, by name
    assert observe(repo) == all_((intended, True))
    (repo / "tracked.txt").write_text("two\n")  # a tracked modification
    if name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        control = plain(repo, "status", "--porcelain", "--untracked-files=all")
        assert " M tracked.txt" not in control.stdout  # the control: plain git is fooled
    assert observe(repo) == all_((intended, False))
    (repo / "tracked.txt").write_text("one\n")
    (repo / "untracked.txt").write_text("x\n")
    assert observe(repo) == all_((intended, False))
    (repo / "untracked.txt").unlink()
    (repo / "staged.txt").write_text("s\n")
    monkeypatch.delenv(name)
    run_git(repo, "add", "staged.txt")
    monkeypatch.setenv(name, _value(name, repo, decoy, tmp_path))
    assert observe(repo) == all_((intended, False))


# --- 2. a local core.worktree pointing at a decoy -------------------------------------------------


def test_a_local_core_worktree_cannot_redirect_the_read(repo, tmp_path) -> None:  # noqa: F811
    clean_copy = tmp_path / "copy"
    run_git(tmp_path, "clone", "-q", str(repo), str(clean_copy))
    intended = head(repo)
    run_git(repo, "config", "core.worktree", str(clean_copy))
    (repo / "tracked.txt").write_text("two\n")
    assert plain(repo / ".git", "status", "--porcelain").stdout == ""  # the control: fooled
    assert observe(repo) == all_((intended, False))


# --- 3. the masquerade: GIT_DIR and GIT_WORK_TREE together ----------------------------------------


def test_git_dir_with_git_work_tree_cannot_masquerade(repo, decoy, monkeypatch) -> None:  # noqa: F811
    intended = head(repo)
    monkeypatch.setenv("GIT_DIR", str(decoy / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy))
    assert plain(repo, "rev-parse", "HEAD").stdout.strip() == head(decoy) != intended
    (repo / "tracked.txt").write_text("two\n")
    assert observe(repo) == all_((intended, False))
    assert_isolated_calls(repo)


# --- 4. no index write, no hook, no fsmonitor, on a stat-dirty clean tree -------------------------


def _scope(scope: str, root: Path, home: Path, monkeypatch, key: str, value: str) -> None:
    if scope == "local":
        run_git(root, "config", key, value)
    elif scope == "global":
        section, _, rest = key.partition(".")
        sub, _, name = rest.rpartition(".")
        header = f'[{section} "{sub}"]' if sub else f"[{section}]"
        with (home / "gitconfig").open("a") as f:
            f.write(f'{header}\n\t{name} = "{value}"\n')
    elif scope == "count":
        n = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
        monkeypatch.setenv(f"GIT_CONFIG_KEY_{n}", key)
        monkeypatch.setenv(f"GIT_CONFIG_VALUE_{n}", value)
        monkeypatch.setenv("GIT_CONFIG_COUNT", str(n + 1))
    else:
        old = os.environ.get("GIT_CONFIG_PARAMETERS", "")
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"{old} '{key}'='{value}'".strip())


SCOPES = ("local", "global", "count", "parameters")


def _hooks(root: Path, tmp_path: Path) -> tuple[Path, Path]:
    marker = tmp_path / "HOOK-RAN"
    hook = root / ".git" / "hooks" / "post-index-change"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f'#!/bin/sh\necho post-index-change >> "{marker}"\n')
    hook.chmod(0o755)
    monitor = tmp_path / "fsmonitor.sh"
    monitor.write_text(f'#!/bin/sh\necho fsmonitor >> "{marker}"\nexit 1\n')
    monitor.chmod(0o755)
    return marker, monitor


def _stat_dirty(root: Path) -> None:
    path = root / "tracked.txt"
    st_ = path.stat()
    os.utime(path, ns=(st_.st_atime_ns, st_.st_mtime_ns + 5_000_000_000))


@pytest.mark.parametrize("scope", SCOPES)
def test_a_stat_dirty_clean_tree_is_read_without_writing_the_index_or_running_hooks(
    scope,
    repo,  # noqa: F811
    isolated,  # noqa: F811
    tmp_path,
    monkeypatch,
) -> None:
    marker, monitor = _hooks(repo, tmp_path)
    _scope(scope, repo, isolated, monkeypatch, "core.fsmonitor", str(monitor))
    _stat_dirty(repo)
    index = repo / ".git" / "index"
    before = (index.read_bytes(), index.stat().st_mtime_ns)
    assert observe(repo) == all_((head(repo), True))
    assert (index.read_bytes(), index.stat().st_mtime_ns) == before
    assert not marker.exists()
    plain(repo, "status", "--porcelain")  # the control: plain status writes and runs both
    assert marker.exists()
    assert (index.read_bytes(), index.stat().st_mtime_ns) != before


@pytest.mark.parametrize("scope", ("local", "count"))
def test_a_builtin_fsmonitor_daemon_is_never_started(scope, repo, isolated, monkeypatch) -> None:  # noqa: F811
    if plain(repo, "fsmonitor--daemon", "status").returncode not in (0, 1):
        pytest.skip("this git has no builtin fsmonitor daemon")
    _scope(scope, repo, isolated, monkeypatch, "core.fsmonitor", "true")
    try:
        _stat_dirty(repo)
        assert observe(repo) == all_((head(repo), True))
        status = plain(repo, "fsmonitor--daemon", "status")
        assert status.returncode != 0 and "not watching" in (status.stdout + status.stderr)
    finally:
        plain(repo, "-c", "core.fsmonitor=true", "fsmonitor--daemon", "stop")


# --- 5. the effective configuration under each injection scope ------------------------------------

READER_OPTIONS = st.STATUS_ARGV[1:-3]  # the -c pairs, before the status subcommand
EXPECTED = {
    "core.fsmonitor": "false",
    "core.untrackedcache": "false",
    "core.attributesfile": os.devnull,
}


def test_the_reader_options_are_the_four_neutralizing_pairs() -> None:
    assert READER_OPTIONS == (
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        f"core.excludesFile={os.devnull}",
        "-c",
        f"core.attributesFile={os.devnull}",
    )


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize("key", sorted(EXPECTED))
def test_the_effective_configuration_is_neutralized_in_every_scope(
    key,
    scope,
    repo,  # noqa: F811
    isolated,  # noqa: F811
    monkeypatch,
) -> None:
    hostile = {"core.attributesfile": "/tmp/hostile-attributes"}.get(key, "true")
    _scope(scope, repo, isolated, monkeypatch, key, hostile)
    assert plain(repo, "config", "--get", key).stdout.strip() == hostile  # the control
    argv = st.git_argv(repo, *READER_OPTIONS, "config", "--get", key)
    proc = subprocess.run(
        argv, env=st.reader_env(), capture_output=True, text=True, timeout=60, check=False
    )
    assert proc.stdout.strip() == EXPECTED[key]


# --- 6. a user-level attributes file and clean filter cannot hide a modification -----------------


def _original(tmp_path: Path) -> str:
    """A clean filter that always yields the committed content: it hides any modification."""
    original = tmp_path / "original.txt"
    original.write_text("one\n")
    return f"cat {original}"


@pytest.mark.parametrize("scope", ("global", "count"))
def test_a_user_attributes_file_with_a_clean_filter_cannot_hide_a_modification(
    scope,
    repo,  # noqa: F811
    isolated,  # noqa: F811
    tmp_path,
    monkeypatch,
) -> None:
    attributes = tmp_path / "user-attributes"
    attributes.write_text("tracked.txt filter=hide\n")
    _scope(scope, repo, isolated, monkeypatch, "core.attributesFile", str(attributes))
    _scope(scope, repo, isolated, monkeypatch, "filter.hide.clean", _original(tmp_path))
    (repo / "tracked.txt").write_text("two\n")  # the same size as "one\n"
    _stat_dirty(repo)
    assert plain(repo, "status", "--porcelain").stdout == ""  # the control: hidden from git
    assert observe(repo) == all_((head(repo), False))


# --- 7. failures stay dirty -----------------------------------------------------------------------


@pytest.mark.parametrize("failure", ("exit-1", "timeout", "oserror"))
def test_a_failing_or_timing_out_status_read_is_dirty(failure, repo) -> None:  # noqa: F811
    def runner(argv, **kw):
        if "status" in argv:
            if failure == "exit-1":
                return subprocess.CompletedProcess(argv, 1, "", "")
            if failure == "timeout":
                raise subprocess.TimeoutExpired(argv, 1)
            raise OSError("cannot start")
        return git_only(argv, **kw)

    assert observe(repo, runner) == all_((head(repo), False))


def test_an_unreadable_head_is_no_commit_and_never_clean_for_the_surface(repo) -> None:  # noqa: F811
    def runner(argv, **kw):
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return git_only(argv, **kw)

    seen = observe(repo, runner)
    assert seen["records"][0] == "" or seen["records"][0] is None
    assert seen["harness"] == (None, False)
    assert seen["checkout"][0] is None


def test_a_real_clean_repository_stays_clean(repo) -> None:  # noqa: F811
    assert observe(repo) == all_((head(repo), True))


def test_the_reads_name_a_plain_git_directory(repo) -> None:  # noqa: F811
    """The campaign checkout is a normal clone: `.git` is a directory, which `--git-dir` names."""
    assert (repo / ".git").is_dir()
    assert st.git_argv(repo, "x")[1] == f"--git-dir={repo}/.git"


def test_reader_env_removes_exactly_the_location_variables() -> None:
    env = {name: "x" for name in st.LOCATION_VARIABLES}
    env.update({"PATH": "/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": "/h"})
    assert st.reader_env(env) == {"PATH": "/bin", "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": "/h"}
    assert st.reader_env({}) == {}


# --- 8. the documented boundary (OD-3) ------------------------------------------------------------


def test_the_boundary_a_repository_local_filter_can_still_hide_a_modification(
    repo,  # noqa: F811
    tmp_path,
) -> None:
    """Expected and pinned: repository-local `.git/info/attributes` plus a local clean filter are
    deliberate local configuration the read cannot neutralize (OD-3). The freeze-time Git
    preflight (item 6) inspects them at the freeze and before the qualification."""
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("tracked.txt filter=hide\n")
    run_git(repo, "config", "filter.hide.clean", _original(tmp_path))
    (repo / "tracked.txt").write_text("two\n")
    _stat_dirty(repo)
    assert observe(repo) == all_((head(repo), True))
