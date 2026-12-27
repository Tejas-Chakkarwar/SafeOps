#!/usr/bin/env python3
"""The freeze-time Git preflight (Decision 0050 §8; owner ruling 2; OD-3, OD-4, OD-A, OD-A2; the
owner's answers OQ-1 to OQ-8 in Decision 0051 §1; RP-1 to RP-8). Repository-development tooling,
standard library only. It imports nothing from `safeops`, and nothing in `safeops` imports it.

    python3 -I scripts/freeze_git_preflight.py --repo <repository root>

Run it in the shell that then runs `final_freeze freeze`, and again in the shell that then runs
`safeops campaign qualify`, with no environment change in between (0050 §8 "When it runs"). It is
read-only: it changes no repository, index, configuration or credential, and writes no file.

Exit status: 0 PASS, 1 FAIL, 3 STOP, 2 usage. Every check passes, fails or stops, and the tool stops
at the first check that does not pass: no later check or Git command runs. Overall PASS is printed
only when every check ran and passed. There is no override, acknowledgement, skip or resume option
(OQ-1): a FAIL or STOP is released only by removing its cause and rerunning the whole tool.

The order (0050 §8 "Order"; owner ruling 2):
- Step 1, inspection only. Each check uses file reads and Git commands that cannot run a configured
  hook, filter or fsmonitor: the environment, the configuration file locations, the readability of
  every configuration file and include target, the local configuration, every other configuration
  scope, `.git/hooks`, `.git/info`, and the filter attribute from every attribute source.
- Step 2, only after every step-1 check passed: the index flags, then the ignored set.

Every Git command carries `--no-optional-locks -c core.fsmonitor=false -c core.hooksPath=<devnull>`
(GIT_OPTIONS). Git's standard error is never captured or shown, and a failed Git command is decided
by its exit status alone.

Output (OD-A, OD-A2; owner ruling 2): only the fixed check names and messages, the six allowlisted
two-part key names, Git's documented top-level namespaces (any other namespace prints as
`(other)`), the Git-documented environment names of OQ-7 (any other as `(other GIT_ variable)`),
the fixed `.git/info` entry names, counts, and the tracked root `.gitignore`'s line numbers and
patterns (OQ-3). Never a configuration value, a raw listing, a key with a subsection, a path, an
ignored path name or Git's error output. That output is the operator record."""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

PASS, FAIL, STOP = "PASS", "FAIL", "STOP"
EXIT = {PASS: 0, FAIL: 1, STOP: 3}
EXIT_USAGE = 2
GIT_TIMEOUT_S = 300
MAX_INCLUDE_DEPTH = 10  # Git's own limit

# Every Git command the tool runs carries these (RP-5; 0050 §8 step 1).
GIT_OPTIONS: tuple[str, ...] = (
    "--no-optional-locks",
    "-c",
    "core.fsmonitor=false",
    "-c",
    f"core.hooksPath={os.devnull}",
)
# Reads of one named file (`git config --file`) and the location probe: no global or system file.
NEUTRAL_ENV: dict[str, str] = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
# The ignored-set listing adds the clean-tree read's neutralizing options (OQ-3; RP-2).
IGNORED_SET_OPTIONS: tuple[str, ...] = (
    "-c",
    "core.untrackedCache=false",
    "-c",
    f"core.excludesFile={os.devnull}",
    "-c",
    f"core.attributesFile={os.devnull}",
)

# OD-A2: the only key names that may ever be printed (lower case; compared case-insensitively).
ALLOWED_KEYS: tuple[str, ...] = (
    "core.worktree",
    "core.fsmonitor",
    "core.hookspath",
    "core.attributesfile",
    "core.filemode",
    "include.path",
)

# OQ-4 (RP-3): Git's documented top-level configuration sections. Any other prints as (other).
NAMESPACES: tuple[str, ...] = tuple(
    """add advice alias am apply author blame branch browser bundle checkout clean clone color
    column commit commitgraph committer completion core credential diff difftool extensions
    fastimport feature fetch filter format fsck fsmonitor gc gitcvs gitweb gpg grep gui
    guitool help http i18n imap include includeif index init instaweb interactive log lsrefs
    mailinfo mailmap maintenance man merge mergetool notes pack pager pretty protocol pull
    push rebase receive remote remotes repack rerere revert safe sendemail sendpack sequence
    showbranch sparse splitindex ssh stash status submodule tag tar trace2 transfer
    uploadarchive uploadpack url user versionsort web worktree""".split()
)
OTHER_NAMESPACE = "(other)"

# OQ-7 (RP-7): the Git-documented environment names that may be printed. Any other GIT_ name is
# counted as (other GIT_ variable). Values are never printed.
GIT_ENV_NAMES: tuple[str, ...] = (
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
OTHER_GIT_VARIABLE = "(other GIT_ variable)"

# OQ-8 (RP-8): `.git/info` entry names that may be printed; `exclude` is the only permitted one.
INFO_NAMES: tuple[str, ...] = ("exclude", "attributes", "sparse-checkout", "grafts")
INFO_PERMITTED = "exclude"

# 0050 §8 command 1: forbidden in the local configuration.
LOCAL_FORBIDDEN_KEYS: tuple[str, ...] = (
    "core.worktree",
    "core.fsmonitor",
    "core.hookspath",
    "core.attributesfile",
)
LOCAL_FORBIDDEN_SECTIONS: tuple[str, ...] = ("include", "includeif", "filter")

# 0050 §8 command 7: the relevant namespaces outside the local scope.
RELEVANT_SECTIONS: tuple[str, ...] = ("core", "filter", "diff", "include", "includeif")

# OQ-2: the owner-approved non-local core.* table (core.filemode is evaluated by rule, RP-6).
CORE_BY_ATTRIBUTE_CHECK: tuple[str, ...] = ("core.attributesfile",)
CORE_NEUTRALIZED: tuple[str, ...] = ("core.excludesfile", "core.untrackedcache", "core.fsmonitor")
CORE_NO_EFFECT: tuple[str, ...] = (
    "core.editor",
    "core.pager",
    "core.askpass",
    "core.sshcommand",
    "core.commentchar",
    "core.abbrev",
    "core.quotepath",
    "core.logallrefupdates",
)
CORE_ALWAYS_STOP: tuple[str, ...] = ("core.worktree", "core.hookspath")

FILTER_UNASSIGNED: tuple[bytes, ...] = (b"unspecified", b"unset")
ROOT_GITIGNORE = b".gitignore"


class Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # usage errors exit 2 without echoing the arguments
        raise Usage


@dataclass(frozen=True)
class Outcome:
    """One check's result. `items` are already-safe (label, count) pairs; see the label helpers."""

    status: str
    check: str
    message: str
    items: tuple[tuple[str, int], ...] = ()


@dataclass
class Context:
    repo: Path
    environ: Mapping[str, str]
    git_env: Mapping[str, str]
    builtin_dir: Path | None
    git_dir: Path = field(init=False)
    system_config: Path | None = None
    configs: list[tuple[str, Path]] = field(default_factory=list)  # non-local, includes resolved
    attributes_files: list[Path] = field(default_factory=list)  # core.attributesFile targets
    tracked: list[bytes] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.git_dir = self.repo / ".git"


# --- safe labels (the only way anything derived from configuration reaches the output) ------------


def key_label(name: str) -> str:
    """An allowlisted two-part key prints as itself; any other key only as its namespace."""
    low = name.lower()
    if low in ALLOWED_KEYS:
        return low
    return namespace_label(low.split(".", 1)[0])


def namespace_label(section: str) -> str:
    low = section.lower()
    return low if low in NAMESPACES else OTHER_NAMESPACE


def env_label(name: str) -> str:
    return name if name in GIT_ENV_NAMES else OTHER_GIT_VARIABLE


def info_label(name: str) -> str:
    return name if name in INFO_NAMES else OTHER_NAMESPACE


def rule_label(line: bytes, pattern: bytes) -> str:
    """A root `.gitignore` rule: tracked repository text (OQ-3), printed only when plain ASCII."""
    text = pattern.decode("ascii", "replace")
    shown = text if pattern.isascii() and text.isprintable() else "(unprintable pattern)"
    return f".gitignore:{int(line)} {shown}"


def _counted(labels: list[str]) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(Counter(labels).items()))


# --- Git and file access --------------------------------------------------------------------------


def git(
    ctx: Context,
    *args: str,
    stdin: bytes | None = None,
    extra: Mapping[str, str] | None = None,
    neutral: bool = False,
) -> tuple[int, bytes]:
    """Run git with GIT_OPTIONS in the repository, or (`neutral`) in the root directory with the
    global and system files switched off (NEUTRAL_ENV), so that a file read by `--file` and the
    location probe depend on no other configuration: Git loads the global file and its includes at
    startup, and dies on an unreadable include. Standard error is discarded, never read: a Git
    error can quote a configuration value (0050 §8 "Output"). The caller decides by the exit
    status alone."""
    env = {**ctx.environ, **ctx.git_env, **(NEUTRAL_ENV if neutral else {}), **(extra or {})}
    try:
        proc = subprocess.run(
            ["git", *GIT_OPTIONS, *args],
            cwd=os.sep if neutral else ctx.repo,
            env=env,
            input=stdin if stdin is not None else b"",
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return -1, b""
    return proc.returncode, proc.stdout


def readable(path: Path) -> str:
    """'absent', 'ok', or 'unreadable' (exists but is not a readable regular file). Decided by a
    direct read, never by Git's exit status: Git silently skips an unreadable global file (RP-6)."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unreadable"
    if not stat.S_ISREG(st.st_mode):
        return "unreadable"
    try:
        with open(path, "rb") as fh:
            fh.read(1)
    except OSError:
        return "unreadable"
    return "ok"


def parse_bool(raw: bytes | None) -> bool | None:
    """Git's boolean grammar (git_parse_maybe_bool + git_parse_int); None is invalid. A key with no
    `=` (raw None) is true; an empty value is false (RP-6)."""
    if raw is None:
        return True
    if raw == b"":
        return False
    low = raw.lower()
    if low in (b"true", b"yes", b"on"):
        return True
    if low in (b"false", b"no", b"off"):
        return False
    number = parse_int(raw)
    return None if number is None else number != 0


def parse_int(raw: bytes) -> int | None:
    """git_parse_int: strtoimax(base 0) with an optional k/m/g unit, within a C int."""
    text = raw.lstrip(b" \t\n\v\f\r")
    sign = 1
    if text[:1] in (b"+", b"-"):
        sign = -1 if text[:1] == b"-" else 1
        text = text[1:]
    if text[:2].lower() == b"0x" and text[2:3] and text[2:3] in b"0123456789abcdefABCDEF":
        base, digits = 16, b"0123456789abcdefABCDEF"
        text = text[2:]
    elif text[:1] == b"0":
        base, digits = 8, b"01234567"
    else:
        base, digits = 10, b"0123456789"
    end = 0
    while end < len(text) and text[end : end + 1] in digits:
        end += 1
    if end == 0:
        return None
    value = sign * int(text[:end], base)
    factor = {b"": 1, b"k": 1024, b"m": 1024**2, b"g": 1024**3}.get(text[end:].lower())
    if factor is None:
        return None
    limit = 2**31 - 1
    if value * factor > limit or value * factor < -limit:
        return None
    return value * factor


def config_names(ctx: Context, path: Path) -> list[str] | None:
    """The key names in one file, by `git config --file` (no includes followed); None if
    unparseable."""
    rc, out = git(ctx, "config", "--file", str(path), "--list", "--name-only", "-z", neutral=True)
    if rc != 0:
        return None
    return [os.fsdecode(n) for n in out.split(b"\0") if n]


def config_values(ctx: Context, path: Path, regexp: str) -> list[bytes | None] | None:
    """The raw values of the keys matching `regexp` in one file (value-less keys as None). Read only
    to be evaluated, never printed. None: Git could not read the file."""
    rc, out = git(ctx, "config", "--file", str(path), "--get-regexp", "-z", regexp, neutral=True)
    if rc == 1:
        return []
    if rc != 0:
        return None
    values: list[bytes | None] = []
    for record in out.split(b"\0"):
        if record:
            _, sep, value = record.partition(b"\n")
            values.append(value if sep else None)
    return values


def expand_path(value: bytes | None, base: Path, home: str) -> Path | None:
    """Git's path expansion for include and attributes-file values; None when not establishable."""
    if not value:
        return None
    text = os.fsdecode(value)
    if text.startswith("%("):
        return None
    if text == "~" or text.startswith("~/"):
        return Path(home + text[1:])
    if text.startswith("~"):
        return None
    return Path(text) if os.path.isabs(text) else base / text


# --- step 1: inspection-only checks ---------------------------------------------------------------


def check_environment(ctx: Context) -> Outcome:
    """R6 (RP-7; OQ-7): no variable whose name starts GIT_. Pure Python, before any Git command."""
    names = [env_label(n) for n in ctx.environ if n.startswith("GIT_")]
    if names:
        return Outcome(STOP, "environment", "GIT_ variables are set", _counted(names))
    return Outcome(PASS, "environment", "no GIT_ variable is set")


def check_locations(ctx: Context) -> Outcome:
    """Establish every configuration file location (RP-4; OQ-5). HOME is required; an unset or empty
    XDG_CONFIG_HOME means $HOME/.config, as Git does. The system file is the one the installed Git
    reports; the built-in directory (Apple Git) is `<prefix>/share/git-core`."""
    if not (ctx.repo.is_absolute() and stat.S_ISDIR(_lmode(ctx.git_dir))):
        return Outcome(STOP, "locations", "the repository has no real .git directory")
    home = ctx.environ.get("HOME", "")
    if not os.path.isabs(home):
        return Outcome(STOP, "locations", "HOME is not an absolute path")
    rc, out = git(
        ctx,
        "config",
        "--system",
        "--edit",
        extra={"GIT_EDITOR": "printf %s"},
        neutral=True,
    )
    system = os.fsdecode(out)
    if rc != 0 or not os.path.isabs(system) or "\n" in system or "\0" in system:
        return Outcome(STOP, "locations", "the installed Git's system file cannot be established")
    ctx.system_config = Path(system)
    if ctx.builtin_dir is None:
        rc, out = git(ctx, "--exec-path", neutral=True)
        exec_path = Path(os.fsdecode(out.rstrip(b"\n")))
        if rc != 0 or not exec_path.is_absolute() or exec_path.name != "git-core":
            return Outcome(STOP, "locations", "the installed Git's prefix cannot be established")
        ctx.builtin_dir = exec_path.parent.parent / "share" / "git-core"
    return Outcome(PASS, "locations", "every configuration file location is established")


def _lmode(path: Path) -> int:
    try:
        return os.lstat(path).st_mode
    except OSError:
        return 0


def _xdg(ctx: Context, name: str) -> Path:
    base = ctx.environ.get("XDG_CONFIG_HOME") or os.path.join(ctx.environ["HOME"], ".config")
    return Path(base) / "git" / name


def base_configs(ctx: Context) -> list[tuple[str, Path]]:
    assert ctx.system_config is not None and ctx.builtin_dir is not None
    return [
        ("worktree", ctx.git_dir / "config.worktree"),
        ("global", Path(ctx.environ["HOME"]) / ".gitconfig"),
        ("xdg", _xdg(ctx, "config")),
        ("system", ctx.system_config),
        ("builtin", ctx.builtin_dir / "gitconfig"),
    ]


def check_readability(ctx: Context) -> Outcome:
    """Owner ruling 2; OD-A (2); RP-4; OQ-6. `.git/config` must be readable; an absent worktree,
    global, XDG, system or built-in file is acceptable; any existing file that cannot be read fails.
    Every include.path and includeIf.<condition>.path in a non-local file must name a readable
    regular file, whether or not its condition matches; included files join the including scope."""
    if readable(ctx.git_dir / "config") != "ok":
        return Outcome(FAIL, "readability", "a configuration file cannot be read", (("local", 1),))
    home = ctx.environ["HOME"]
    pending = [(scope, path, 0) for scope, path in base_configs(ctx)]
    configs: list[tuple[str, Path]] = []
    while pending:
        scope, path, depth = pending.pop(0)
        state = readable(path)
        if state == "absent" and depth == 0:
            continue
        if state != "ok":
            message = (
                "a configuration file cannot be read"
                if depth == 0
                else "an included configuration file cannot be resolved"
            )
            return Outcome(FAIL, "readability", message, ((scope, 1),))
        if depth > MAX_INCLUDE_DEPTH:
            return Outcome(STOP, "readability", "includes nest too deeply", ((scope, 1),))
        configs.append((scope, path))
        targets = config_values(ctx, path, r"^include\.path$|^includeif\..*\.path$")
        if targets is None:
            return Outcome(
                STOP, "readability", "Git cannot parse a configuration file", ((scope, 1),)
            )
        for value in targets:
            target = expand_path(value, path.parent, home)
            if target is None:
                return Outcome(
                    FAIL,
                    "readability",
                    "an included configuration file cannot be resolved",
                    ((scope, 1),),
                )
            pending.append((scope, target, depth + 1))
    ctx.configs = configs
    return Outcome(PASS, "readability", "every configuration file and include target is readable")


def filemode_problems(ctx: Context, scope: str, path: Path) -> list[str] | None:
    """RP-6: every core.filemode entry, read raw with no --type (Git dies on the first invalid
    entry), normalized by parse_bool. Returns the failing labels, or None if unreadable."""
    values = config_values(ctx, path, r"^core\.filemode$")
    if values is None:
        return None
    return [scope for value in values if parse_bool(value) is not True]


def check_local(ctx: Context) -> Outcome:
    """0050 §8 command 1 (OD-A (1), OD-A2). No local core.worktree, core.fsmonitor, core.hookspath
    or core.attributesfile, no include, includeIf or filter key; every core.filemode entry true.
    Every other local key passes: core.ignorecase and core.precomposeunicode included (OQ-2)."""
    path = ctx.git_dir / "config"
    names = config_names(ctx, path)
    if names is None:
        return Outcome(STOP, "local", "Git cannot parse a configuration file", (("local", 1),))
    forbidden = [
        key_label(n)
        for n in names
        if n.lower() in LOCAL_FORBIDDEN_KEYS
        or n.lower().split(".", 1)[0] in LOCAL_FORBIDDEN_SECTIONS
    ]
    if forbidden:
        return Outcome(FAIL, "local", "forbidden local configuration keys", _counted(forbidden))
    bad = filemode_problems(ctx, "local", path)
    if bad is None:
        return Outcome(STOP, "local", "Git cannot parse a configuration file", (("local", 1),))
    if bad:
        return Outcome(FAIL, "local", "core.filemode is false or invalid", _counted(bad))
    inventory = [f"local {namespace_label(n.split('.', 1)[0])}" for n in names]
    return Outcome(PASS, "local", "the local configuration passes", _counted(inventory))


def classify_nonlocal(name: str) -> str:
    """'pass', 'rule' (core.filemode) or 'stop' for one key outside the local scope (OQ-2; OQ-6;
    0050 §8: filter.* is harmless only if the attribute check finds no assigned filter)."""
    low = name.lower()
    section = low.split(".", 1)[0]
    if section not in RELEVANT_SECTIONS:
        return "pass"
    two_part = low.count(".") == 1
    if section == "core":
        if low == "core.filemode":
            return "rule"
        if low in CORE_ALWAYS_STOP:
            return "stop"
        if two_part and low in CORE_BY_ATTRIBUTE_CHECK + CORE_NEUTRALIZED + CORE_NO_EFFECT:
            return "pass"
        return "stop"
    if section == "filter":
        return "pass"
    if section == "include":
        return "pass" if low == "include.path" else "stop"
    if section == "includeif":
        return "pass" if not two_part and low.endswith(".path") else "stop"
    return "stop"  # diff.*


def check_scopes(ctx: Context) -> Outcome:
    """0050 §8 command 7 (OD-A (2), OD-A2; OQ-2): the worktree, global, XDG, system and built-in
    files and every file they include. core.filemode false or invalid fails; a relevant key whose
    effect the table cannot establish stops, reported only by scope and namespace."""
    bad: list[str] = []
    unevaluated: list[str] = []
    inventory: list[str] = []
    attributes: list[Path] = []
    home = ctx.environ["HOME"]
    for scope, path in ctx.configs:
        names = config_names(ctx, path)
        problems = filemode_problems(ctx, scope, path)
        targets = config_values(ctx, path, r"^core\.attributesfile$")
        if names is None or problems is None or targets is None:
            return Outcome(STOP, "scopes", "Git cannot parse a configuration file", ((scope, 1),))
        bad += problems
        for name in names:
            inventory.append(f"{scope} {namespace_label(name.split('.', 1)[0])}")
            if classify_nonlocal(name) == "stop":
                unevaluated.append(f"{scope} {key_label(name)}")
        for value in targets:
            target = expand_path(value, ctx.repo, home)
            if target is None:
                unevaluated.append(f"{scope} core.attributesfile")
            else:
                attributes.append(target)
    if bad:
        return Outcome(FAIL, "scopes", "core.filemode is false or invalid", _counted(bad))
    if unevaluated:
        return Outcome(
            STOP,
            "scopes",
            "relevant keys whose effect cannot be established",
            _counted(unevaluated),
        )
    ctx.attributes_files = attributes
    return Outcome(PASS, "scopes", "every other configuration scope passes", _counted(inventory))


def check_hooks(ctx: Context) -> Outcome:
    """0050 §8 command 2 (OQ-8; RP-8): absent passes; present, a real directory whose entries are
    all regular files (by lstat) named *.sample."""
    hooks = ctx.git_dir / "hooks"
    mode = _lmode(hooks)
    if mode == 0 and not os.path.lexists(hooks):
        return Outcome(PASS, "hooks", "no hooks directory")
    if not stat.S_ISDIR(mode):
        return Outcome(STOP, "hooks", "the hooks directory is not a real directory")
    try:
        entries = os.listdir(hooks)
    except OSError:
        return Outcome(STOP, "hooks", "the hooks directory cannot be read")
    bad = [e for e in entries if not (e.endswith(".sample") and stat.S_ISREG(_lmode(hooks / e)))]
    if bad:
        return Outcome(STOP, "hooks", "entries other than *.sample files", (("hooks", len(bad)),))
    return Outcome(PASS, "hooks", "only *.sample files", (("hooks", len(entries)),))


def check_info(ctx: Context) -> Outcome:
    """0050 §8 command 3 (OQ-8; RP-8; owner approval note 3): `exclude` is the only entry, a regular
    file whose every line is empty or starts with #."""
    info = ctx.git_dir / "info"
    if not stat.S_ISDIR(_lmode(info)):
        return Outcome(STOP, "info", "no real .git/info directory")
    try:
        entries = os.listdir(info)
    except OSError:
        return Outcome(STOP, "info", ".git/info cannot be read")
    others = [info_label(e) for e in entries if e != INFO_PERMITTED]
    if others:
        return Outcome(STOP, "info", "entries other than exclude", _counted(others))
    exclude = info / INFO_PERMITTED
    if not stat.S_ISREG(_lmode(exclude)):
        return Outcome(STOP, "info", "exclude is missing or not a regular file")
    try:
        lines = exclude.read_bytes().split(b"\n")
    except OSError:
        return Outcome(STOP, "info", "exclude cannot be read")
    if any(line and not line.startswith(b"#") for line in lines):
        return Outcome(STOP, "info", "exclude holds more than comments")
    return Outcome(PASS, "info", "exclude holds only comments")


def assigns_filter(text: bytes) -> bool:
    """Whether an attribute file names `filter` as set or with a value on any line, macro lines
    included. Used for the system and built-in files, which tests cannot make Git read."""
    for line in text.split(b"\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith(b"#"):
            continue
        for token in stripped.split()[1:]:
            if token == b"filter" or token.startswith(b"filter="):
                return True
    return False


def check_attributes(ctx: Context) -> Outcome:
    """RP-5 (0050 §8 filter rule; RP-4): no tracked path carries an assigned `filter` attribute from
    any source Git honours. Existing attribute sources must be readable; tracked paths come from
    `ls-files -z`; a tracked path with a line break stops; `check-attr` runs in worktree mode, so
    tracked, untracked and ignored worktree `.gitattributes` all count."""
    assert ctx.system_config is not None and ctx.builtin_dir is not None
    system_attributes = ctx.system_config.parent / "gitattributes"
    builtin_attributes = ctx.builtin_dir / "gitattributes"
    sources = [
        _xdg(ctx, "attributes"),
        system_attributes,
        builtin_attributes,
        *ctx.attributes_files,
    ]
    if any(readable(p) == "unreadable" for p in sources):
        return Outcome(STOP, "attributes", "an attribute source cannot be read")
    for path in (system_attributes, builtin_attributes):
        if readable(path) == "ok" and assigns_filter(path.read_bytes()):
            return Outcome(STOP, "attributes", "a system attribute file assigns filter")
    rc, out = git(ctx, "ls-files", "-z")
    if rc != 0:
        return Outcome(STOP, "attributes", "Git cannot list the tracked paths")
    tracked = [p for p in out.split(b"\0") if p]
    if any(b"\n" in p for p in tracked):
        return Outcome(STOP, "attributes", "a tracked path contains a line break")
    directories = {b""}
    for path in tracked:
        parts = path.split(b"/")[:-1]
        directories.update(b"/".join(parts[: i + 1]) for i in range(len(parts)))
    for directory in directories:
        candidate = ctx.repo / os.fsdecode(directory) / ".gitattributes"
        mode = _lmode(candidate)
        if mode and (not stat.S_ISREG(mode) or readable(candidate) != "ok"):
            return Outcome(STOP, "attributes", "an attribute source cannot be read")
    rc, out = git(
        ctx, "check-attr", "-z", "--stdin", "filter", stdin=b"".join(p + b"\0" for p in tracked)
    )
    fields = out.split(b"\0")[:-1] if out else []
    if rc != 0 or len(fields) != 3 * len(tracked):
        return Outcome(STOP, "attributes", "Git cannot evaluate the filter attribute")
    assigned = sum(1 for i in range(2, len(fields), 3) if fields[i] not in FILTER_UNASSIGNED)
    if assigned:
        return Outcome(
            STOP, "attributes", "tracked paths carry a filter attribute", (("tracked", assigned),)
        )
    ctx.tracked = tracked
    return Outcome(PASS, "attributes", "no tracked path carries a filter attribute")


# --- step 2: only after every step-1 check passed -------------------------------------------------


def check_index_flags(ctx: Context) -> Outcome:
    """0050 §8 command 4: every index entry is an ordinary cached entry (`H` in `ls-files -v`)."""
    rc, out = git(ctx, "ls-files", "-v", "-z")
    if rc != 0:
        return Outcome(STOP, "index", "Git cannot list the index")
    labels = []
    for record in (r for r in out.split(b"\0") if r):
        tag = record[:1]
        if tag == b"H" and record[1:2] == b" ":
            continue
        if tag.islower():
            labels.append("assume-unchanged")
        elif tag == b"S":
            labels.append("skip-worktree")
        else:
            labels.append("other flag")
    if labels:
        return Outcome(FAIL, "index", "index entries that are not ordinary", _counted(labels))
    return Outcome(PASS, "index", "every index entry is ordinary")


def check_ignored(ctx: Context) -> Outcome:
    """0050 §8 command 5 (OD-4; OQ-3; RP-2): every ignored entry Git lists has its deciding rule in
    the root `.gitignore`. Anything else, including an untracked directory whose own .gitignore
    ignores itself (C-1), stops. Ignored path names are never printed."""
    rc, out = git(
        ctx,
        *IGNORED_SET_OPTIONS,
        "ls-files",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
        "-z",
    )
    if rc != 0:
        return Outcome(STOP, "ignored", "Git cannot list the ignored set")
    entries = [p for p in out.split(b"\0") if p]
    if not entries:
        return Outcome(PASS, "ignored", "the ignored set is empty")
    rc, out = git(
        ctx,
        *IGNORED_SET_OPTIONS,
        "check-ignore",
        "-v",
        "-n",
        "-z",
        "--no-index",
        "--stdin",
        stdin=b"".join(p + b"\0" for p in entries),
    )
    fields = out.split(b"\0")[:-1] if out else []
    if rc not in (0, 1) or len(fields) != 4 * len(entries):
        return Outcome(STOP, "ignored", "Git cannot attribute the ignored set")
    rules: list[str] = []
    unattributed = 0
    for i in range(0, len(fields), 4):
        source, line, pattern = fields[i], fields[i + 1], fields[i + 2]
        if source == ROOT_GITIGNORE and line.isdigit():
            rules.append(rule_label(line, pattern))
        else:
            unattributed += 1
    if unattributed:
        return Outcome(
            STOP,
            "ignored",
            "ignored entries not decided by the root .gitignore",
            (("unattributed", unattributed),),
        )
    return Outcome(
        PASS, "ignored", "every ignored entry is decided by the root .gitignore", _counted(rules)
    )


STEP_1: tuple[Callable[[Context], Outcome], ...] = (
    check_environment,
    check_locations,
    check_readability,
    check_local,
    check_scopes,
    check_hooks,
    check_info,
    check_attributes,
)
STEP_2: tuple[Callable[[Context], Outcome], ...] = (check_index_flags, check_ignored)


def emit(outcome: Outcome, out) -> None:
    print(f"{outcome.status} {outcome.check}: {outcome.message}", file=out)
    for label, count in outcome.items:
        print(f"    {label} n={count}", file=out)


def run(
    repo: Path,
    environ: Mapping[str, str],
    out,
    *,
    git_env: Mapping[str, str] | None = None,
    builtin_dir: Path | None = None,
) -> int:
    """Run every check in order, stopping at the first that does not pass. `git_env` and
    `builtin_dir` are test seams only (synthetic system and built-in files); main() never sets
    them, and `environ` is what the environment check inspects."""
    ctx = Context(repo, dict(environ), dict(git_env or {}), builtin_dir)
    print("freeze-time Git preflight (Decision 0050 §8)", file=out)
    try:
        for check in STEP_1 + STEP_2:
            outcome = check(ctx)
            emit(outcome, out)
            if outcome.status != PASS:
                print(f"OVERALL {outcome.status}", file=out)
                return EXIT[outcome.status]
    except Exception:  # never print an exception: its message can quote a value or a path
        print("STOP internal: an unexpected error", file=out)
        print(f"OVERALL {STOP}", file=out)
        return EXIT[STOP]
    print(f"OVERALL {PASS}", file=out)
    return EXIT[PASS]


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(
        prog="freeze_git_preflight.py",
        description="Read-only freeze-time Git preflight (Decision 0050 §8).",
    )
    parser.add_argument("--repo", required=True, help="the repository root (its .git directory)")
    try:
        args = parser.parse_args(argv)
    except Usage:
        print("usage: freeze_git_preflight.py --repo <repository root>", file=sys.stderr)
        return EXIT_USAGE
    return run(Path(os.path.abspath(args.repo)), os.environ, sys.stdout)


if __name__ == "__main__":
    sys.exit(main())
