"""The analysis output (decision 0054 §6.1, §5.19).

`analysis.json` is canonical JSON: sorted keys, two-space indentation, the fixed separators
`(",", ": ")`, ASCII only, no NaN or Infinity, one trailing newline. It carries no timestamp and no
absolute path, so the same inputs always give the same bytes. It is written only after every gate
has passed, into the `--out` directory analysis creates (never an existing one): each file is
created exclusively, mode 0644, fsynced, and the directory and its parent are synced. If writing
fails, what this call created is removed and nothing is left at `--out`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from safeops.analysis.inputs import AnalysisError, OutputRefused

FILE_MODE = 0o644
DIRECTORY_MODE = 0o755
ANALYSIS_JSON = "analysis.json"


def render(document: dict) -> bytes:
    return (
        json.dumps(
            document,
            sort_keys=True,
            indent=2,
            separators=(",", ": "),
            ensure_ascii=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("ascii")


def _sync(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)  # never the umask's choice
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def install(out: Path, files: dict[str, bytes]) -> None:
    """Create the new directory `out` and write `files` (name -> bytes) into it."""
    out = Path(out)
    try:
        os.mkdir(out, DIRECTORY_MODE)
    except FileExistsError:
        raise OutputRefused(f"--out {out} appeared meanwhile; analysis never overwrites") from None
    except OSError as exc:
        raise OutputRefused(f"--out {out} could not be created: {exc.strerror}") from None
    written: list[Path] = []
    try:
        os.chmod(out, DIRECTORY_MODE)
        for name in sorted(files):
            path = out / name
            _write(path, files[name])
            written.append(path)
        _sync(out)
        _sync(out.parent)
    except OSError as exc:
        for path in written:
            path.unlink(missing_ok=True)
        try:
            os.rmdir(out)
        except OSError:
            pass
        raise AnalysisError(f"--out {out} could not be written: {exc}") from None
