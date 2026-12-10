"""M14B-1: the append-only campaign manifest (decision 0047 §7.1). Canonical JSONL, the strict
event schema, and prefix-checked atomic republication. Temporary paths only; offline."""

from __future__ import annotations

import json
import os

import pytest

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.manifest import EventKind, ManifestError
from tests.m14b1_fakes import Log


def _write(log: Log, tmp_path):
    """Publish `log` event by event through the real append path."""
    path = tmp_path / "manifest.jsonl"
    old = None
    for i in range(len(log.events)):
        old = st.append(path, old, log.events[i], qualification_run_ids=frozenset())
    return path, old


def _log() -> Log:
    log = Log()
    log.attempt("complete")
    rid = log.reserve()
    log.admit(rid)
    return log


# --- parsing -----------------------------------------------------------------------------------


def test_the_built_log_round_trips_byte_for_byte() -> None:
    log = _log()
    raw = log.raw()
    assert mf.parse_manifest(raw) == tuple(log.events)
    assert b"".join(mf.serialize_event(e) for e in mf.parse_manifest(raw)) == raw


@pytest.mark.parametrize(
    "mangle",
    [
        lambda raw: raw[:-1],  # torn last line
        lambda raw: raw[: len(raw) // 2],  # truncated
        lambda raw: b"",  # empty
        lambda raw: raw + b"\n",  # an empty line
        lambda raw: raw.replace(b'"seq":1,', b'"seq": 1,', 1),  # not canonical
        lambda raw: raw.replace(b'{"at"', b'{ "at"', 1),  # not canonical
        lambda raw: raw.replace(b'"seq":1', b'"seq":7', 1),  # wrong seq
        lambda raw: raw.replace(b"attempt_started", b"attempt_begun", 1),  # unknown kind
        lambda raw: raw.replace(b'"format_version":1', b'"format_version":2', 1),  # version
        lambda raw: raw.replace(b"\n", b"\n\xff", 1),  # not UTF-8
        lambda raw: raw.replace(b'"kind"', b'"kind":"x","kind"', 1),  # a repeated key
        lambda raw: raw.replace(b'"seq":0', b'"seq":NaN', 1),  # a JSON constant
    ],
)
def test_corrupt_manifests_are_refused(mangle) -> None:
    with pytest.raises(ManifestError):
        mf.parse_manifest(mangle(_log().raw()))


@pytest.mark.parametrize("cut", [1, 2, 10])
def test_a_torn_last_line_is_reported_as_torn(cut) -> None:
    with pytest.raises(ManifestError, match="incomplete"):
        mf.parse_manifest(_log().raw()[:-cut])


def test_a_non_bytes_manifest_is_refused() -> None:
    with pytest.raises(ManifestError):
        mf.parse_manifest(_log().raw().decode())


def _event(kind, **fields):
    base = {"format": mf.MANIFEST_FORMAT, "format_version": 1, "seq": 0, "kind": kind.value}
    return {**base, "at": "2027-01-01T00:00:00Z", **fields}


@pytest.mark.parametrize(
    "change",
    [
        {"at": "2027-01-01 00:00:00"},
        {"at": "2027-02-30T00:00:00Z"},
        {"at": "2027-01-01T00:00:00+00:00"},
        {"reservation_id": "not-a-uuid"},
        {"extra": 1},
    ],
)
def test_malformed_common_fields_are_refused(change) -> None:
    e = _event(EventKind.ATTEMPT_STARTED, reservation_id="00000000-0000-4000-8000-000000000001")
    e.update(change)
    with pytest.raises(ManifestError):
        mf.check_event(e, 0)


def _outcome(**change):
    e = _event(
        EventKind.ATTEMPT_OUTCOME,
        reservation_id="00000000-0000-4000-8000-000000000001",
        status="completed",
        record_path="runs/x.json",
        record_sha256="a" * 64,
        discard=None,
        no_record=None,
        reset_verified=True,
        recovered=False,
    )
    e.update(change)
    return e


@pytest.mark.parametrize(
    "change",
    [
        {"status": "excellent"},
        {"record_sha256": None},
        {"record_sha256": "A" * 64},
        {"record_path": None},
        {"record_path": "/abs/x.json"},
        {"record_path": "runs/../x.json"},
        {"discard": {"phase": "pre_agent", "cause": "no_steady_state"}},
        {"reset_verified": None},
        {"reset_verified": 1},
        {"status": "no_record"},
        {"status": "discarded", "discard": None},
        {"status": "discarded", "discard": {"phase": "pre_agent"}},
        {
            "status": "no_record",
            "record_path": None,
            "record_sha256": None,
            "reset_verified": None,
            "no_record": {"reason": "bad_luck", "agent_stage_entered": False},
        },
        {
            "status": "no_record",
            "record_path": None,
            "record_sha256": None,
            "reset_verified": None,
            "no_record": {"reason": "preflight_failure", "agent_stage_entered": 0},
        },
    ],
)
def test_malformed_outcomes_are_refused(change) -> None:
    with pytest.raises(ManifestError):
        mf.check_event(_outcome(**change), 0)


@pytest.mark.parametrize("cost", [None, "-1", "1e-3", "0.1.2", 0.5, "01"])
def test_a_reconciled_attempt_needs_a_plain_decimal_cost(cost) -> None:
    e = _event(
        EventKind.ATTEMPT_ACCOUNTED,
        reservation_id="00000000-0000-4000-8000-000000000001",
        accounting="reconciled",
        cost_usd=cost,
    )
    with pytest.raises(ManifestError):
        mf.check_event(e, 0)


# --- publication: append-only ------------------------------------------------------------------


def test_appends_publish_a_growing_prefix(tmp_path) -> None:
    log = _log()
    path, data = _write(log, tmp_path)
    assert path.read_bytes() == data == log.raw()
    assert [p.name for p in tmp_path.iterdir()] == ["manifest.jsonl"]  # no temporary left


def test_a_first_append_refuses_an_existing_file(tmp_path) -> None:
    path = tmp_path / "manifest.jsonl"
    path.write_bytes(b"x")
    with pytest.raises(ManifestError, match="not the manifest"):
        st.append(path, None, Log().events[0], qualification_run_ids=frozenset())
    assert path.read_bytes() == b"x"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda raw: raw.replace(b"claude-sonnet-5-5", b"claude-sonnet-5-6", 1),  # edited
        lambda raw: raw[:-1],  # truncated prior manifest
        lambda raw: b"".join(reversed(raw.splitlines(keepends=True))),  # reordered
        lambda raw: b"".join(raw.splitlines(keepends=True)[:-1]),  # last event deleted
        lambda raw: raw.replace(b"2027-01-01T00:00:01Z", b"2027-01-01T00:00:09Z", 1),  # edited
    ],
)  # fmt: skip
def test_a_changed_prior_manifest_stops_publication(tmp_path, tamper) -> None:
    log = _log()
    path, data = _write(log, tmp_path)
    tampered = tamper(data)
    assert tampered != data
    path.write_bytes(tampered)
    rid = log.events[-1]["reservation_id"]
    log.start(rid)
    with pytest.raises(ManifestError):
        st.append(path, data, log.events[-1], qualification_run_ids=frozenset())
    assert path.read_bytes() == tampered  # nothing written
    assert sorted(p.name for p in tmp_path.iterdir()) == ["manifest.jsonl"]


def test_publish_refuses_new_bytes_that_do_not_extend_the_old(tmp_path) -> None:
    log = _log()
    path, data = _write(log, tmp_path)
    for new in (data, data[:-5], b"x" + data, data.replace(b'"seq":2', b'"seq":3') + b"x"):
        with pytest.raises(ManifestError, match="prefix"):
            mf.publish(path, data, new, lambda raw: None)
    assert path.read_bytes() == data


def test_publish_refuses_an_extension_that_does_not_reconstruct(tmp_path) -> None:
    log = _log()
    path, data = _write(log, tmp_path)
    rid = log.events[-1]["reservation_id"]
    log.complete(rid)  # an outcome before attempt_started
    with pytest.raises(ManifestError):
        st.append(path, data, log.events[-1], qualification_run_ids=frozenset())
    assert path.read_bytes() == data


def test_a_change_during_the_append_is_detected_before_the_rename(tmp_path, monkeypatch) -> None:
    log = _log()
    path, data = _write(log, tmp_path)
    real = os.fsync

    def interfere(fd):
        real(fd)
        path.write_bytes(data + b"interloper")

    monkeypatch.setattr(mf.os, "fsync", interfere)
    log.start(log.events[-1]["reservation_id"])
    with pytest.raises(ManifestError, match="changed during"):
        st.append(path, data, log.events[-1], qualification_run_ids=frozenset())
    assert path.read_bytes() == data + b"interloper"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["manifest.jsonl"]


def test_a_failed_directory_sync_is_reported_as_uncertain_durability(tmp_path, monkeypatch) -> None:
    log = _log()
    path, data = _write(log, tmp_path)

    def fail(directory):
        raise OSError("disk says no")

    monkeypatch.setattr(mf, "_sync_directory", fail)
    log.start(log.events[-1]["reservation_id"])
    with pytest.raises(mf.ManifestDurabilityUncertain):
        st.append(path, data, log.events[-1], qualification_run_ids=frozenset())
    assert path.read_bytes() == data + mf.serialize_event(log.events[-1])  # published


def test_the_directory_is_synced_after_the_rename(tmp_path, monkeypatch) -> None:
    log = _log()
    calls = []
    real = mf._sync_directory
    monkeypatch.setattr(mf, "_sync_directory", lambda d: (calls.append(d), real(d)))
    _write(log, tmp_path)
    assert calls == [tmp_path] * len(log.events)


def test_events_are_json_lines_with_sorted_keys() -> None:
    for line in _log().raw().splitlines():
        obj = json.loads(line)
        assert list(obj) == sorted(obj)


def _stopped(**change):
    e = _event(
        EventKind.CAMPAIGN_STOPPED,
        reasons=["post_agent_unretryable"],
        trigger_seq=0,
        role="phase_a",
        position=0,
        detail="d",
    )
    e.update(change, seq=5)
    return e


@pytest.mark.parametrize(
    "change",
    [
        {"reasons": []},
        {"reasons": "post_agent_unretryable"},
        {"reasons": ["bad_luck"]},
        {"reasons": ["stub_abort", "post_agent_unretryable"]},  # not in the frozen order
        {"reasons": ["stub_abort", "stub_abort"]},
        {"trigger_seq": 5},  # itself
        {"trigger_seq": 6},  # the future
        {"trigger_seq": -1},
        {"role": None},
        {"position": None},
        {"role": "pilot"},
        {"detail": ""},
        {"reason": "stub_abort"},  # the old single-reason field
    ],
)
def test_malformed_stops_are_refused(change) -> None:
    mf.check_event(_stopped(), 5)  # the unchanged event is well formed
    with pytest.raises(ManifestError):
        mf.check_event(_stopped(**change), 5)


@pytest.mark.parametrize(
    "change",
    [{"basis": "caller_requested"}, {"basis": None}, {"termination_review_seq": "3"},
     {"phase_a_unresolved": [3, 2]}, {"phase_a_missing": []}],
)  # fmt: skip
def test_malformed_closes_are_refused(change) -> None:
    e = _event(
        EventKind.CAMPAIGN_CLOSED,
        basis="normal_completion",
        termination_review_seq=None,
        phase_a_canonical=250,
        phase_a_terminally_missing=[],
        phase_a_unresolved=[],
        do_nothing_canonical=50,
        do_nothing_terminally_missing=[],
        do_nothing_unresolved=[],
    )
    mf.check_event(e, 0)
    e.update(change)
    with pytest.raises(ManifestError):
        mf.check_event(e, 0)
