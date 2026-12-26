"""The PERF-N1 change to phase_a.py, as data: the owner's additive PERF-N1 instruction authorizes
a semantics-preserving optimization of the repeated manifest parsing in Phase-A orchestration,
limited to phase_a.py. Every scope test that pinned phase_a.py byte-identical to an earlier
closure now pins it to that closure's text with exactly these edits applied, so any other change
to phase_a.py still fails those tests. Test-only data; nothing in safeops/ imports it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

PHASE_A = "safeops/experiment/campaign/execution/phase_a.py"

_EVENTS = '''
    def _events(self, raw: bytes) -> tuple[dict, ...]:
        """B1's strict `parse_manifest(raw)`, parsed at most once per distinct manifest content
        (PERF-N1, a semantics-preserving optimization). The one memoized result is reused only for
        bytes equal, compared in full, to the bytes that produced it: parse_manifest is a pure
        function of its bytes, so a reuse is exactly the value a fresh parse returns. An append
        always extends the bytes, and every read, re-read, recovery, operation and lock boundary
        still obtains its bytes as before, so changed content is always parsed afresh. Nothing is
        read from disk here; a refusal (or a non-bytes argument) is never memoized and raises
        exactly as parse_manifest does."""
        memo = self._parsed
        if memo is not None and type(raw) is bytes and memo[0] == raw:
            return memo[1]
        events = parse_manifest(raw)
        self._parsed = (raw, events)
        return events
'''

# (old text, new text, occurrences of old in the pre-PERF-N1 file), applied in order.
EDITS: tuple[tuple[str, str, int], ...] = (
    (
        "        self.refusal_detail: str | None = None  # why the last step ended"
        " WORKER_QUARANTINED\n",
        "        self.refusal_detail: str | None = None  # why the last step ended"
        " WORKER_QUARANTINED\n"
        "        self._parsed: tuple[bytes, tuple[dict, ...]] | None = None"
        "  # PERF-N1: see _events\n",
        1,
    ),
    (
        "        return path.read_bytes()\n\n    def trusted_run_ids",
        "        return path.read_bytes()\n" + _EVENTS + "\n    def trusted_run_ids",
        1,
    ),
    (
        "        events = parse_manifest(raw)\n        anchor = events[0]",
        "        events = self._events(raw)\n        anchor = events[0]",
        1,
    ),
    (
        "reconstruct(parse_manifest(raw), qualification_run_ids=trusted)",
        "reconstruct(self._events(raw), qualification_run_ids=trusted)",
        4,
    ),
    ("len(parse_manifest(raw))", "len(self._events(raw))", 1),
    ("for e in parse_manifest(self._raw()):", "for e in self._events(self._raw()):", 1),
    (
        "own_record(parse_manifest(raw), rb.read_bindings",
        "own_record(self._events(raw), rb.read_bindings",
        1,
    ),
)


def apply(text: str) -> str:
    """The pre-PERF-N1 phase_a.py text -> exactly the PERF-N1 text (each edit's old text must
    occur exactly as often as recorded)."""
    for old, new, count in EDITS:
        assert text.count(old) == count, (old, text.count(old))
        text = text.replace(old, new)
    return text


def check(repo: Path, baseline: str) -> None:
    """phase_a.py in `repo` is exactly `baseline`'s phase_a.py with the PERF-N1 edits applied
    (skipped, as every scope pin is, where the baseline commit is not available: a shallow
    checkout)."""
    proc = subprocess.run(
        ["git", "show", f"{baseline}:{PHASE_A}"],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip(f"the baseline commit {baseline[:7]} is not available here")
    assert (repo / PHASE_A).read_text() == apply(proc.stdout)
