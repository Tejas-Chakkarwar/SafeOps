"""The exclusive campaign-level operation lock and the campaign lock hierarchy (decision 0047
§13 "one unit at a time", A19.6, A19.9; the B3b-1 handover's N-8). M14B-3b-2a. Campaign-core
code: file I/O only.

**One lock per authority-sensitive operation (N-8).** Every operation that changes retained
campaign or qualification authority holds one exclusive campaign-level lock for its whole
duration, from the authoritative reconstruction through its last durable write: qualification
mutation (open, attempt, recover, review, reconcile, close), campaign opening, a Phase-A run,
a campaign rebuild, an owner review, a reconciliation and, later, close. Two operator processes
can therefore never consume the same authority, start two rebuilds, race reservations or publish
conflicting review or reconciliation state. Read-only queries (status, reconstruction, the
population read) never take it and never create anything.

**The established primitive (M11D's and M11C's, unchanged in kind).** The lock is one file,
created with O_CREAT|O_EXCL|O_NOFOLLOW (atomic across processes on the local filesystem), holding
`pid <pid> <token>`. It is never waited for: a lock another process holds is refused at once
(`OperationLocked`), so no acquisition can hang. It is never broken automatically, stale or not:
the established primitive defines no stale-lock break, and none is added (a lock left by a process
that died is removed only by an operator who has confirmed no campaign operation is running). It is
released in `finally`, on normal completion and on every exception, and only if the file still
holds this acquisition's own token. Locations are deterministic:
`<campaign_dir>/.campaign-operation.lock` and `<qualification root>/.qualification-operation.lock`.
Neither file is a manifest, record, reconciliation or binding: no reader of scientific state reads
it, and it never enters the population.

**The hierarchy.** The campaign lock is always the outermost lock. The narrower qualification lock
is acquired only while this thread already holds the campaign lock of the same campaign directory;
acquiring it otherwise is refused (`LockOrderError`), and so is acquiring the campaign lock while
any narrower lock is held. A second acquisition of a lock this thread already holds is refused
explicitly (`LockAlreadyHeld`): no lock is re-entrant, so an operation can never be nested inside
another operation by accident. The M11D smoke lock and the M11C family-run lock belong to finished
milestones; no campaign code acquires them.
"""

from __future__ import annotations

import contextlib
import functools
import os
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

CAMPAIGN_LOCK_NAME = ".campaign-operation.lock"
QUALIFICATION_LOCK_NAME = ".qualification-operation.lock"
CAMPAIGN = "campaign"
QUALIFICATION = "qualification"


class LockError(RuntimeError):
    """A campaign operation lock could not be taken or released as required."""


class OperationLocked(LockError):
    """Another process (or thread) holds the lock: it may be mid-operation."""


class LockAlreadyHeld(LockError):
    """This thread already holds that lock: operations are never nested."""


class LockOrderError(LockError):
    """The campaign lock is always the outermost lock."""


_local = threading.local()


def held() -> tuple[tuple[str, Path], ...]:
    """The locks this thread holds, outermost first."""
    return tuple(getattr(_local, "stack", ()))


def _push(kind: str, path: Path) -> None:
    _local.stack = (*held(), (kind, path))


def _pop(kind: str, path: Path) -> None:
    stack = list(held())
    if not stack or stack[-1] != (kind, path):
        raise LockError("lock release out of order")
    stack.pop()
    _local.stack = tuple(stack)


@contextlib.contextmanager
def _exclusive(kind: str, path: Path) -> Iterator[str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink() or not path.parent.is_dir():
        raise LockError(f"{path.parent} is not a directory")
    token = str(uuid.uuid4())
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError as exc:
        raise OperationLocked(
            f"another {kind} operation holds {path}; remove it only after confirming no campaign"
            " operation is running"
        ) from exc
    try:
        os.write(fd, f"pid {os.getpid()} {token}\n".encode())
    finally:
        os.close(fd)
    _push(kind, path)
    try:
        yield token
    finally:
        _pop(kind, path)
        try:
            mine = path.read_bytes() == f"pid {os.getpid()} {token}\n".encode()
        except OSError:
            mine = False
        if mine:
            path.unlink()


def campaign_lock_path(campaign_dir: Path) -> Path:
    return Path(campaign_dir) / CAMPAIGN_LOCK_NAME


def qualification_lock_path(root: Path) -> Path:
    return Path(root) / QUALIFICATION_LOCK_NAME


@contextlib.contextmanager
def campaign_lock(campaign_dir: Path) -> Iterator[str]:
    """Hold the exclusive campaign operation lock (the outermost lock)."""
    path = campaign_lock_path(campaign_dir)
    stack = held()
    if any(kind != CAMPAIGN for kind, _ in stack):
        raise LockOrderError("the campaign lock is never acquired inside a narrower lock")
    if any(kind == CAMPAIGN for kind, _ in stack):
        raise LockAlreadyHeld(f"{path} is already held by this operation")
    with _exclusive(CAMPAIGN, path) as token:
        yield token


@contextlib.contextmanager
def qualification_lock(root: Path, *, campaign_dir: Path) -> Iterator[str]:
    """Hold the qualification lock, inside this thread's campaign lock of `campaign_dir`."""
    path = qualification_lock_path(root)
    stack = held()
    if not stack or stack[-1] != (CAMPAIGN, campaign_lock_path(campaign_dir)):
        raise LockOrderError(
            "the qualification lock is acquired only inside the campaign lock of its campaign"
        )
    with _exclusive(QUALIFICATION, path) as token:
        yield token


def campaign_operation(method: Callable) -> Callable:
    """A method of an object with `campaign_dir` that runs under the campaign lock."""

    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with campaign_lock(self.campaign_dir):
            return method(self, *args, **kwargs)

    locked.__campaign_lock__ = CAMPAIGN
    return locked


def campaign_function(function: Callable) -> Callable:
    """A function taking a keyword `campaign_dir` that runs under the campaign lock."""

    @functools.wraps(function)
    def locked(*args, campaign_dir, **kwargs):
        with campaign_lock(campaign_dir):
            return function(*args, campaign_dir=campaign_dir, **kwargs)

    locked.__campaign_lock__ = CAMPAIGN
    return locked


def qualification_operation(method: Callable) -> Callable:
    """A method of an object with `campaign_dir` and `root` (the qualification root) that runs
    under the campaign lock, then the qualification lock: always in that order."""

    @functools.wraps(method)
    def locked(self, *args, **kwargs):
        with campaign_lock(self.campaign_dir):
            with qualification_lock(self.root, campaign_dir=self.campaign_dir):
                return method(self, *args, **kwargs)

    locked.__campaign_lock__ = QUALIFICATION
    return locked
