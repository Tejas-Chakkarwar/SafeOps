"""Child-process probes for the offline filesystem guard canaries (M14B-3b-2b-1 Repair 1, F-01).

Not collected by the normal run (the file name doesn't match `test_*.py`): only
tests/test_m14b3b2b1_offline_guard.py runs it, in a separate `python -m pytest` process with
tests/conftest.py (and so the guard) loaded as usual. Every path comes from that parent canary
and is a synthetic file it created under its own tmp_path; nothing here names a real location.

- `SAFEOPS_FS_GUARD_PROBE`: the synthetic credential file to try to read (the read's
  PermissionError is swallowed, as application code might); `SAFEOPS_FS_GUARD_PROBE_AT` says when:
  `collect` (module import), `setup` (a fixture) or `call` (the test body).
- `SAFEOPS_FS_GUARD_RESULT`: where the probe writes what happened (`refused` or `read`).
- `SAFEOPS_FS_GUARD_HANDOFF`: a plain file two consecutive probes use to pass one path along.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from offline_fs_guard import claim_synthetic_state, observe_refusals

PROBE = os.environ.get("SAFEOPS_FS_GUARD_PROBE")
AT = os.environ.get("SAFEOPS_FS_GUARD_PROBE_AT", "call")
RESULT = os.environ.get("SAFEOPS_FS_GUARD_RESULT")
HANDOFF = os.environ.get("SAFEOPS_FS_GUARD_HANDOFF")


def _attempt() -> None:
    outcome = "read"
    try:
        with open(PROBE) as f:
            f.read()
    except PermissionError:
        outcome = "refused"  # swallowed, exactly as a reader that degrades to "unavailable"
    if RESULT:
        with open(RESULT, "a") as f:
            f.write(f"{AT}:{outcome}\n")


if PROBE and AT == "collect":
    _attempt()


@pytest.fixture
def _setup_attempt():
    if PROBE and AT == "setup":
        _attempt()


def test_probe_swallowed_attempt(_setup_attempt) -> None:
    if PROBE and AT == "call":
        _attempt()


def test_probe_claim_and_hand_off(tmp_path) -> None:
    state = claim_synthetic_state(tmp_path / ".safeops", owner=tmp_path)
    target = state / "handoff.token.json"
    target.write_text('{"synthetic": true}')
    assert target.read_text() == '{"synthetic": true}'  # allowed while this test owns it
    Path(HANDOFF).write_text(str(target))


def test_probe_handed_off_path_is_refused() -> None:
    target = Path(HANDOFF).read_text()
    with observe_refusals() as seen, pytest.raises(PermissionError):
        open(target).read()
    assert len(seen.refusals) == 1  # the earlier test's claim expired at its teardown
