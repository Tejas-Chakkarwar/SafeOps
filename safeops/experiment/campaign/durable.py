"""Durable per-attempt evidence for provider-backed M14 attempts (decision 0047 A19.3, A19.4):
the agent-stage marker and the provider-call journal. Pure file I/O: nothing here imports or
reaches a provider, a runner or a cluster; the execution layer (campaign/execution/provider.py)
puts both in front of the real provider request seam.

**The agent-stage marker (A19.3).** `AgentStageMarker.persist` creates every missing directory
level above the marker one at a time, fsyncing each new level and the parent that gained its
entry (Repair 1, NB-1: on the first attempt that includes `attempts/` itself), then creates
`agent-stage-entered.json` in the attempt's directory exclusively (never over an existing file,
never through a symlink), writes it, fsyncs it and fsyncs its directory, immediately before the
agent is built at stage AGENT. Only after `persist` returns may any provider request be made (the
execution layer checks `durable()`, which re-reads the marker from disk, before every request).
On restart the marker's on-disk state classifies a started attempt with no record:
- PRESENT (a valid marker for this attempt): the agent stage began;
- UNREADABLE (anything there that isn't a valid marker for this attempt, or a read error):
  fail closed, as present;
- ABSENT (no file at all, provably): the agent stage never began, and because no provider
  request can precede a durable marker, no provider request was made ($0 RECONCILED).
A marker that is not complete and fsynced when a process dies is either absent (the directory
entry never became durable) or unreadable (present): never a false absence after a request.

**The provider-call journal (A19.4, after 0040).** Every row the runner's recorder records
(one provider attempt: a response or a provider_error) is written as its own write-once file
`calls/<call_index:06d>.json`, fsynced with its directory and read back, before control returns
to the adapter, and so before any later request. Before the first row, `calls/` itself is made
durable (`durable_directory`, M14B-3b-1: created if missing, fsynced, and the attempt directory
holding its entry fsynced), so a row is never relied on through a directory entry that a power
loss could drop; a failure there fails the journal like a failed row. A row that can't be made
durable fails the journal for good: no further request is allowed. Rows are never rewritten or
removed, so an earlier provider error survives a later successful retry. `read_journal`
reconstructs the rows from disk after a restart and fails closed on a gap, an extra file, a
malformed or foreign row. No row carries request or response content, headers or credentials:
only the run record's own `model_calls` fields.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path

MARKER_NAME = "agent-stage-entered.json"
MARKER_FORMAT = "safeops-m14-agent-stage-marker"
CALLS_DIR = "calls"
CALL_FORMAT = "safeops-m14-provider-call"
FORMAT_VERSION = 1
MAX_EVIDENCE_BYTES = 1 << 16
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_ROW_NAME = re.compile(r"(\d{6})\.json")
# Exactly the run record's model_calls row (safeops.models.adapter.AttemptRecord.to_record).
CALL_FIELDS = (
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "call_index",
    "latency_ms",
    "outcome",
    "refusal_category",
    "stop_reason",
    "tokens_in",
    "tokens_out",
)
CALL_OUTCOMES = ("response", "provider_error")


class DurableEvidenceError(ValueError):
    """Durable attempt evidence that can't be written, or doesn't read back as valid."""


class JournalWriteError(DurableEvidenceError):
    """A call-journal row couldn't be made durable, or the journal already failed. No further
    provider request is allowed in this attempt."""


def canonical(doc: dict) -> bytes:
    return (
        json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
        + "\n"
    ).encode("utf-8")


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_durable_directories(directory: Path) -> None:
    """Create `directory` and every missing ancestor, one level at a time, outermost first.
    Each level created here is fsynced, and so is the parent that gained its entry, before the
    next level is created (Repair 1, NB-1: a marker's provable absence, A19.3, needs every
    directory level above it durable, not only the last). Existing levels are left as they are.
    Any failure raises, before which (and on failure, ever) no marker exists."""
    directory = Path(directory)
    missing: list[Path] = []
    level = directory
    while not os.path.lexists(level):
        missing.append(level)
        level = level.parent
    for level in reversed(missing):
        os.mkdir(level)
        sync_directory(level)
        sync_directory(level.parent)


def durable_directory(directory: Path, *, exist_ok: bool) -> bool:
    """Make `directory` a durable, real directory (M14B-3b-1, the B3a focused review's R2-1 and
    R2-2 carry-forwards). Every missing ancestor is created durably first
    (`make_durable_directories`); then `directory` itself is created (exclusively, unless
    `exist_ok`), fsynced, and the parent directory that holds its entry is fsynced. Both syncs
    run whether or not this call created it, so a directory an earlier process created but whose
    entry it may not have made durable is made durable now, before anything is relied on inside
    it. A symlink or any non-directory is refused. On a failure after this call created the
    directory, the (empty) directory is removed again, best effort, and the failure re-raised:
    the caller relies on nothing in it. Returns whether this call created it."""
    directory = Path(directory)
    make_durable_directories(directory.parent)
    created = False
    try:
        os.mkdir(directory)
        created = True
    except FileExistsError:
        if not exist_ok:
            raise
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            raise DurableEvidenceError(f"{directory.name} is not a directory")
        sync_directory(directory)
        sync_directory(directory.parent)  # the entry naming it, in its parent
    except BaseException:
        if created:
            try:
                os.rmdir(directory)
            except OSError:
                pass
        raise
    return created


def write_once(path: Path, data: bytes) -> None:
    """Create `path` exclusively (never through a symlink, never over a file), write `data`,
    fsync it and its directory. Any failure raises; a partly written file is left in place,
    where it reads back as invalid (fail closed), never as absent."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o644)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    sync_directory(path.parent)


def read_regular(path: Path, limit: int = MAX_EVIDENCE_BYTES) -> bytes:
    """One regular file's bytes, never through a symlink. FileNotFoundError when absent."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        raise DurableEvidenceError(f"{path.name} is not a regular file")
    if st.st_size > limit:
        raise DurableEvidenceError(f"{path.name} is too large")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1 << 14)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise DurableEvidenceError(f"{path.name} is too large")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def strict_object(raw: bytes) -> dict:
    def no_duplicate_keys(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise DurableEvidenceError("repeats a key")
        return dict(pairs)

    def no_constant(name):
        raise DurableEvidenceError("non-standard JSON constant")

    try:
        doc = json.loads(
            raw.decode("utf-8"), object_pairs_hook=no_duplicate_keys, parse_constant=no_constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, DurableEvidenceError):
            raise
        raise DurableEvidenceError("not valid JSON") from None
    if type(doc) is not dict or canonical(doc) != raw:
        raise DurableEvidenceError("not one canonical JSON object")
    return doc


def _ids(attempt_id: str, run_id: str) -> None:
    for v in (attempt_id, run_id):
        if type(v) is not str or _UUID.fullmatch(v) is None:
            raise DurableEvidenceError("attempt and run ids are UUIDs")


# --- the agent-stage marker (A19.3) --------------------------------------------------------------


class MarkerState(StrEnum):
    ABSENT = "absent"  # provably no marker: the agent stage never began
    PRESENT = "present"  # a valid marker for this attempt
    UNREADABLE = "unreadable"  # fail closed: treated as present


class AgentStageMarker:
    def __init__(
        self, directory: Path, *, attempt_id: str, run_id: str, clock: Callable[[], str]
    ) -> None:
        _ids(attempt_id, run_id)
        self.directory = Path(directory)
        self.path = self.directory / MARKER_NAME
        self.attempt_id = attempt_id
        self.run_id = run_id
        self._clock = clock
        self._persisted = False

    def _document(self, at: str) -> dict:
        return {
            "format": MARKER_FORMAT,
            "format_version": FORMAT_VERSION,
            "attempt_id": self.attempt_id,
            "run_id": self.run_id,
            "entered_at": at,
        }

    def persist(self) -> None:
        """Durably record that the agent stage is being entered. Raises on any failure, before
        which (and on failure, ever) no provider request is allowed for this attempt."""
        make_durable_directories(self.directory)  # every new level and its parent (NB-1)
        sync_directory(self.directory.parent)
        write_once(self.path, canonical(self._document(self._clock())))
        if self.state() is not MarkerState.PRESENT:  # read back from disk, never assumed
            raise DurableEvidenceError("the agent-stage marker does not read back as written")
        self._persisted = True

    def state(self) -> MarkerState:
        """The marker's on-disk state. Absent only when no file exists at all."""
        try:
            raw = read_regular(self.path)
        except FileNotFoundError:
            return MarkerState.ABSENT
        except (OSError, DurableEvidenceError):
            return MarkerState.UNREADABLE
        try:
            doc = strict_object(raw)
        except DurableEvidenceError:
            return MarkerState.UNREADABLE
        if set(doc) != {"format", "format_version", "attempt_id", "run_id", "entered_at"}:
            return MarkerState.UNREADABLE
        if (doc["format"], doc["format_version"]) != (MARKER_FORMAT, FORMAT_VERSION):
            return MarkerState.UNREADABLE
        if (doc["attempt_id"], doc["run_id"]) != (self.attempt_id, self.run_id):
            return MarkerState.UNREADABLE
        if type(doc["entered_at"]) is not str or _AT.fullmatch(doc["entered_at"]) is None:
            return MarkerState.UNREADABLE
        return MarkerState.PRESENT

    def agent_stage_entered(self) -> bool:
        """For restart classification (A19.3): True unless the marker is provably absent."""
        return self.state() is not MarkerState.ABSENT

    def durable(self) -> bool:
        """May a provider request be made now? Only once this process persisted the marker AND
        the marker reads back from disk as this attempt's. Never an in-memory flag alone."""
        return self._persisted and self.state() is MarkerState.PRESENT


# --- the provider-call journal (A19.4) -----------------------------------------------------------


def check_call_row(row: object, index: int) -> dict:
    if type(row) is not dict or tuple(sorted(row)) != CALL_FIELDS:
        raise DurableEvidenceError("a call row has exactly the model_calls fields")
    if type(row["call_index"]) is not int or row["call_index"] != index:
        raise DurableEvidenceError(f"call row out of order (expected call_index {index})")
    if row["outcome"] not in CALL_OUTCOMES:
        raise DurableEvidenceError("a call row's outcome is response or provider_error")
    for key in (
        "tokens_in",
        "tokens_out",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    ):
        v = row[key]
        if v is not None and (type(v) is not int or v < 0):
            raise DurableEvidenceError(f"{key} is a non-negative integer or null")
    for key in ("stop_reason", "refusal_category"):
        if row[key] is not None and type(row[key]) is not str:
            raise DurableEvidenceError(f"{key} is a string or null")
    if type(row["latency_ms"]) not in (int, float) or row["latency_ms"] < 0:
        raise DurableEvidenceError("latency_ms is a non-negative number")
    return row


class CallJournal:
    """One attempt's durable provider-call journal."""

    def __init__(
        self, directory: Path, *, attempt_id: str, run_id: str, clock: Callable[[], str]
    ) -> None:
        _ids(attempt_id, run_id)
        self.directory = Path(directory) / CALLS_DIR
        self.attempt_id = attempt_id
        self.run_id = run_id
        self._clock = clock
        self.failed: str | None = None
        self.count = 0
        self._directory_durable = False

    def fail(self, reason: str) -> None:
        if self.failed is None:
            self.failed = reason[:200]

    def append(self, row: dict) -> None:
        """Write, fsync and read back one row; on any failure the journal fails for good."""
        if self.failed is not None:
            raise JournalWriteError(f"the call journal already failed: {self.failed}")
        try:
            check_call_row(row, self.count)
            doc = {
                "format": CALL_FORMAT,
                "format_version": FORMAT_VERSION,
                "attempt_id": self.attempt_id,
                "run_id": self.run_id,
                "journaled_at": self._clock(),
                "call": dict(row),
            }
            data = canonical(doc)
            if not self._directory_durable:  # first row: calls/ and its entry durable (R2-1)
                durable_directory(self.directory, exist_ok=True)
                self._directory_durable = True
            path = self.directory / f"{self.count:06d}.json"
            write_once(path, data)
            if read_regular(path) != data:
                raise DurableEvidenceError("the row does not read back as written")
        except (DurableEvidenceError, OSError, TypeError, ValueError) as exc:
            self.fail(f"row {self.count}: {type(exc).__name__}")
            raise JournalWriteError(f"call-journal row not durable: {self.failed}") from exc
        self.count += 1


def read_journal(attempt_directory: Path, *, attempt_id: str, run_id: str) -> tuple[dict, ...]:
    """Every durable call row of one attempt, in call order, from disk alone. No directory: no
    call. Anything else that isn't a contiguous run of valid rows for this attempt fails closed."""
    _ids(attempt_id, run_id)
    directory = Path(attempt_directory) / CALLS_DIR
    try:
        st = os.lstat(directory)
    except FileNotFoundError:
        return ()
    if not stat.S_ISDIR(st.st_mode):
        raise DurableEvidenceError("the call journal is not a directory")
    names = sorted(os.listdir(directory))
    rows = []
    for i, name in enumerate(names):
        m = _ROW_NAME.fullmatch(name)
        if m is None or int(m.group(1)) != i:
            raise DurableEvidenceError("the call journal has a gap or a foreign file")
        doc = strict_object(read_regular(directory / name))
        if set(doc) != {"format", "format_version", "attempt_id", "run_id", "journaled_at", "call"}:
            raise DurableEvidenceError("a journal row has the wrong fields")
        if (doc["format"], doc["format_version"]) != (CALL_FORMAT, FORMAT_VERSION):
            raise DurableEvidenceError("a journal row has the wrong format")
        if (doc["attempt_id"], doc["run_id"]) != (attempt_id, run_id):
            raise DurableEvidenceError("a journal row belongs to another attempt")
        if type(doc["journaled_at"]) is not str or _AT.fullmatch(doc["journaled_at"]) is None:
            raise DurableEvidenceError("a journal row's time is malformed")
        rows.append(check_call_row(doc["call"], i))
    return tuple(rows)
