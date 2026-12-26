"""PERF-N1 boundaries (the owner's additive PERF-N1 instruction; it does not amend Decision 0047):
the optimization is confined to phase_a.py, plus tests and mutation-table entries; phase_a.py is
the M14B-4a-2 closure's text (c1d678c) with exactly the PERF-N1 edits (tests/perfn1_pin.py);
B1 (state.py, manifest.py), B2, every reviewed campaign service, the runner, replay, the record
family, configuration and every Gate-v1 dependency are unchanged; the one memo reads nothing
and compares the complete bytes; the frozen classifier's treatment of the change."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import m14b4b_pin
import perfn1_pin
import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO = Path(__file__).resolve().parent.parent
BASELINE = "c1d678cc121053d7a43fd4434644a4a92809038f"  # M14B-4a-2 closed
PERFN1_TESTS = (
    "tests/perfn1_pin.py",
    "tests/test_perfn1_phase_a_manifest.py",
    "tests/test_perfn1_scope.py",
)
# Decision 0050 (the M14B owner-ruling compilation; it does not amend Decision 0047), by exact path.
DECISION_0050 = "docs/decisions/0050-m14b-owner-rulings.md"
CHANGED_EXISTING = (
    "scripts/mutants.toml",
    "tests/test_m14b3b2a_scope.py",
    "tests/test_m14b3b2b1_scope.py",
    "tests/test_m14b3b2b2_scope.py",
    "tests/test_m14b4a2_scope.py",
)


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO, capture_output=True, text=True, timeout=60, check=False
    )


def test_only_phase_a_tests_and_the_mutation_table_change_since_c1d678c() -> None:
    proc = _git("diff", "--name-only", BASELINE)
    if proc.returncode != 0:
        pytest.skip("the M14B-4a-2 closure commit is not available here")
    untracked = _git("ls-files", "--others", "--exclude-standard").stdout.split()
    # M14B-4b, after PERF-N1: exactly its paths (tests/m14b4b_pin.py), phase_a.py not among them.
    assert perfn1_pin.PHASE_A not in m14b4b_pin.PATHS
    assert sorted(set(proc.stdout.split()) | set(untracked)) == sorted(
        {perfn1_pin.PHASE_A, *CHANGED_EXISTING, *PERFN1_TESTS, *m14b4b_pin.PATHS, DECISION_0050}
    )


def test_phase_a_is_the_c1d678c_text_with_exactly_the_perfn1_edits() -> None:
    perfn1_pin.check(REPO, BASELINE)


# --- structural pins (no git: they hold on a shallow checkout too) --------------------------------


def _phase_a() -> ast.Module:
    return ast.parse((REPO / perfn1_pin.PHASE_A).read_text())


def _method(name: str) -> ast.FunctionDef:
    (cls,) = [
        n for n in _phase_a().body if isinstance(n, ast.ClassDef) and n.name == "PhaseACampaign"
    ]
    (fn,) = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == name]
    return fn


def test_parse_manifest_is_called_only_inside_events() -> None:
    callers = set()
    for cls in [n for n in _phase_a().body if isinstance(n, ast.ClassDef)]:
        for fn in [n for n in cls.body if isinstance(n, ast.FunctionDef)]:
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and ast.unparse(node.func) == "parse_manifest":
                    callers.add(fn.name)
    module_calls = [
        n
        for top in _phase_a().body
        if not isinstance(top, ast.ClassDef)
        for n in ast.walk(top)
        if isinstance(n, ast.Call) and ast.unparse(n.func) == "parse_manifest"
    ]
    assert callers == {"_events"} and module_calls == []


def test_events_reads_nothing_and_compares_the_complete_bytes() -> None:
    source = ast.unparse(_method("_events"))
    assert "memo[0] == raw" in source and "type(raw) is bytes" in source
    for forbidden in ("read_bytes", "_raw(", "open(", "hash(", "len(", " is raw", "sha256"):
        assert forbidden not in source, forbidden


def test_the_memo_is_written_only_in_init_and_events() -> None:
    writers = set()
    (cls,) = [
        n for n in _phase_a().body if isinstance(n, ast.ClassDef) and n.name == "PhaseACampaign"
    ]
    for fn in [n for n in cls.body if isinstance(n, ast.FunctionDef)]:
        for node in ast.walk(fn):
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target]
                if isinstance(node, ast.AnnAssign)
                else []
            )
            if any(ast.unparse(t) == "self._parsed" for t in targets):
                writers.add(fn.name)
    assert writers == {"__init__", "_events"}


def test_every_manifest_read_and_check_call_site_is_kept() -> None:
    """The optimization removes parses only: every disk read of the manifest (`_raw()`), every
    qualification-authority read and every protected checker is still called where it was."""
    text = (REPO / perfn1_pin.PHASE_A).read_text()
    for call, count in (
        ("self._raw()", 2),
        ("q.require_qualification_success(", 1),
        ("unrecorded_quarantines(self.campaign_dir, raw)", 4),
        ("rb.check_bindings(rb.read_bindings(self.campaign_dir), raw)", 2),
        ("rb.record_stops(", 3),
        ("admit(", 1),
        ("reconstruct(", 4),
        ("self._events(", 8),
    ):
        assert text.count(call) == count, (call, text.count(call))


# --- the frozen classifier ------------------------------------------------------------------------


def test_the_phase_a_change_invalidates_c1_to_c4_as_campaign_core() -> None:
    """Honest classification: the frozen 0033 §20.3 classifier treats a phase_a.py change as the
    shared campaign evidence core (every family), as it does every campaign-module change."""
    reasons = V.classify(V.FileChange(perfn1_pin.PHASE_A, "x = 1\n", "x = 2\n"))
    assert reasons and all(r.families == frozenset(FAMILY_ORDER) for r in reasons), reasons


@pytest.mark.parametrize("path", PERFN1_TESTS)
def test_every_new_test_path_is_classified_on_purpose(path) -> None:
    (reason,) = V.classify(V.FileChange(path, None, "x = 1\n"))
    assert reason.families == frozenset()
