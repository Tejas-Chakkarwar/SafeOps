"""The freeze-time Git preflight tool, scripts/freeze_git_preflight.py (Decision 0050 §8; owner
ruling 2; OD-3, OD-4, OD-A, OD-A2; the owner's answers OQ-1 to OQ-8 in Decision 0051 §1; RP-1 to
RP-8; docs/decisions/0051 §3.7).

Every case runs in a disposable repository under a synthetic HOME and XDG configuration directory.
The tool's own environment is an explicit mapping with no GIT_ variable; its Git children get the
test seam GIT_CONFIG_NOSYSTEM, GIT_ATTR_NOSYSTEM and a synthetic GIT_CONFIG_SYSTEM, and a synthetic
built-in directory, so no test ever reads the host's built-in, system, global, XDG or local Git
configuration. Fixture repositories are built by Git with a synthetic template and an isolated
configuration of their own. A logging `git` shim records every Git command the tool runs. Fake
tokens are generated at run time, never committed, and must never reach the output.

Offline: only git (and the shim) runs."""

from __future__ import annotations

import ast
import hashlib
import importlib.util
import io
import os
import secrets
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "scripts" / "freeze_git_preflight.py"
REAL_GIT = shutil.which("git")
REAL_PATH = os.environ.get("PATH", "")
ROOT = os.geteuid() == 0


def _load():
    spec = importlib.util.spec_from_file_location("freeze_git_preflight", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve string annotations through it
    spec.loader.exec_module(module)
    return module


P = _load()

needs_unreadable = pytest.mark.skipif(ROOT, reason="file permissions do not bind root")


def fake_token() -> str:
    """A fresh fake token per test: built at run time, never a committed literal."""
    return "zq" + secrets.token_hex(12)


class World:
    """One disposable repository with its synthetic HOME, XDG, system and built-in files."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.home = tmp / "home"
        self.xdg = self.home / "xdg"
        self.system_dir = tmp / "system"
        self.system = self.system_dir / "gitconfig"
        self.builtin = tmp / "builtin"
        self.bin = tmp / "bin"
        self.log = tmp / "git-calls.log"
        self.repo = tmp / "repo"
        self.fixture_global = tmp / "fixture-global"
        self.extra_environ: dict[str, str] = {}
        self.use_xdg = True
        for d in (self.home, self.xdg, self.system_dir, self.builtin, self.bin):
            d.mkdir(parents=True)
        self.fixture_global.write_text("")
        self.log.write_text("")
        shim = self.bin / "git"
        shim.write_text(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> '{self.log}'\n"
            'if [ -n "$M14R_SHIM_STDERR" ]; then\n'
            '  printf "fatal: %s\\n" "$M14R_SHIM_STDERR" >&2\n'
            "fi\n"
            f"exec '{REAL_GIT}' \"$@\"\n"
        )
        shim.chmod(0o755)
        self._build_repo()

    # -- the fixture repository (built with Git's isolated configuration, never the tool's) --

    def fixture_env(self) -> dict[str, str]:
        return {
            "PATH": REAL_PATH,
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.xdg),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(self.fixture_global),
        }

    def g(self, *args: str, env: dict | None = None, check: bool = True) -> str:
        argv = [
            REAL_GIT,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@localhost",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "init.defaultBranch=main",
            *args,
        ]
        proc = subprocess.run(
            argv,
            cwd=self.repo if self.repo.exists() else self.tmp,
            env=env or self.fixture_env(),
            capture_output=True,
            timeout=60,
            check=False,
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"fixture git {args[:2]} failed")
        return proc.stdout.decode()

    def _build_repo(self) -> None:
        templates = self.tmp / "templates"
        (templates / "hooks").mkdir(parents=True)
        (templates / "hooks" / "pre-commit.sample").write_text("#!/bin/sh\nexit 0\n")
        (templates / "info").mkdir()
        (templates / "info" / "exclude").write_text(
            "# git ls-files --others --exclude-from=.git/info/exclude\n"
            "# Lines that start with '#' are comments.\n"
            "\n"
        )
        self.g("init", "-q", f"--template={templates}", str(self.repo))
        self.write("tracked.txt", "one\n")
        self.write("src/a.py", "x = 1\n")
        self.write("dir with space/file one.txt", "two\n")
        self.write(".gitignore", "*.log\nbuild/\n")
        self.g("add", "-A")
        self.g("commit", "-q", "-m", "initial")
        self.write("x.log", "ignored\n")
        self.write("build/out.o", "ignored\n")

    def write(self, rel: str, text: str, base: Path | None = None) -> Path:
        path = (base or self.repo) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def commit(self, *paths: str) -> None:
        self.g("add", "--", *paths)
        self.g("commit", "-q", "-m", "more")

    # -- the tool --

    def environ(self) -> dict[str, str]:
        env = {"PATH": f"{self.bin}{os.pathsep}{REAL_PATH}", "HOME": str(self.home)}
        if self.use_xdg:
            env["XDG_CONFIG_HOME"] = str(self.xdg)
        env.update(self.extra_environ)
        return env

    def git_env(self) -> dict[str, str]:
        return {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": str(self.system),
        }

    def run(self) -> tuple[int, str]:
        self.log.write_text("")
        buf = io.StringIO()
        rc = P.run(self.repo, self.environ(), buf, git_env=self.git_env(), builtin_dir=self.builtin)
        return rc, buf.getvalue()

    def calls(self) -> list[str]:
        return [line for line in self.log.read_text().splitlines() if line]

    # -- configuration files --

    @property
    def global_file(self) -> Path:
        return self.home / ".gitconfig"

    @property
    def xdg_file(self) -> Path:
        return self.xdg / "git" / "config"

    @property
    def local_file(self) -> Path:
        return self.repo / ".git" / "config"

    def scope_file(self, scope: str) -> Path:
        return {
            "worktree": self.repo / ".git" / "config.worktree",
            "global": self.global_file,
            "xdg": self.xdg_file,
            "system": self.system,
            "builtin": self.builtin / "gitconfig",
            "included": self.home / "included.cfg",
        }[scope]

    def set_scope(self, scope: str, text: str) -> None:
        """Put `text` in one non-local scope; `included` goes through a global include.path."""
        path = self.scope_file(scope)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if scope == "included":
            self.global_file.write_text("[include]\n\tpath = included.cfg\n")

    def add_local(self, text: str) -> None:
        with self.local_file.open("a") as fh:
            fh.write(text)


@pytest.fixture
def world(tmp_path) -> World:
    return World(tmp_path)


def lines(out: str) -> list[str]:
    return out.splitlines()


def verdict(out: str) -> tuple[str, str]:
    """(status, check) of the last check line before OVERALL."""
    checks = [line for line in lines(out) if line.split(" ", 1)[0] in ("PASS", "FAIL", "STOP")]
    status, rest = checks[-1].split(" ", 1)
    return status, rest.split(":", 1)[0]


def snapshot(root: Path, skip: Path | None = None) -> dict[str, tuple]:
    """Every entry under root: kind, mode, size, mtime and content hash (files)."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            path = Path(dirpath) / name
            if skip is not None and path == skip:
                continue
            st = os.lstat(path)
            digest = None
            if stat.S_ISREG(st.st_mode) and os.access(path, os.R_OK):
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            out[str(path.relative_to(root))] = (st.st_mode, st.st_size, st.st_mtime_ns, digest)
    return out


def unreadable(path: Path):
    """chmod 000 for the duration of a test; restored by the fixture-scoped finalizer."""
    path.chmod(0)
    return path


@pytest.fixture
def restore_modes():
    changed: list[Path] = []
    yield changed
    for path in changed:
        try:
            path.chmod(0o755 if path.is_dir() else 0o644)
        except OSError:
            pass


# --- the tool's structure (pins) ------------------------------------------------------------------


def test_the_tool_imports_only_the_standard_library() -> None:
    tree = ast.parse(TOOL.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            names.add(node.module.split(".")[0])
    assert names - {"__future__"} <= set(sys.stdlib_module_names)
    assert not any(n.startswith("safeops") for n in names)


def test_no_safeops_module_imports_scripts() -> None:
    for path in sorted((REPO / "safeops").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            for mod in mods:
                assert not mod.startswith("scripts"), path
                assert "freeze_git_preflight" not in mod, path


def test_the_tool_parses_under_python_3_9() -> None:
    """The operator runs `python3 -I` with whatever python3 the shell provides."""
    ast.parse(TOOL.read_text(), feature_version=(3, 9))


def test_main_passes_no_test_seam() -> None:
    tree = ast.parse(TOOL.read_text())
    (main,) = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main"]
    calls = [
        n
        for n in ast.walk(main)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "run"
    ]
    assert len(calls) == 1 and calls[0].keywords == []
    assert ast.unparse(calls[0].args[1]) == "os.environ"


def test_the_checks_run_in_the_frozen_order() -> None:
    assert [c.__name__ for c in P.STEP_1] == [
        "check_environment",
        "check_locations",
        "check_readability",
        "check_local",
        "check_scopes",
        "check_hooks",
        "check_info",
        "check_attributes",
    ]
    assert [c.__name__ for c in P.STEP_2] == ["check_index_flags", "check_ignored"]


def test_exit_codes() -> None:
    assert P.EXIT == {"PASS": 0, "FAIL": 1, "STOP": 3}
    assert P.EXIT_USAGE == 2


def test_the_printable_key_names_are_exactly_od_a2s_six() -> None:
    assert P.ALLOWED_KEYS == (
        "core.worktree",
        "core.fsmonitor",
        "core.hookspath",
        "core.attributesfile",
        "core.filemode",
        "include.path",
    )


OQ4 = """add advice alias am apply author blame branch browser bundle checkout clean clone color
column commit commitgraph committer completion core credential diff difftool extensions fastimport
feature fetch filter format fsck fsmonitor gc gitcvs gitweb gpg grep gui guitool help http i18n
imap include includeif index init instaweb interactive log lsrefs mailinfo mailmap maintenance man
merge mergetool notes pack pager pretty protocol pull push rebase receive remote remotes repack
rerere revert safe sendemail sendpack sequence showbranch sparse splitindex ssh stash status
submodule tag tar trace2 transfer uploadarchive uploadpack url user versionsort web worktree"""


def test_the_namespace_list_is_oq4() -> None:
    assert P.NAMESPACES == tuple(OQ4.split())
    assert "lfs" not in P.NAMESPACES


def test_the_environment_names_are_oq7() -> None:
    assert P.GIT_ENV_NAMES == (
        "GIT_ASKPASS",
        "GIT_EDITOR",
        "GIT_PAGER",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_CEILING_DIRECTORIES",
        "GIT_CONFIG",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_CONFIG_COUNT",
        "GIT_CONFIG_PARAMETERS",
        "GIT_OPTIONAL_LOCKS",
        "GIT_TERMINAL_PROMPT",
        "GIT_SSH",
        "GIT_SSH_COMMAND",
        "GIT_TRACE",
    )
    assert P.INFO_NAMES == ("exclude", "attributes", "sparse-checkout", "grafts")


def test_the_core_table_is_oq2() -> None:
    assert P.CORE_BY_ATTRIBUTE_CHECK == ("core.attributesfile",)
    assert P.CORE_NEUTRALIZED == ("core.excludesfile", "core.untrackedcache", "core.fsmonitor")
    assert P.CORE_NO_EFFECT == (
        "core.editor",
        "core.pager",
        "core.askpass",
        "core.sshcommand",
        "core.commentchar",
        "core.abbrev",
        "core.quotepath",
        "core.logallrefupdates",
    )
    assert P.CORE_ALWAYS_STOP == ("core.worktree", "core.hookspath")
    assert P.LOCAL_FORBIDDEN_KEYS == (
        "core.worktree",
        "core.fsmonitor",
        "core.hookspath",
        "core.attributesfile",
    )
    assert P.LOCAL_FORBIDDEN_SECTIONS == ("include", "includeif", "filter")
    assert P.RELEVANT_SECTIONS == ("core", "filter", "diff", "include", "includeif")


def test_the_git_options_neutralize_fsmonitor_and_hooks() -> None:
    assert P.GIT_OPTIONS == (
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
    )


def test_the_ignored_set_read_uses_the_clean_tree_reads_neutralizing_options() -> None:
    from safeops.experiment import source_tree

    def settings(argv) -> set[str]:
        return {argv[i + 1] for i, a in enumerate(argv) if a == "-c"}

    assert settings(source_tree.STATUS_ARGV) <= settings(P.GIT_OPTIONS + P.IGNORED_SET_OPTIONS)


# --- the pristine repository passes ---------------------------------------------------------------


def test_a_pristine_repository_passes_every_check(world) -> None:
    rc, out = world.run()
    assert rc == 0
    assert lines(out)[-1] == "OVERALL PASS"
    passed = [line.split(":")[0] for line in lines(out) if line.startswith("PASS ")]
    assert passed == [
        "PASS environment",
        "PASS locations",
        "PASS readability",
        "PASS local",
        "PASS scopes",
        "PASS hooks",
        "PASS info",
        "PASS attributes",
        "PASS index",
        "PASS ignored",
    ]
    assert "    .gitignore:1 *.log n=1" in lines(out)
    assert "    .gitignore:2 build/ n=1" in lines(out)


def test_every_git_command_carries_the_step_1_options_and_step_2_comes_last(world) -> None:
    rc, _ = world.run()
    assert rc == 0
    calls = world.calls()
    options = " ".join(P.GIT_OPTIONS)
    assert calls and all(c.startswith(options + " ") for c in calls)
    subcommands = [c[len(options) + 1 :].split(" ")[0] for c in calls]
    assert subcommands[0] == "config" and "--system --edit" in calls[0]
    first_step_2 = next(i for i, c in enumerate(calls) if "ls-files -v" in c)
    assert all("check-attr" not in c for c in calls[first_step_2:])
    assert [i for i, c in enumerate(calls) if "check-attr" in c] == [first_step_2 - 1]
    assert "check-ignore" in calls[-1]


def test_the_tool_writes_nothing(world) -> None:
    before = snapshot(world.tmp, skip=world.log)
    rc, _ = world.run()
    assert rc == 0
    assert snapshot(world.tmp, skip=world.log) == before
    (world.repo / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\n")
    before = snapshot(world.tmp, skip=world.log)
    rc, _ = world.run()
    assert rc == 3
    assert snapshot(world.tmp, skip=world.log) == before


# --- environment (R6; RP-7; OQ-7) -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["GIT_ASKPASS", "GIT_EDITOR", "GIT_PAGER", "GIT_DIR"])
def test_a_documented_git_variable_stops_by_name_before_any_git_command(world, name) -> None:
    world.extra_environ[name] = "/x"
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "environment"))
    assert f"    {name} n=1" in lines(out)
    assert world.calls() == []


def test_environment_configuration_stops_without_naming_or_printing_values(world, capfd) -> None:
    tok = fake_token()
    world.extra_environ.update(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.https://{tok}@example.invalid/.insteadof",
            "GIT_CONFIG_VALUE_0": tok,
        }
    )
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "environment"))
    assert "    GIT_CONFIG_COUNT n=1" in lines(out)
    assert "    (other GIT_ variable) n=2" in lines(out)
    assert world.calls() == []
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err


def test_an_undocumented_git_variable_name_is_never_printed(world) -> None:
    tok = fake_token().upper()
    world.extra_environ[f"GIT_{tok}"] = "1"
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "environment"))
    assert tok not in out
    assert "    (other GIT_ variable) n=1" in lines(out)


def test_an_environment_fsmonitor_never_runs(world) -> None:
    sentinel = world.tmp / "fsmonitor-ran"
    hook = world.write("fsmon.sh", f"#!/bin/sh\ntouch '{sentinel}'\nexit 1\n", base=world.tmp)
    hook.chmod(0o755)
    world.extra_environ.update(
        {
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.fsmonitor",
            "GIT_CONFIG_VALUE_0": str(hook),
        }
    )
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "environment"))
    assert not sentinel.exists() and world.calls() == []


# --- locations (RP-4; OQ-5) -----------------------------------------------------------------------


def test_a_repository_without_a_real_git_directory_stops(world) -> None:
    shutil.rmtree(world.repo / ".git")
    (world.repo / ".git").write_text("gitdir: /nonexistent\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "locations"))


def test_a_missing_home_stops(world) -> None:
    world.extra_environ["HOME"] = ""
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "locations"))


def test_the_system_file_is_the_one_git_reports(world) -> None:
    ctx = P.Context(world.repo, world.environ(), world.git_env(), world.builtin)
    assert P.check_locations(ctx).status == "PASS"
    assert ctx.system_config == world.system
    assert ctx.builtin_dir == world.builtin


def test_the_built_in_directory_comes_from_the_installed_gits_prefix(world) -> None:
    ctx = P.Context(world.repo, world.environ(), world.git_env(), None)
    assert P.check_locations(ctx).status == "PASS"
    exec_path = subprocess.run(
        [REAL_GIT, "--exec-path"], capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()
    assert ctx.builtin_dir == Path(exec_path).parent.parent / "share" / "git-core"


# --- readability (owner ruling 2; OD-A (2); RP-4; RP-6; OQ-6) -------------------------------------


@pytest.mark.parametrize("scope", ["worktree", "global", "xdg", "system", "builtin"])
def test_an_absent_optional_file_passes(world, scope) -> None:
    assert not world.scope_file(scope).exists()
    rc, out = world.run()
    assert rc == 0, out


@needs_unreadable
@pytest.mark.parametrize("scope", ["worktree", "global", "xdg", "system", "builtin"])
def test_an_existing_unreadable_file_fails(world, scope, restore_modes) -> None:
    world.set_scope(scope, "[user]\n\tname = x\n")
    restore_modes.append(unreadable(world.scope_file(scope)))
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "readability"))
    assert f"    {scope} n=1" in lines(out)


@needs_unreadable
def test_an_unreadable_local_file_fails(world, restore_modes) -> None:
    restore_modes.append(unreadable(world.local_file))
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "readability"))


def test_a_directory_in_place_of_a_configuration_file_fails(world) -> None:
    world.global_file.mkdir()
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "readability"))


@pytest.mark.parametrize(
    "text",
    [
        "[include]\n\tpath = missing.cfg\n",
        '[includeIf "gitdir:/nonexistent-elsewhere/"]\n\tpath = ~/missing.cfg\n',
        '[includeIf "onbranch:nope"]\n\tpath = /nonexistent/missing.cfg\n',
    ],
    ids=["include", "includeif-not-matching", "includeif-absolute"],
)
def test_an_unresolved_include_fails_whether_or_not_it_applies(world, text) -> None:
    world.global_file.write_text(text)
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "readability"))
    assert "included configuration file cannot be resolved" in out


def test_an_include_target_with_a_token_in_its_name_is_never_printed(world, capfd) -> None:
    tok = fake_token()
    world.global_file.write_text(f'[includeIf "gitdir:/{tok}/"]\n\tpath = ~/{tok}.cfg\n')
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "readability"))
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err + world.log.read_text()


def test_an_include_loop_stops(world) -> None:
    world.global_file.write_text("[include]\n\tpath = loop.cfg\n")
    world.write("loop.cfg", "[include]\n\tpath = loop.cfg\n", base=world.home)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "readability"))


@needs_unreadable
def test_an_unreadable_include_target_fails(world, restore_modes) -> None:
    world.set_scope("included", "[user]\n\tname = x\n")
    restore_modes.append(unreadable(world.scope_file("included")))
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "readability"))


def test_a_non_matching_includes_keys_are_still_evaluated(world) -> None:
    world.global_file.write_text('[includeIf "gitdir:/nonexistent-elsewhere/"]\n\tpath = inc.cfg\n')
    world.write("inc.cfg", "[core]\n\tfilemode = false\n", base=world.home)
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "scopes"))
    assert "    global n=1" in lines(out)


# --- the local configuration (command 1; OD-A (1); OD-A2; OQ-2) -----------------------------------


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ("[core]\n\tworktree = /elsewhere\n", "core.worktree"),
        ("[core]\n\tfsmonitor = true\n", "core.fsmonitor"),
        ("[core]\n\thooksPath = /elsewhere\n", "core.hookspath"),
        ("[core]\n\tattributesFile = /elsewhere\n", "core.attributesfile"),
        ("[include]\n\tpath = /elsewhere\n", "include.path"),
        ("[CORE]\n\tHooksPath = /elsewhere\n", "core.hookspath"),
    ],
    ids=["worktree", "fsmonitor", "hookspath", "attributesfile", "include-path", "mixed-case"],
)
def test_a_forbidden_local_key_fails_by_name(world, text, label) -> None:
    world.add_local(text)
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "local"))
    assert f"    {label} n=1" in lines(out)


@pytest.mark.parametrize(
    ("text", "label"),
    [
        ('[includeIf "gitdir:/{tok}/"]\n\tpath = /{tok}\n', "includeif"),
        ('[filter "{tok}"]\n\tclean = {tok}\n', "filter"),
        ("[include]\n\tother = {tok}\n", "include"),
    ],
    ids=["includeif", "filter", "include-other"],
)
def test_a_forbidden_local_key_with_a_subsection_fails_as_a_count(world, text, label) -> None:
    tok = fake_token()
    world.add_local(text.format(tok=tok))
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "local"))
    assert f"    {label} n=1" in lines(out)
    assert tok not in out


def test_local_ignorecase_and_precomposeunicode_pass(world) -> None:
    """OQ-2's explicit local exception, as macOS `git init` sets them."""
    world.add_local("[core]\n\tignorecase = true\n\tprecomposeunicode = true\n")
    rc, out = world.run()
    assert rc == 0, out


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[core]\n\tfilemode = true\n",
        "[core]\n\tfilemode\n",
        "[core]\n\tfilemode = yes\n\tfilemode = 1\n",
    ],
    ids=["absent", "true", "valueless", "several-true"],
)
def test_a_true_or_absent_local_filemode_passes(world, text) -> None:
    world.g("config", "--local", "--unset-all", "core.filemode", check=False)
    world.add_local(text)
    rc, out = world.run()
    assert rc == 0, out


@pytest.mark.parametrize(
    "text",
    [
        "[core]\n\tfilemode = false\n",
        "[core]\n\tfilemode = true\n\tfilemode = off\n",
        "[core]\n\tfilemode =\n",
    ],
    ids=["false", "a-later-false", "empty"],
)
def test_a_false_local_filemode_fails(world, text) -> None:
    world.g("config", "--local", "--unset-all", "core.filemode", check=False)
    world.add_local(text)
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "local"))
    assert "core.filemode is false or invalid" in out


def test_an_invalid_local_filemode_fails_without_printing_it(world, capfd) -> None:
    tok = fake_token()
    world.g("config", "--local", "--unset-all", "core.filemode", check=False)
    world.add_local(f"[core]\n\tfilemode = {tok}\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "local"))
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err + world.log.read_text()


# --- every other scope (command 7; OD-A (2); OD-A2; OQ-2; RP-6) -----------------------------------

SCOPES = ["worktree", "global", "xdg", "system", "builtin", "included"]
LABEL = {"included": "global"}  # an included file's keys count in the including scope


@pytest.mark.parametrize("scope", SCOPES)
def test_a_false_filemode_in_any_scope_fails(world, scope) -> None:
    world.set_scope(scope, "[core]\n\tfilemode = true\n\tfilemode = false\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "scopes"))
    assert f"    {LABEL.get(scope, scope)} n=1" in lines(out)


@pytest.mark.parametrize("scope", SCOPES)
def test_an_invalid_filemode_in_any_scope_fails_without_printing_it(world, scope, capfd) -> None:
    tok = fake_token()
    world.set_scope(scope, f"[core]\n\tfilemode = {tok}\n\tfilemode = true\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "scopes"))
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err


@pytest.mark.parametrize("scope", SCOPES)
def test_a_true_filemode_in_any_scope_passes(world, scope) -> None:
    world.set_scope(scope, "[core]\n\tfilemode = true\n")
    rc, out = world.run()
    assert rc == 0, out


NEUTRAL_OR_NO_EFFECT = [
    ("excludesFile", "/nonexistent-excludes"),
    ("untrackedCache", "true"),
    ("fsmonitor", "true"),
    ("editor", "x"),
    ("pager", "x"),
    ("askPass", "x"),
    ("sshCommand", "x"),
    ("commentChar", "%"),
    ("abbrev", "12"),
    ("quotePath", "false"),
    ("logAllRefUpdates", "true"),
]


@pytest.mark.parametrize(
    ("key", "value"), NEUTRAL_OR_NO_EFFECT, ids=[k for k, _ in NEUTRAL_OR_NO_EFFECT]
)
def test_a_neutralized_or_no_effect_core_key_passes_outside_local(world, key, value) -> None:
    world.set_scope("global", f"[core]\n\t{key} = {value}\n")
    rc, out = world.run()
    assert rc == 0, out


@pytest.mark.parametrize("scope", SCOPES)
@pytest.mark.parametrize(
    ("key", "label"),
    [("worktree", "core.worktree"), ("hooksPath", "core.hookspath")],
    ids=["worktree", "hookspath"],
)
def test_core_worktree_and_hookspath_stop_by_name_outside_local(world, scope, key, label) -> None:
    world.set_scope(scope, f"[core]\n\t{key} = /elsewhere\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "scopes"))
    assert f"    {LABEL.get(scope, scope)} {label} n=1" in lines(out)


@pytest.mark.parametrize(
    "key",
    ["autocrlf", "safecrlf", "eol", "ignorecase", "precomposeunicode", "trustctime", "symlinks"],
)
def test_any_other_core_key_stops_as_a_count_outside_local(world, key) -> None:
    world.set_scope("global", f"[core]\n\t{key} = true\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "scopes"))
    assert "    global core n=1" in lines(out)


def test_ignorecase_in_the_worktree_file_stops(world) -> None:
    """OQ-2's exception is local only."""
    world.set_scope("worktree", "[core]\n\tignorecase = true\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "scopes"))
    assert "    worktree core n=1" in lines(out)


@pytest.mark.parametrize("scope", SCOPES)
def test_a_diff_key_stops_as_a_count(world, scope) -> None:
    tok = fake_token()
    world.set_scope(scope, f'[diff "{tok}"]\n\ttextconv = {tok}\n')
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "scopes"))
    assert f"    {LABEL.get(scope, scope)} diff n=1" in lines(out)
    assert tok not in out


@pytest.mark.parametrize(
    "text",
    ["[include]\n\tother = x\n", '[includeIf "gitdir:/x/"]\n\tother = x\n'],
    ids=["include-other", "includeif-other"],
)
def test_an_include_key_other_than_path_stops(world, text) -> None:
    world.set_scope("global", text)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "scopes"))


def test_a_filter_definition_passes_when_no_tracked_path_carries_the_attribute(world) -> None:
    tok = fake_token()
    world.set_scope("global", f'[filter "{tok}"]\n\tclean = {tok}\n\tsmudge = {tok}\n')
    rc, out = world.run()
    assert rc == 0, out
    assert tok not in out
    assert "    global filter n=2" in lines(out)


def test_tokens_in_credential_bearing_keys_never_reach_the_output(world, capfd) -> None:
    tok = fake_token()
    world.set_scope(
        "global",
        f'[url "https://{tok}@example.invalid/"]\n\tinsteadOf = {tok}\n'
        f'[credential "https://{tok}.example.invalid"]\n\thelper = {tok}\n'
        f'[http "https://{tok}.example.invalid"]\n\textraHeader = Authorization: {tok}\n'
        f'[filter "{tok}"]\n\tclean = {tok}\n'
        f'[includeIf "gitdir:/{tok}/"]\n\tpath = included.cfg\n',
    )
    world.write("included.cfg", f"[user]\n\tname = {tok}\n", base=world.home)
    rc, out = world.run()
    assert rc == 0, out
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err + world.log.read_text()
    for label in ("url", "credential", "http", "filter", "includeif", "user"):
        assert f"    global {label} n=1" in lines(out)


def test_a_namespace_not_on_the_list_prints_as_other(world) -> None:
    tok = fake_token()
    world.set_scope("global", f"[x{tok}]\n\tkey = 1\n[lfs]\n\tconcurrenttransfers = 1\n")
    rc, out = world.run()
    assert rc == 0, out
    assert tok not in out and "lfs" not in out
    assert "    global (other) n=2" in lines(out)


def test_core_attributesfile_outside_local_passes_when_its_target_assigns_no_filter(world) -> None:
    target = world.write("attrs", "*.txt text\n", base=world.home)
    world.set_scope("global", f"[core]\n\tattributesFile = {target}\n")
    rc, out = world.run()
    assert rc == 0, out


BOOLEANS = [
    "true", "Yes", "ON", "false", "no", "OFF", "", "1", "0", "-1", "+1", "007", "08", "0x10",
    "0X1a", "0x", "0xg", "1k", "2M", "3g", "1x", " 1", "1 ", "2147483647", "2147483648",
    "-2147483647", "-2147483648", "2097151k", "2097152k", "1g", "2g", "maybe", "tru e",
    "yes", "on", "off",  # owner ruling CI-FIX-1: every documented form also in its own spelling
]  # fmt: skip

# Git's documented boolean forms (git-config(1), "boolean"; the words are case-insensitive), as
# owner ruling CI-FIX-1 lists them. Test data, written out here, never taken from the tool.
DOCUMENTED_BOOLEANS = ("true", "yes", "on", "1", "false", "no", "off", "0", "")


def boolean_reading_problem(value: str, tool: bool | None, git: bool | None) -> str | None:
    """RP-6 under owner ruling CI-FIX-1. `tool` is parse_bool's reading of `value` and `git` the
    installed Git's (None: invalid / rejected). The tool may be stricter than the installed Git,
    never less cautious: its reading equals Git's or is invalid, so it never accepts a value Git
    rejects and never reads a different boolean. A documented form must read exactly as Git reads
    it, never invalid. Returns None when the readings agree under this rule."""
    if value.lower() in DOCUMENTED_BOOLEANS:
        if tool is None or tool is not git:
            return f"documented form {value!r}: the tool reads {tool!r}, Git reads {git!r}"
        return None
    if tool is not None and tool is not git:
        return f"{value!r}: the tool reads {tool!r}, Git reads {git!r}"
    return None


@pytest.mark.parametrize("value", BOOLEANS, ids=[f"v{i}" for i in range(len(BOOLEANS))])
def test_the_boolean_grammar_matches_real_git(world, value) -> None:
    """RP-6: parse_bool against real git, synthetic values only. Owner ruling CI-FIX-1: Git
    versions differ at the edge of the integer grammar (`-2147483648`: Apple Git 2.39.5 rejects it,
    CI's Git 2.56.1 reads true), so the tool's reading must equal the installed Git's or be invalid,
    and a documented form must equal Git's exactly (boolean_reading_problem)."""
    cfg = world.write("bool.cfg", f'[core]\n\tfilemode = "{value}"\n', base=world.tmp)
    proc = subprocess.run(
        [REAL_GIT, "config", "--file", str(cfg), "--type=bool", "--get", "core.filemode"],
        capture_output=True,
        text=True,
        env=world.fixture_env(),
        timeout=60,
        check=False,
    )
    git = {"true": True, "false": False}.get(proc.stdout.strip()) if proc.returncode == 0 else None
    ctx = P.Context(world.repo, world.environ(), world.git_env(), world.builtin)
    (raw,) = P.config_values(ctx, cfg, r"^core\.filemode$")
    assert raw == value.encode()
    assert boolean_reading_problem(value, P.parse_bool(raw), git) is None


def test_every_documented_boolean_form_is_a_case() -> None:
    """Each form owner ruling CI-FIX-1 lists is checked against real Git in its own spelling."""
    forms = ("true", "yes", "on", "1", "false", "no", "off", "0", "")
    assert set(forms) <= set(BOOLEANS)
    assert len(BOOLEANS) == len(set(BOOLEANS)) == 36


# (value, the tool's reading, Git's reading) -> whether the CI-FIX-1 rule accepts it. Written out
# by hand: each case is the rule applied to one pair of readings, independent of any Git version.
BOOLEAN_RULE_CASES = {
    "stricter-than-git-on-int-min": ("-2147483648", None, True, True),
    "agrees-with-git-on-int-min": ("-2147483648", True, True, True),
    "agrees-invalid": ("maybe", None, None, True),
    "agrees-true": ("-1", True, True, True),
    "agrees-false": ("0x0", False, False, True),
    "stricter-than-git-on-a-false-number": ("08", None, False, True),
    "accepts-a-rejected-value-as-true": ("maybe", True, None, False),
    "accepts-a-rejected-value-as-false": ("2147483648", False, None, False),
    "reads-false-where-git-reads-true": ("-1", False, True, False),
    "reads-true-where-git-reads-false": ("0x0", True, False, False),
    "documented-true-agrees": ("true", True, True, True),
    "documented-yes-agrees": ("yes", True, True, True),
    "documented-on-agrees": ("on", True, True, True),
    "documented-1-agrees": ("1", True, True, True),
    "documented-false-agrees": ("false", False, False, True),
    "documented-no-agrees": ("no", False, False, True),
    "documented-off-agrees": ("off", False, False, True),
    "documented-0-agrees": ("0", False, False, True),
    "documented-empty-agrees": ("", False, False, True),
    "documented-Yes-agrees": ("Yes", True, True, True),
    "documented-true-invalid": ("true", None, True, False),
    "documented-yes-invalid": ("yes", None, True, False),
    "documented-on-invalid": ("on", None, True, False),
    "documented-1-invalid": ("1", None, True, False),
    "documented-false-invalid": ("false", None, False, False),
    "documented-no-invalid": ("no", None, False, False),
    "documented-off-invalid": ("off", None, False, False),
    "documented-0-invalid": ("0", None, False, False),
    "documented-empty-invalid": ("", None, False, False),
    "documented-Yes-invalid": ("Yes", None, True, False),
    "documented-ON-invalid": ("ON", None, True, False),
    "documented-OFF-invalid": ("OFF", None, False, False),
    "documented-both-invalid": ("true", None, None, False),
    "documented-true-read-false": ("true", False, True, False),
    "documented-0-read-true": ("0", True, False, False),
    "documented-accepted-where-git-rejects": ("on", True, None, False),
}


@pytest.mark.parametrize("name", sorted(BOOLEAN_RULE_CASES))
def test_the_boolean_rule_refuses_a_tool_less_cautious_than_git(name) -> None:
    """The comparison still fails when the tool accepts a value Git rejects, reads a different
    boolean than Git, or reads a documented form as invalid (an always-invalid parser fails)."""
    value, tool, git, accepted = BOOLEAN_RULE_CASES[name]
    assert (boolean_reading_problem(value, tool, git) is None) is accepted, name


def test_an_always_invalid_parser_fails_the_real_git_comparison() -> None:
    """The documented forms with Git's readings written out: an always-invalid parse fails each."""
    readings = {
        "true": True, "Yes": True, "ON": True, "1": True, "yes": True, "on": True,
        "false": False, "no": False, "OFF": False, "0": False, "": False, "off": False,
    }  # fmt: skip
    for value, git in readings.items():
        assert boolean_reading_problem(value, None, git) is not None, value
        assert boolean_reading_problem(value, git, git) is None, value


def test_a_valueless_boolean_is_true_like_git(world) -> None:
    cfg = world.write("bool.cfg", "[core]\n\tfilemode\n", base=world.tmp)
    ctx = P.Context(world.repo, world.environ(), world.git_env(), world.builtin)
    assert P.config_values(ctx, cfg, r"^core\.filemode$") == [None]
    assert P.parse_bool(None) is True


# --- hooks (command 2; OQ-8; RP-8) ----------------------------------------------------------------


def test_an_absent_hooks_directory_passes(world) -> None:
    shutil.rmtree(world.repo / ".git" / "hooks")
    rc, out = world.run()
    assert rc == 0, out


def test_a_non_sample_hook_stops_and_never_runs(world) -> None:
    sentinel = world.tmp / "hook-ran"
    hook = world.repo / ".git" / "hooks" / "post-index-change"
    hook.write_text(f"#!/bin/sh\ntouch '{sentinel}'\n")
    hook.chmod(0o755)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "hooks"))
    assert "    hooks n=1" in lines(out)
    assert not sentinel.exists()
    assert not any("ls-files" in c for c in world.calls())
    # the control: the hook is live once Git writes the index
    world.g("-c", "core.hooksPath=.git/hooks", "update-index", "--force-write-index")
    assert sentinel.exists()


def test_a_symlinked_sample_hook_stops(world) -> None:
    target = world.write("real-hook", "#!/bin/sh\n", base=world.tmp)
    (world.repo / ".git" / "hooks" / "post-checkout.sample").symlink_to(target)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "hooks"))


@pytest.mark.parametrize("kind", ["directory", "fifo"])
def test_a_non_regular_hooks_entry_stops(world, kind) -> None:
    entry = world.repo / ".git" / "hooks" / "x.sample"
    if kind == "directory":
        entry.mkdir()
    else:
        os.mkfifo(entry)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "hooks"))


def test_a_symlinked_hooks_directory_stops(world) -> None:
    hooks = world.repo / ".git" / "hooks"
    shutil.move(hooks, world.tmp / "hooks-elsewhere")
    hooks.symlink_to(world.tmp / "hooks-elsewhere")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "hooks"))


@needs_unreadable
def test_an_unreadable_hooks_directory_stops(world, restore_modes) -> None:
    restore_modes.append(unreadable(world.repo / ".git" / "hooks"))
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "hooks"))


# --- .git/info (command 3; OQ-8; RP-8; owner approval note 3) -------------------------------------


@pytest.mark.parametrize("name", ["attributes", "sparse-checkout", "grafts"])
def test_a_named_info_entry_stops_by_name(world, name) -> None:
    (world.repo / ".git" / "info" / name).write_text("* filter=x\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "info"))
    assert f"    {name} n=1" in lines(out)


def test_an_unnamed_info_entry_is_counted_not_named(world) -> None:
    tok = fake_token()
    (world.repo / ".git" / "info" / tok).write_text("x\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "info"))
    assert tok not in out and "    (other) n=1" in lines(out)


@pytest.mark.parametrize(
    "text",
    ["*.tmp\n", "# a comment\n*.tmp\n", " \n"],
    ids=["pattern", "pattern-after-comment", "blank"],
)
def test_a_non_default_exclude_stops(world, text) -> None:
    (world.repo / ".git" / "info" / "exclude").write_text(text)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "info"))
    assert "exclude holds more than comments" in out


@pytest.mark.parametrize("case", ["missing", "symlink", "no-info"])
def test_a_missing_or_irregular_exclude_stops(world, case) -> None:
    info = world.repo / ".git" / "info"
    if case == "missing":
        (info / "exclude").unlink()
    elif case == "symlink":
        target = world.write("exclude-elsewhere", "# x\n", base=world.tmp)
        (info / "exclude").unlink()
        (info / "exclude").symlink_to(target)
    else:
        shutil.rmtree(info)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "info"))


@needs_unreadable
def test_an_unreadable_exclude_stops(world, restore_modes) -> None:
    restore_modes.append(unreadable(world.repo / ".git" / "info" / "exclude"))
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "info"))


# --- filter attributes (RP-5; 0050 §8 filter rule; RP-4) ------------------------------------------


def _stops_on_filter(world) -> str:
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "attributes")), out
    return out


def test_a_tracked_gitattributes_filter_stops(world) -> None:
    world.write(".gitattributes", "*.txt filter=x\n")
    world.commit(".gitattributes")
    assert "    tracked n=2" in lines(_stops_on_filter(world))


def test_an_untracked_gitattributes_filter_stops(world) -> None:
    world.write("src/.gitattributes", "*.py filter=x\n")
    _stops_on_filter(world)


def test_an_ignored_gitattributes_filter_in_a_tracked_directory_stops(world) -> None:
    world.write(".gitignore", "*.log\nbuild/\nsrc/.gitattributes\n")
    world.commit(".gitignore")
    world.write("src/.gitattributes", "*.py filter=x\n")
    assert "src/.gitattributes" in world.g("status", "--porcelain", "--ignored")
    _stops_on_filter(world)


def test_a_set_filter_without_a_value_stops(world) -> None:
    world.write(".gitattributes", "tracked.txt filter\n")
    _stops_on_filter(world)


def test_an_unset_filter_passes(world) -> None:
    world.write(".gitattributes", "*.txt -filter\n")
    world.commit(".gitattributes")
    rc, out = world.run()
    assert rc == 0, out


def test_a_filter_on_an_untracked_path_only_passes(world) -> None:
    world.write(".gitattributes", "*.log filter=x\n")
    world.commit(".gitattributes")
    rc, out = world.run()
    assert rc == 0, out


def test_a_global_attributesfile_filter_stops(world) -> None:
    target = world.write("attrs", "*.py filter=x\n", base=world.home)
    world.set_scope("global", f"[core]\n\tattributesFile = {target}\n")
    _stops_on_filter(world)


def test_the_xdg_default_attributes_filter_stops(world) -> None:
    world.write("git/attributes", "*.py filter=x\n", base=world.xdg)
    _stops_on_filter(world)


def test_the_home_default_attributes_when_xdg_is_unset(world) -> None:
    world.use_xdg = False
    world.write(".config/git/attributes", "*.py filter=x\n", base=world.home)
    _stops_on_filter(world)


@pytest.mark.parametrize("where", ["system", "builtin"])
@pytest.mark.parametrize(
    "text",
    ["nothing-matches-here filter=x\n", "[attr]mine filter=x\n"],
    ids=["line", "macro"],
)
def test_a_system_or_built_in_attribute_file_naming_filter_stops(world, where, text) -> None:
    base = world.system_dir if where == "system" else world.builtin
    (base / "gitattributes").write_text("# a comment\n*.bin -diff\n" + text)
    out = _stops_on_filter(world)
    assert "a system attribute file assigns filter" in out


@pytest.mark.parametrize("where", ["system", "builtin"])
def test_a_harmless_system_or_built_in_attribute_file_passes(world, where) -> None:
    base = world.system_dir if where == "system" else world.builtin
    (base / "gitattributes").write_text("# filter=x in a comment\n*.bin -diff -filter\n")
    rc, out = world.run()
    assert rc == 0, out


@needs_unreadable
@pytest.mark.parametrize("which", ["xdg", "attributesfile", "system", "builtin", "worktree"])
def test_an_unreadable_attribute_source_stops(world, which, restore_modes) -> None:
    if which == "xdg":
        path = world.write("git/attributes", "*.py text\n", base=world.xdg)
    elif which == "attributesfile":
        path = world.write("attrs", "*.py text\n", base=world.home)
        world.set_scope("global", f"[core]\n\tattributesFile = {path}\n")
    elif which == "system":
        path = world.system_dir / "gitattributes"
        path.write_text("*.py text\n")
    elif which == "builtin":
        path = world.builtin / "gitattributes"
        path.write_text("*.py text\n")
    else:
        path = world.write("src/.gitattributes", "*.py text\n")
    restore_modes.append(unreadable(path))
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "attributes"))
    assert "an attribute source cannot be read" in out


def test_an_attribute_source_that_is_a_directory_stops(world) -> None:
    """Portable (no permission bits): Git warns about such a source and ignores it."""
    (world.xdg / "git" / "attributes").mkdir(parents=True)
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "attributes"))
    assert "an attribute source cannot be read" in out


def test_a_tracked_path_with_spaces_passes_and_one_with_a_line_break_stops(world) -> None:
    world.write("more spaces/a b.txt", "x\n")
    world.commit("more spaces/a b.txt")
    rc, out = world.run()
    assert rc == 0, out
    world.write("new\nline.txt", "x\n")
    world.commit("new\nline.txt")
    out = _stops_on_filter(world)
    assert "a tracked path contains a line break" in out


# --- sentinels: nothing configured runs (0050 §8 order; RP-5) -------------------------------------


def _sentinel_script(world, name: str, body: str) -> tuple[Path, Path]:
    sentinel = world.tmp / f"{name}-ran"
    script = world.write(f"{name}.sh", f"#!/bin/sh\ntouch '{sentinel}'\n{body}", base=world.tmp)
    script.chmod(0o755)
    return script, sentinel


def test_a_global_fsmonitor_hook_never_runs(world) -> None:
    script, sentinel = _sentinel_script(world, "fsmonitor", "exit 1\n")
    world.set_scope("global", f"[core]\n\tfsmonitor = {script}\n")
    rc, out = world.run()
    assert rc == 0, out
    assert not sentinel.exists()
    # the control: an unisolated index read runs it
    env = {**world.fixture_env(), "GIT_CONFIG_GLOBAL": str(world.global_file)}
    subprocess.run([REAL_GIT, "ls-files"], cwd=world.repo, env=env, capture_output=True, timeout=60)
    assert sentinel.exists()


def test_a_local_fsmonitor_fails_before_any_index_read(world) -> None:
    script, sentinel = _sentinel_script(world, "fsmonitor", "exit 1\n")
    world.add_local(f"[core]\n\tfsmonitor = {script}\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "local"))
    assert not sentinel.exists()
    assert not any("ls-files" in c for c in world.calls())


def test_no_fsmonitor_daemon_starts(world) -> None:
    world.set_scope("global", "[core]\n\tfsmonitor = true\n")
    rc, out = world.run()
    assert rc == 0, out
    assert not (world.repo / ".git" / "fsmonitor--daemon.ipc").exists()
    assert not any("fsmonitor--daemon" in c for c in world.calls())


def test_clean_and_smudge_filters_never_run(world) -> None:
    script, sentinel = _sentinel_script(world, "filter", "cat\n")
    world.set_scope("global", f'[filter "s"]\n\tclean = {script}\n\tsmudge = {script}\n')
    world.write(".gitattributes", "*.txt filter=s\n")
    _stops_on_filter(world)
    assert not sentinel.exists()
    env = {**world.fixture_env(), "GIT_CONFIG_GLOBAL": str(world.global_file)}
    subprocess.run(
        [REAL_GIT, "hash-object", "--path=tracked.txt", "tracked.txt"],
        cwd=world.repo,
        env=env,
        capture_output=True,
        timeout=60,
    )
    assert sentinel.exists()


def test_a_global_hookspath_stops_before_any_index_read(world) -> None:
    hooks = world.tmp / "global-hooks"
    hooks.mkdir()
    world.set_scope("global", f"[core]\n\thooksPath = {hooks}\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "scopes"))
    assert not any("ls-files" in c for c in world.calls())


def test_stop_at_the_first_failure(world, monkeypatch) -> None:
    ran: list[str] = []

    def recording(check):
        def wrapper(ctx):
            ran.append(check.__name__)
            return check(ctx)

        return wrapper

    monkeypatch.setattr(P, "STEP_1", tuple(recording(c) for c in P.STEP_1))
    monkeypatch.setattr(P, "STEP_2", tuple(recording(c) for c in P.STEP_2))
    (world.repo / ".git" / "hooks" / "pre-push").write_text("#!/bin/sh\n")
    rc, out = world.run()
    assert rc == 3
    assert ran[-1] == "check_hooks"
    assert "check_info" not in ran and "check_index_flags" not in ran
    assert lines(out)[-2:] == [lines(out)[-2], "OVERALL STOP"]
    assert not any(
        line.startswith(("PASS info", "PASS index", "PASS ignored")) for line in lines(out)
    )


# --- step 2: index flags and the ignored set ------------------------------------------------------


@pytest.mark.parametrize(
    ("flag", "label"),
    [("--assume-unchanged", "assume-unchanged"), ("--skip-worktree", "skip-worktree")],
    ids=["assume-unchanged", "skip-worktree"],
)
def test_a_flagged_index_entry_fails(world, flag, label) -> None:
    world.g("update-index", flag, "tracked.txt")
    rc, out = world.run()
    assert (rc, verdict(out)) == (1, ("FAIL", "index"))
    assert f"    {label} n=1" in lines(out)


def test_a_self_ignoring_untracked_directory_stops(world) -> None:
    world.write("u/.gitignore", "*\n")
    world.write("u/inside.txt", "x\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "ignored"))
    # Git 2.39 lists u/ and its contents, all decided by u/.gitignore, never the root file
    (count,) = [line for line in lines(out) if line.startswith("    unattributed n=")]
    assert int(count.rsplit("=", 1)[1]) >= 1


def test_an_entry_decided_by_a_nested_gitignore_stops(world) -> None:
    world.write("src/.gitignore", "*.tmp\n")
    world.commit("src/.gitignore")
    world.write("src/x.tmp", "x\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (3, ("STOP", "ignored"))


def test_a_global_excludes_file_is_neutralized_in_the_ignored_set(world) -> None:
    excludes = world.write("excludes", "notes.txt\n", base=world.home)
    world.set_scope("global", f"[core]\n\texcludesFile = {excludes}\n")
    world.write("notes.txt", "x\n")
    rc, out = world.run()
    assert rc == 0, out


def test_ignored_path_names_are_never_printed(world) -> None:
    tok = fake_token()
    world.write(f"{tok}.log", "x\n")
    rc, out = world.run()
    assert rc == 0, out
    assert tok not in out
    assert "    .gitignore:1 *.log n=2" in lines(out)


def test_an_unprintable_root_gitignore_pattern_is_never_printed(world) -> None:
    """A root .gitignore rule is printed only as printable ASCII (OQ-3). A rule holding a control
    character (ESC) or non-ASCII text is shown as "(unprintable pattern)", never raw and never as
    replacement characters. Git matches bytes, so each rule's bracket class also admits one plain
    letter, and the rule decides an ordinary file name; the counts prove both rules were reached."""
    tok = fake_token()
    esc_rule = b"[a\x1b]" + tok.encode() + b".dat"
    non_ascii_rule = b"[b\xc3\xa9]" + tok.encode() + b".dat"  # UTF-8 "e acute" in the class
    rules = b"*.log\nbuild/\n" + esc_rule + b"\n" + non_ascii_rule + b"\n"
    (world.repo / ".gitignore").write_bytes(rules)
    world.commit(".gitignore")
    world.write(f"a{tok}.dat", "x\n")
    world.write(f"b{tok}.dat", "x\n")
    rc, out = world.run()
    assert (rc, verdict(out)) == (0, ("PASS", "ignored")), out
    assert "    .gitignore:3 (unprintable pattern) n=1" in lines(out)
    assert "    .gitignore:4 (unprintable pattern) n=1" in lines(out)
    assert tok not in out
    assert "\x1b" not in out
    assert "\ufffd" not in out
    assert "\u00e9" not in out


def test_an_empty_ignored_set_passes(world) -> None:
    (world.repo / "x.log").unlink()
    shutil.rmtree(world.repo / "build")
    rc, out = world.run()
    assert rc == 0, out
    assert "PASS ignored: the ignored set is empty" in out


# --- output safety (OD-A, OD-A2; owner ruling 2) --------------------------------------------------


def test_gits_standard_error_is_never_shown(world, capfd) -> None:
    """A Git error can quote a value (an invalid core.fileMode): the shim writes a token to standard
    error on every call, and it must never reach the tool's output or its process streams."""
    tok = fake_token()
    world.extra_environ["M14R_SHIM_STDERR"] = tok
    rc, out = world.run()
    assert rc == 0, out
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err


def test_a_failing_git_command_is_decided_by_its_exit_status(world) -> None:
    world.add_local("[core\n")  # unparseable: every git command in the repository fails
    rc, out = world.run()
    assert rc in (1, 3)
    assert lines(out)[-1] in ("OVERALL FAIL", "OVERALL STOP")


def test_an_unexpected_error_is_never_printed(world, monkeypatch, capfd) -> None:
    tok = fake_token()

    def boom(ctx):
        raise ValueError(f"value {tok}")

    monkeypatch.setattr(P, "STEP_2", (boom,))
    rc, out = world.run()
    assert rc == 3
    assert lines(out)[-2:] == ["STOP internal: an unexpected error", "OVERALL STOP"]
    captured = capfd.readouterr()
    assert tok not in out + captured.out + captured.err


# --- the command line -----------------------------------------------------------------------------


def _cli(world, *args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(TOOL), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def test_the_command_line_stops_on_a_git_variable_before_any_git_command(world) -> None:
    env = {"PATH": str(world.bin), "HOME": str(world.home), "GIT_ASKPASS": "/x"}
    world.log.write_text("")
    proc = _cli(world, "--repo", str(world.repo), env=env)
    assert proc.returncode == 3
    assert proc.stdout.splitlines()[-1] == "OVERALL STOP"
    assert "    GIT_ASKPASS n=1" in proc.stdout.splitlines()
    assert world.calls() == []


def test_the_command_line_usage_errors_exit_2_without_echoing_arguments(world) -> None:
    tok = fake_token()
    env = {"PATH": str(world.bin), "HOME": str(world.home)}
    for args in ([], ["--repo"], ["--repo", str(world.repo), f"--{tok}"]):
        proc = _cli(world, *args, env=env)
        assert proc.returncode == 2
        assert tok not in proc.stdout + proc.stderr
    assert world.calls() == []


def test_the_command_line_help(world) -> None:
    proc = _cli(world, "--help", env={"PATH": str(world.bin), "HOME": str(world.home)})
    assert proc.returncode == 0 and "--repo" in proc.stdout
