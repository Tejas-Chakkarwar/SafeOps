"""PERF-N1: the semantics-preserving optimization of the repeated manifest parsing in Phase-A
orchestration (the owner's additive PERF-N1 instruction; it does not amend Decision 0047).

`PhaseACampaign._events(raw)` is B1's strict `parse_manifest(raw)`, parsed at most once per
distinct manifest content: one memoized result, reused only for bytes equal, compared in full, to
the bytes that produced it. These tests prove that

- a reuse happens only for byte-identical content, so changed content (an append, another
  process's write, a torn or edited manifest, a new operation's re-read) is always parsed afresh;
- a refusal is never memoized and raises exactly as parse_manifest does;
- the shared events are never mutated by anything that consumes them;
- each attempt step now parses each distinct manifest content once (the reduction itself);
- every observable outcome (manifest bytes, retained files, reports, refusals, the checkpoint
  order and crash recovery) is identical to the same scenario with the memo disabled, i.e. with
  parse_manifest called at every former call site exactly as before PERF-N1.

Offline: the B3b-2a fabricated campaign (tests/m14b3b2a_fakes.py). No provider, cluster, Docker
or sleep."""

from __future__ import annotations

import copy
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from m14b2_fakes import stamp
from m14b3a_fakes import offline_reader
from m14b3b2a_fakes import PFlow

from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import quarantine as qu
from safeops.experiment.campaign.manifest import (
    ManifestError,
    ReviewDisposition,
    UnitDisposition,
    parse_manifest,
    serialize_event,
)

R = ReviewDisposition.RESUME
AGAIN = UnitDisposition.REATTEMPT_SAME_UNIT


class Crash(BaseException):
    """A simulated process death at a named point."""


class Parses:
    """Records every parse_manifest call phase_a.py makes (its only parse call is in `_events`)."""

    def __init__(self, monkeypatch) -> None:
        self.calls: list[bytes] = []
        self.results: list[tuple[tuple, tuple]] = []  # (the events object, a deep snapshot)

        def counting(raw):
            self.calls.append(raw)
            events = parse_manifest(raw)
            self.results.append((events, copy.deepcopy(events)))
            return events

        monkeypatch.setattr(pa, "parse_manifest", counting)


def memo_off(monkeypatch) -> None:
    """The pre-PERF-N1 behaviour: a fresh parse_manifest at every call site."""
    monkeypatch.setattr(pa.PhaseACampaign, "_events", lambda self, raw: pa.parse_manifest(raw))


@pytest.fixture
def flow(tmp_path, monkeypatch) -> PFlow:
    offline_reader(monkeypatch)
    return PFlow(tmp_path)


# --- the memo: content identity only ------------------------------------------------------------


def test_events_reuses_only_byte_identical_content(flow, monkeypatch) -> None:
    parses = Parses(monkeypatch)
    raw = flow.raw()
    first = flow.svc._events(raw)
    copy_of_raw = bytes(bytearray(raw))  # equal content, a different object
    assert copy_of_raw is not raw
    assert flow.svc._events(copy_of_raw) is first
    assert flow.svc._events(raw) is first
    assert len(parses.calls) == 1
    assert first == parse_manifest(raw)


def test_changed_content_is_always_parsed_afresh(flow, monkeypatch) -> None:
    flow.plan("complete")
    with monkeypatch.context() as m:  # build a longer manifest without exercising the memo
        memo_off(m)
        flow.svc.step()
    svc = flow.service()
    parses = Parses(monkeypatch)
    raw = flow.raw()
    svc._events(raw)
    lines = raw.splitlines(keepends=True)
    prefix = b"".join(lines[:-1])  # different (shorter) valid content
    assert svc._events(prefix) == parse_manifest(prefix)
    assert len(svc._events(prefix)) == len(lines) - 1
    assert svc._events(raw) == parse_manifest(raw)  # back to the longer content: parsed again
    assert parses.calls == [raw, prefix, raw]


def test_same_length_different_content_is_parsed_afresh(flow, monkeypatch) -> None:
    """Content, not length or position, decides a reuse: one changed byte is a fresh parse."""
    parses = Parses(monkeypatch)
    raw = flow.raw()
    old_at = b'"at":"2027-01-10T00:00:00Z"'
    assert raw.count(old_at) == 1
    edited = raw.replace(old_at, b'"at":"2027-01-10T00:00:01Z"')
    assert len(edited) == len(raw) and edited != raw
    first = flow.svc._events(raw)
    second = flow.svc._events(edited)
    assert second == parse_manifest(edited) and second != first
    assert second[0]["at"] == "2027-01-10T00:00:01Z"
    assert parses.calls == [raw, edited]


def test_an_append_is_never_answered_from_the_memo(flow, monkeypatch) -> None:
    parses = Parses(monkeypatch)
    flow.plan("complete")
    flow.svc.step()
    raw = flow.raw()
    assert flow.svc._events(raw) == parse_manifest(raw)
    # each distinct content was parsed exactly once and every append produced new content
    assert len(set(parses.calls)) == len(parses.calls)
    assert all(b.startswith(a) and len(b) > len(a) for a, b in pairwise(parses.calls))


def test_a_refusal_is_never_memoized_and_raises_every_time(flow, monkeypatch) -> None:
    parses = Parses(monkeypatch)
    raw = flow.raw()
    good = flow.svc._events(raw)
    torn = raw + b'{"format"'
    for _ in range(2):
        with pytest.raises(ManifestError, match="incomplete"):
            flow.svc._events(torn)
    with pytest.raises(ManifestError, match="empty"):
        flow.svc._events(b"")
    assert flow.svc._parsed == (raw, good)  # the valid memo is untouched by any refusal
    assert flow.svc._events(raw) is good
    assert parses.calls == [raw, torn, torn, b""]


def test_a_non_bytes_argument_is_never_a_memo_hit(flow) -> None:
    raw = flow.raw()
    flow.svc._events(raw)
    for other in (bytearray(raw), memoryview(raw), raw.decode("utf-8")):
        with pytest.raises(ManifestError, match="must be bytes"):
            flow.svc._events(other)


def test_the_memo_is_per_instance_and_starts_empty(flow) -> None:
    assert flow.svc._parsed is None
    flow.svc._events(flow.raw())
    assert flow.service()._parsed is None  # a new process (or instance) memoizes nothing


def test_events_reads_nothing_from_disk(flow, monkeypatch) -> None:
    raw = flow.raw()
    flow.svc._events(raw)

    def no_read(*a, **k):
        raise AssertionError("the memo read the disk")

    monkeypatch.setattr(Path, "read_bytes", no_read)
    assert flow.svc._events(raw) == parse_manifest(raw)
    assert flow.svc._events(raw[: raw.index(b"\n") + 1]) is not None  # a fresh parse: still no read


# --- no stale state across operations, instances, processes or concurrent changes ----------------


def test_another_writer_between_operations_is_seen(flow, monkeypatch) -> None:
    """Two services over one campaign (as two processes, one after the other under the lock):
    each operation re-reads the manifest, so an instance whose memo holds older content never
    acts on it."""
    other = flow.service()
    flow.plan("complete", "complete", "complete")
    flow.svc.step()
    stale = flow.svc._parsed[0]
    other.step()
    assert flow.raw() != stale and flow.raw().startswith(stale)
    flow.svc.step()
    positions = [e["position"] for e in flow.events() if e["kind"] == "attempt_reserved"]
    assert positions == [0, 1, 2]
    assert flow.svc._parsed[0] == flow.raw()


def test_status_after_another_writer_reports_the_new_content(flow) -> None:
    flow.plan("complete", "complete")
    before = flow.svc.status()
    flow.service().step()
    after = flow.svc.status()
    assert before["next_position"] == 0 and after["next_position"] == 1


def test_memoized_events_are_never_mutated_by_their_consumers(flow, monkeypatch) -> None:
    parses = Parses(monkeypatch)
    flow.plan("complete", "provider", "dirty", "post_agent_no_record")
    flow.svc.step()
    flow.svc.step()
    rid = [e for e in flow.events() if e["kind"] == "attempt_outcome"][-1]["reservation_id"]
    reconcile(flow, rid)
    flow.svc.step()
    flow.svc.step()
    review(flow, R, UnitDisposition.LEAVE_MISSING)
    flow.svc.status()
    assert parses.results
    for events, snapshot in parses.results:
        assert events == snapshot
    raw, events = flow.svc._parsed
    assert events == parse_manifest(raw)
    assert b"".join(serialize_event(e) for e in events) == raw


# --- the reduction --------------------------------------------------------------------------------


def _parses_per_step(flow, monkeypatch, steps: int, *, distinct: bool = True) -> list[int]:
    parses = Parses(monkeypatch)
    flow.plan(*["complete"] * steps)
    counts = []
    for _ in range(steps):
        n = len(parses.calls)
        flow.svc.step()
        counts.append(len(parses.calls) - n)
    if distinct:
        for a, b in pairwise(parses.calls):
            assert a != b  # never the same content parsed twice in a row
    return counts


def test_each_attempt_step_parses_each_distinct_manifest_content_once(flow, monkeypatch) -> None:
    """Measured (PERF-N1 evidence s01/s03): before, 16 phase_a.py parses per attempt step; now one
    per distinct manifest content: 5 in the first step (the opened manifest, then four appended or
    re-read contents) and 4 in each later step (its starting content is the previous step's
    last, already parsed)."""
    assert _parses_per_step(flow, monkeypatch, 4) == [5, 4, 4, 4]


def test_without_the_memo_the_same_steps_parse_sixteen_times_each(flow, monkeypatch) -> None:
    memo_off(monkeypatch)
    assert _parses_per_step(flow, monkeypatch, 4, distinct=False) == [16, 16, 16, 16]


# --- differential: identical observable behaviour with and without the memo -----------------------


def review(flow, disposition=R, unit=None, note="offline review"):
    stop = [e for e in flow.events() if e["kind"] == "campaign_stopped"][-1]
    return flow.svc.review(
        stop_seq=stop["seq"], disposition=disposition, unit_disposition=unit, note=note
    )


def reconcile(flow, rid: str, amount: str = "0.01") -> None:
    flow.svc.reconcile(
        rc.Reconciliation(
            attempt_id=rid,
            role=rc.ReconciliationRole.PHASE_A,
            result=rc.ReconciliationResult.RECONCILED,
            amount_usd=amount,
            source_category="billing_record",
            reference="provider console usage page",
            recorded_at=stamp(flow.wall()),
        )
    )


def _last_outcome(flow) -> str:
    return [e for e in flow.events() if e["kind"] == "attempt_outcome"][-1]["reservation_id"]


def _restart(flow) -> None:
    flow.checkpoint = lambda name: None
    flow.svc = flow.service()


def _crash_then_restart(point: str):
    def scenario(flow, trace):
        flow.plan("dirty" if point.startswith("quarantine") else "complete", "complete")

        def checkpoint(name: str) -> None:
            trace.append(("checkpoint", name))
            if name == point:
                raise Crash(name)

        flow.checkpoint = checkpoint
        with pytest.raises(Crash):
            flow.svc.step()
        _restart(flow)
        trace.append(("recover", flow.svc.recover().next().action.value))
        trace.append(("step", flow.svc.step()))

    return scenario


def _success(flow, trace):
    flow.plan("complete", "complete", "complete")
    for _ in range(3):
        trace.append(("step", flow.svc.step()))
    trace.append(("status", flow.svc.status()))


def _refusal_then_review(flow, trace):
    flow.evidence_override["source"] = {"commit": "b" * 40, "tree_clean": True}
    trace.append(("step", flow.svc.step()))
    trace.append(("step", flow.svc.step()))  # the STOP awaits review: nothing is launched
    del flow.evidence_override["source"]
    trace.append(("review", review(flow, R).next()))
    flow.plan("complete")
    trace.append(("step", flow.svc.step()))


def _provider_then_reconcile(flow, trace):
    flow.plan("provider", "complete")
    trace.append(("step", flow.svc.step()))
    reconcile(flow, _last_outcome(flow), "0.01")
    trace.append(("step", flow.svc.step()))


def _no_record_review_reattempt(flow, trace):
    flow.plan("post_agent_no_record", "complete")
    trace.append(("run", flow.svc.run()))
    reconcile(flow, _last_outcome(flow), "0.02")
    trace.append(("review", review(flow, R, AGAIN).next()))
    trace.append(("step", flow.svc.step()))


def _dirty_quarantine(flow, trace):
    flow.plan("dirty", "complete")
    trace.append(("step", flow.svc.step()))
    trace.append(("step", flow.svc.step()))


def _failed_quarantine(flow, trace):
    flow.plan("dirty")
    flow.fail_physical = True
    trace.append(("run", flow.svc.run()))


def _torn_manifest(flow, trace):
    flow.plan("complete", "complete")
    trace.append(("step", flow.svc.step()))
    with flow.w.manifest.open("ab") as fh:
        fh.write(b'{"format":"torn')
    for op in (flow.svc.step, flow.svc.status, flow.svc.recover):
        with pytest.raises(Exception) as exc:
            op()
        trace.append(("refused", type(exc.value).__name__, str(exc.value)))


def _changed_during_the_operation(flow, trace):
    """Another writer replaces the manifest's bytes while an operation holds its read: B1's
    publish refuses the append (the bytes on disk are not the bytes it extends)."""
    flow.plan("complete", "complete")
    trace.append(("step", flow.svc.step()))
    original = flow.raw()

    def checkpoint(name: str) -> None:
        trace.append(("checkpoint", name))
        if name == "reserved":
            flow.w.manifest.write_bytes(original)  # rolled back under the operation

    flow.checkpoint = checkpoint
    with pytest.raises(Exception) as exc:
        flow.svc.step()
    trace.append(("refused", type(exc.value).__name__, str(exc.value)))
    _restart(flow)
    trace.append(("step", flow.svc.step()))


SCENARIOS = {
    "success": _success,
    "refusal_then_review": _refusal_then_review,
    "provider_then_reconcile": _provider_then_reconcile,
    "no_record_review_reattempt": _no_record_review_reattempt,
    "dirty_quarantine": _dirty_quarantine,
    "failed_quarantine": _failed_quarantine,
    "torn_manifest": _torn_manifest,
    "changed_during_the_operation": _changed_during_the_operation,
    **{
        f"crash_at_{p}": _crash_then_restart(p)
        for p in (
            "reserved",
            "admitted",
            "started",
            "executed",
            "outcome",
            "accounted",
            "quarantine_reverified",
            "quarantine_recorded",
        )
    },
}


def _observe(flow: PFlow, root: Path, trace: list) -> dict:
    """Everything observable, with this world's directory replaced by a placeholder."""
    token = str(root).encode()
    files = {}
    for path in sorted(flow.w.campaign.rglob("*")):
        if path.is_file():
            files[str(path.relative_to(flow.w.campaign))] = hashlib.sha256(
                path.read_bytes().replace(token, b"<ROOT>")
            ).hexdigest()
    return {
        "manifest": flow.raw(),
        "files": files,
        "trace": repr(trace).replace(str(root), "<ROOT>"),
        "rebuilds": flow.rebuilds,
        "cluster": flow.cluster,
    }


def _deterministic_runners(flow: PFlow) -> None:
    """Both worlds of a comparison see the same record timestamps: the production runner's wall
    clock and its writer's finalization clock (the only real-time reads in a fabricated attempt)
    tick from one fixed instant. Test harness only; nothing the orchestration decides changes."""
    ticks = iter(range(10**6))

    def wall() -> datetime:
        return datetime(2027, 1, 10, 6, 0, tzinfo=UTC) + timedelta(seconds=next(ticks))

    real_factory = flow.runner_factory

    def factory(wiring):
        runner = real_factory(wiring)
        if hasattr(runner, "_wall_clock"):
            runner._wall_clock = wall
        if hasattr(getattr(runner, "records", None), "_clock"):
            runner.records._clock = wall
        return runner

    flow.runner_factory = factory
    flow.svc = flow.service()


def _deterministic_seams(m) -> None:
    """Both worlds draw the runner-quarantine seam's rebuild ids (uuid4 by default) and the fake
    environment's quarantine-marker timestamp (time_ns in tests/m14b3b2a_fakes.py) from
    counters, so the durable quarantine binding's bytes (which carry the marker's digest) are
    comparable. Test harness only."""
    import json

    import m14b3b2a_fakes

    ids = iter(range(1, 10**6))
    m.setattr(
        qu, "uuid", SimpleNamespace(uuid4=lambda: uuid.UUID(int=70_000 + next(ids), version=4))
    )
    since = iter(range(1, 10**6))

    def write_marker(marker: Path, reason: str) -> None:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"since": f"t{next(since)}", "reason": reason[:2000]}))

    m.setattr(m14b3b2a_fakes, "write_marker", write_marker)


def _run(name: str, root: Path, monkeypatch, *, memo: bool) -> dict:
    root.mkdir()
    with monkeypatch.context() as m:
        if not memo:
            memo_off(m)
        _deterministic_seams(m)
        flow = PFlow(root)
        _deterministic_runners(flow)
        trace: list = []
        SCENARIOS[name](flow, trace)
        return _observe(flow, root, trace)


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_every_outcome_is_identical_with_and_without_the_memo(name, tmp_path, monkeypatch) -> None:
    offline_reader(monkeypatch)
    with_memo = _run(name, tmp_path / "memo", monkeypatch, memo=True)
    without = _run(name, tmp_path / "plain", monkeypatch, memo=False)
    assert with_memo == without
    assert with_memo["manifest"]  # the scenario really ran
