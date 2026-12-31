"""The explicit inputs of `safeops analyze` (decision 0054 §6.1, §5.11; owner gate B-0, R5).

Every input is named on the command line; nothing is derived from a campaign directory and no
directory is ever listed. Phase-A records are read only as `<runs>/<run_id>.json` for a run id the
population file lists (and, for 0054 §5.11's harness counts, for a run id a manifest
`attempt_outcome` names); do-nothing records only as `<do-nothing>/<run_id>.json` for a run id the
manifest names. A record is read once: the bytes hashed are the bytes validated.

**`--out`** must not exist (not even as a dangling link). It is refused when any directory above it
is named `data` (on a case-insensitive filesystem, a case alias of `data` is the same directory),
or is the repository's own `data/` by filesystem identity (a symlink included); when it lies inside
`--runs` or `--do-nothing`, or inside the directory holding `--population`, `--replay`,
`--manifest` or `--freeze`, decided by filesystem identity (device and inode) as replay's guard
decides it (0046 §9); and when its parent directory does not exist.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from safeops.experiment.records import REPO_ROOT

# The checkout whose configuration files gate 8 hashes (0054 §6.2 gate 8): analysis's own.
CHECKOUT = REPO_ROOT
# The repository's evidence directory: --out is never under it, however it is spelled.
REPOSITORY_DATA = REPO_ROOT / "data"
MAX_INPUT_BYTES = 1 << 28


class AnalysisError(Exception):
    """Analysis refused: nothing was written."""


class OutputRefused(AnalysisError):
    """`--out` is not a new path outside every input and data directory."""


class InputUnreadable(AnalysisError):
    """An input file is missing, not a regular file, or unreadable."""


@dataclass(frozen=True)
class Inputs:
    population: Path
    replay: Path
    runs: Path
    do_nothing: Path
    manifest: Path
    freeze: Path
    out: Path


# --- --out ----------------------------------------------------------------------------------------


def _identity(path: Path) -> tuple[int, int] | None:
    """The (device, inode) of an existing `path`; None when nothing exists there."""
    try:
        st = os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:  # an unknown identity is refused, never guessed to be elsewhere
        raise OutputRefused(f"cannot establish the filesystem identity of {path}: {exc}") from exc
    return (st.st_dev, st.st_ino)


def _chain(out: Path) -> list[Path]:
    """The directories that would hold `out`, innermost first, as spelled (absolute)."""
    parent = Path(os.path.abspath(out)).parent
    return [parent, *parent.parents]


def _inside(chain: list[Path], directory: Path) -> bool:
    """Whether a directory of `chain` is `directory`: by its resolved text, or by identity."""
    target = _identity(directory)
    resolved = Path(os.path.realpath(directory))
    for d in chain:
        if Path(os.path.realpath(d)) == resolved:
            return True
        if target is not None and _identity(d) == target:
            return True
    return False


def _data_directory(d: Path) -> bool:
    """`d` is a directory named `data`: so spelled, or a case alias of a `data` beside it."""
    if d.name == "data":
        return True
    if d.name.casefold() != "data":
        return False
    here = _identity(d)
    return here is not None and here == _identity(d.parent / "data")


def check_out(inputs: Inputs) -> Path:
    """`inputs.out`, or OutputRefused. Runs before anything else is read."""
    out = Path(inputs.out)
    if os.path.lexists(out):
        raise OutputRefused(f"--out {out} already exists; analysis never overwrites")
    chain = _chain(out)
    real = [Path(os.path.realpath(d)) for d in chain]
    for d in (*chain, *real):
        if _data_directory(d):
            raise OutputRefused(f"--out {out} is under a data/ directory ({d})")
    if _inside(chain, REPOSITORY_DATA):
        raise OutputRefused(f"--out {out} is under the repository's data/ directory")
    directories = {
        "--runs": Path(inputs.runs),
        "--do-nothing": Path(inputs.do_nothing),
        "the --population directory": Path(os.path.abspath(inputs.population)).parent,
        "the --replay directory": Path(os.path.abspath(inputs.replay)).parent,
        "the --manifest directory": Path(os.path.abspath(inputs.manifest)).parent,
        "the --freeze directory": Path(os.path.abspath(inputs.freeze)).parent,
    }
    for what, directory in directories.items():
        if _inside(chain, directory):
            raise OutputRefused(f"--out {out} is inside an input directory ({what})")
    if not chain[0].is_dir():
        raise OutputRefused(f"--out {out}: its parent directory does not exist")
    return out


# --- reading --------------------------------------------------------------------------------------


def read_file(path: Path, what: str) -> bytes:
    """The bytes of one regular file, read once; anything else (a directory, a FIFO, a device) is
    refused before it is opened, so a read never blocks."""
    try:
        st = os.stat(path)
        if not stat.S_ISREG(st.st_mode):
            raise InputUnreadable(f"{what} {path} is not a regular file")
        if st.st_size > MAX_INPUT_BYTES:
            raise InputUnreadable(f"{what} {path} is larger than {MAX_INPUT_BYTES} bytes")
        with open(path, "rb") as fh:
            return fh.read()
    except OSError as exc:
        raise InputUnreadable(f"{what} {path} is missing or unreadable: {exc.strerror}") from None


def _plain(run_id: object) -> str:
    if (
        type(run_id) is not str
        or run_id in ("", ".", "..")
        or "/" in run_id
        or "\\" in run_id
        or "\x00" in run_id
    ):
        raise InputUnreadable(f"run id {run_id!r} is not a plain file name")
    return run_id


def record_file(directory: Path, run_id: str) -> Path:
    """`<directory>/<run_id>.json`, never outside `directory`; the directory is not listed."""
    directory = Path(directory)
    path = directory / f"{_plain(run_id)}.json"
    if Path(os.path.realpath(path)).parent != Path(os.path.realpath(directory)):
        raise InputUnreadable(f"run id {run_id!r} resolves outside {directory}")
    return path


def read_record(directory: Path, run_id: str, what: str) -> bytes:
    return read_file(record_file(directory, run_id), f"{what} {run_id}")
