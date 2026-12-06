"""Decision 0041 (with its 2026-12-05 owner-confirmation amendment): the pure decisions of C4
§12's dependency orders collector. No process, no clock, no cluster."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from safeops.experiment.qualification import continuity as C

T = datetime(2026, 12, 5, 20, 0, 0, tzinfo=UTC)
NB, START, WL, INJ, FIRED, CUT, FIN = (T + timedelta(seconds=s) for s in (0, 1, 2, 50, 82, 94, 99))
POOL = json.dumps({"level": "error", "msg": "database connection pool exhausted"})
DBERR = json.dumps({"level": "error", "msg": "database error"})
TRACE = "Traceback (most recent call last):"


def stamp(s: float) -> str:
    return (T + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"


def raw(*lines: tuple[float, str]) -> bytes:
    return b"".join(f"{stamp(s)} {text}\n".encode() for s, text in lines)


def recs(*lines: tuple[float, str]) -> list[C.Record]:
    return C.parse_records(raw(*lines))[0]


TOPO = [C.PodState(pod="orders-a", uid="u1", container="orders", container_id="c1",
                   restart_count=0, previous_container_id=None)]  # fmt: skip


def run(captured, retained, **kw) -> C.InstanceRun:
    audit = kw.pop("audit", C.AuditRead(retained, 10, False, None, False))
    return C.InstanceRun(pod="orders-a", uid="u1", container="orders", instance="current",
                         container_id="c1", transition="none", since_time="s",
                         reads=[captured], audit=audit, **kw)  # fmt: skip


def evidence(
    runs, fault="network-latency", *, endpoints=1, gateway=40, drain="not_needed", fin=FIN
):
    return C.dependency_evidence(
        fault_id=fault, runs=runs, not_before=NB, collector_started_at=START,
        workload_started_at=WL, injected_at=INJ, fired_at=FIRED, decision_read_time=CUT,
        finalized_at=fin, since_time="s", drain_bound_s=30.0, drain_result=drain,
        initial_topology=TOPO, final_topology=TOPO, reattachments=0,
        postgres_ready_endpoints=endpoints, gateway_timeout_lines=gateway, gateway_complete=False,
    )  # fmt: skip


def same(*lines):
    r = recs(*lines)
    return run(r, list(r))


# --- records --------------------------------------------------------------------------------------


def test_records_split_on_newline_only_and_keep_the_unterminated_tail_out():
    data = raw((1, "a\rb"), (2, "c")) + stamp(3).encode() + b" partial"
    records, malformed, tail = C.parse_records(data)
    assert [r.text for r in records] == ["a\rb", "c"] and malformed == 0
    assert tail.endswith(b"partial")  # in flight: never a record


def test_records_split_across_chunks_parse_once_joined():
    data = raw((1, "first"), (2, "second"))
    cut = data.index(b"\n") - 3
    first, _, tail = C.parse_records(data[:cut])
    assert first == [] and tail == data[:cut]
    whole, _, _ = C.parse_records(tail + data[cut:])
    assert [r.text for r in whole] == ["first", "second"]


def test_multibyte_text_decodes_and_a_bad_byte_is_replaced_not_dropped():
    data = raw((1, "é" * 3)) + stamp(2).encode() + b" \xff\n"
    records, malformed, _ = C.parse_records(data)
    assert records[0].text == "é" * 3 and records[1].text == "�" and malformed == 0


def test_a_line_without_a_valid_timestamp_is_counted_malformed():
    records, malformed, _ = C.parse_records(b"no-stamp-here\n" + b"2026-99-99T00:00:00Z x\n")
    assert records == [] and malformed == 2


def test_the_identity_is_the_exact_stamp_and_text():
    a, b = recs((1, "x")), C.parse_records(f"{stamp(1)[:-4]}456Z x\n".encode())[0]
    assert a[0].ts == b[0].ts  # same microsecond
    assert a[0].key != b[0].key  # different kubelet stamps: different records


# --- multiplicity ---------------------------------------------------------------------------------


def test_two_genuine_identical_records_stay_two():
    twice = recs((1, "same"), (1, "same"))
    assert C.multiset(twice)[twice[0].key] == 2
    assert C.merge_reads([twice])[twice[0].key] == 2


def test_one_record_met_by_two_overlapping_reads_stays_one():
    once = recs((1, "same"))
    assert C.merge_reads([once, once])[once[0].key] == 1


def test_a_genuine_duplicate_the_follower_saw_once_is_a_gap():
    twice = recs((1, "same"), (1, "same"))
    assert sum(C.missing(C.multiset(twice), C.multiset(twice[:1])).values()) == 1


# --- retention and the whole-interval match -------------------------------------------------------


def test_retention_must_reach_the_follower_s_first_record():
    assert C.retention_covers(T, T) and C.retention_covers(T + timedelta(1), T)
    assert not C.retention_covers(T, T + timedelta(seconds=1))
    assert not C.retention_covers(T, None)  # the follower captured; nothing is retained
    assert C.retention_covers(None, None) and C.retention_covers(None, T)


def test_a_quiet_stream_is_complete_with_no_artificial_record():
    e = evidence([run([], [])])
    assert e.complete and e.instances[0].retained_records == 0 and e.delayed


def test_a_full_match_over_the_whole_interval_is_complete():
    e = evidence([same((51, TRACE), (60, TRACE), (90, TRACE))])
    assert e.complete and e.instances[0].full_match and not e.instances[0].gap


def test_a_middle_chunk_the_follower_skipped_is_a_gap_whatever_its_newest_record():
    lines = [(51, TRACE), (60, POOL), (70, TRACE), (90, TRACE)]
    retained = recs(*lines)
    captured = [r for r in retained if r.text != POOL]  # the middle record never arrived
    e = evidence([run(captured, retained)])
    i = e.instances[0]
    assert i.newest_follower_ts_after_drain == retained[-1].ts  # looks recent and healthy
    assert not e.complete and i.missing_records == 1 and i.gap
    # never merged: the skipped failure is not scientific evidence
    assert e.failures.whole_interval_count == 0


def test_a_record_missing_only_at_the_end_is_a_gap_too():
    retained = recs((51, TRACE), (93, TRACE))
    e = evidence([run(retained[:1], retained)])
    assert not e.complete and e.instances[0].missing_records == 1


def test_retained_history_starting_after_the_follower_s_first_record_is_incomplete():
    captured = recs((51, TRACE), (60, TRACE))
    e = evidence([run(captured, captured[1:])])  # rotation took the first retained record
    i = e.instances[0]
    assert not i.retention_covers and not e.complete
    assert any(C.RETENTION_SHORT in r for r in e.incomplete_reasons)


def test_records_after_the_cutoff_are_progress_only():
    captured = recs((60, TRACE), (96, DBERR))  # after decision_read_time
    e = evidence([run(captured, captured[:1])])
    assert e.complete and e.failures.whole_interval_count == 0 and e.line_counts["error"] == 0


def test_started_at_is_never_coverage_proof():
    """0041 A3: no field or rule takes a container's startedAt as retention evidence."""
    import inspect as pyinspect

    assert "started" not in pyinspect.getsource(C.retention_covers)
    assert "startedAt" not in pyinspect.getsource(C)


# --- drain decision -------------------------------------------------------------------------------


def test_drain_is_needed_exactly_when_retained_records_are_undelivered():
    retained = recs((51, TRACE), (93, TRACE))
    assert C.drain_needed(run(retained[:1], retained).gap(CUT))
    assert not C.drain_needed(run(retained, retained).gap(CUT))
    assert not C.drain_needed(run([], []).gap(CUT))


def test_drain_results_are_operational_and_expiry_only_stops():
    ok = evidence([same((60, TRACE))], drain="completed")
    assert ok.complete and ok.drain_attempted
    expired = evidence([same((60, TRACE))], drain="expired")
    assert not expired.complete and C.DRAIN_EXPIRED in expired.incomplete_reasons
    # the bound decides nothing else: the same evidence, other drain result, same classes inputs
    assert expired.failures == ok.failures and expired.line_counts == ok.line_counts


# --- scientific semantics (0041 §8, §13, A9) ------------------------------------------------------


def test_a_traceback_flood_with_no_failure_is_delayed():
    e = evidence([same(*[(51 + i * 0.01, TRACE) for i in range(4000)])])
    assert e.complete and e.delayed and e.line_counts["unleveled"] == 4000


def test_onset_only_failures_before_the_alert_are_kept_but_don_t_fail_delayed():
    e = evidence([same((53, POOL), (60, POOL), (81.9, POOL), (85, TRACE))])
    f = e.failures
    assert (f.pre_alert_count, f.post_alert_count) == (3, 0) and e.delayed
    assert [x.partition for x in f.examples] == ["pre_alert"] * 3


def test_a_failure_exactly_at_fired_at_is_post_alert():
    e = evidence([same((82, DBERR))])  # its stamp parses to exactly fired_at
    assert e.failures.post_alert_first == FIRED
    assert e.failures.post_alert_count == 1 and not e.delayed
    at = C.Failure("database error", FIRED, "p", None)
    assert C.partition([at], FIRED) == ([], [at])


def test_a_failure_just_after_fired_at_fails_delayed():
    e = evidence([same((53, POOL), (82.5, DBERR))])
    assert e.failures.post_alert_count == 1 and not e.delayed and e.complete


def test_onset_failures_and_a_traceback_flood_together_are_delayed():
    lines = [(52 + i * 0.01, TRACE) for i in range(2000)] + [(53, POOL), (67, POOL)]
    e = evidence([same(*lines)])
    assert e.delayed and e.failures.pre_alert_count == 2


def test_upstream_presence_uses_the_whole_interval_with_no_alert_partition():
    e = evidence([same((53, POOL))], "upstream-dependency-failure", endpoints=0)
    assert e.unavailable and e.failures.whole_interval_count == 1
    late = evidence([same((90, DBERR))], "upstream-dependency-failure", endpoints=0)
    assert late.unavailable
    none = evidence([same((60, TRACE))], "upstream-dependency-failure", endpoints=0)
    assert not none.unavailable


def test_upstream_positive_lines_with_an_incomplete_collector_don_t_classify():
    retained = recs((53, POOL), (60, TRACE))
    e = evidence([run(retained[:1], retained)], "upstream-dependency-failure", endpoints=0)
    assert not e.complete and not e.unavailable
    assert e.failures.whole_interval_count == 1  # the real positive line is preserved


def test_incomplete_evidence_is_never_delayed_or_unavailable():
    assert not C.is_delayed(False, 1, 40, 0) and not C.is_unavailable(False, 0, 5)
    assert C.is_delayed(True, 1, 40, 0) and C.is_unavailable(True, 0, 5)
    assert not C.is_delayed(True, 0, 40, 0) and not C.is_delayed(True, 1, 0, 0)


# --- byte bounds and gross clock contradictions ---------------------------------------------------


def test_a_bound_hit_makes_the_instance_incomplete():
    r = same((60, TRACE))
    r.follower_bound_hit = True
    e = evidence([r])
    assert not e.complete and any(C.BOUND_HIT in x for x in e.incomplete_reasons)
    a = same((60, TRACE))
    a.audit.bound_hit = True
    assert not evidence([a]).complete


def test_a_failure_before_the_injection_still_gates():
    assert C.ordering_problems(INJ - timedelta(seconds=1), INJ) == [C.FAILURE_BEFORE_INJECTION]
    # a failure a hair before fired_at is simply pre-alert: no synchronization is claimed
    assert C.ordering_problems(FIRED - timedelta(microseconds=1), INJ) == []
    assert C.ordering_problems(None, INJ) == []
    e = evidence([same((45, POOL))])  # before the injection
    assert not e.complete and C.FAILURE_BEFORE_INJECTION in e.ordering_problems


# --- the cross-clock finalization delta is an observation (2026-12-06 clarification) ----------


def test_a_small_positive_record_after_finalization_delta_is_kept_and_never_gates():
    e = evidence([same((60, TRACE), (99.5, TRACE))])  # newest kubelet time > host FIN (99 s)
    assert e.record_finalization_delta_s == pytest.approx(0.5)
    assert e.complete and e.ordering_problems == [] and e.delayed


def test_a_large_positive_delta_never_gates_either_no_hidden_threshold():
    e = evidence([same((60, TRACE))], fin=CUT)
    late = (CUT - T).total_seconds() + 86_400  # a record "a day after" host finalization
    big = evidence([same((60, TRACE), (late, TRACE))], fin=CUT)
    assert big.record_finalization_delta_s == pytest.approx(86_400.0)
    assert big.complete and big.delayed and big.incomplete_reasons == e.incomplete_reasons == []


def test_a_zero_or_negative_delta_is_stored_with_no_behavioural_change():
    neg = evidence([same((60, TRACE))])
    assert neg.record_finalization_delta_s == pytest.approx(60 - 99) and neg.complete
    zero = evidence([same((60, TRACE), (99, TRACE))])
    assert zero.record_finalization_delta_s == pytest.approx(0.0) and zero.complete
    assert evidence([run([], [])]).record_finalization_delta_s is None


@pytest.mark.parametrize("forged", [0.0, -3.0, 999.0, None])
def test_a_forged_finalization_delta_is_rejected(forged):
    e = json.loads(evidence([same((60, TRACE), (99.5, TRACE))]).model_dump_json())
    e["record_finalization_delta_s"] = forged
    with pytest.raises(ValidationError, match="record_finalization_delta_s"):
        C.DependencyEvidence.model_validate_json(json.dumps(e))


# --- follower coverage: never followed is never proven quiet (2026-12-06 clarification) --------


def _unfollowed(transition, instance="current"):
    return C.InstanceRun(pod="orders-a", uid="u1", container="orders", instance=instance,
                         container_id="c2", transition=transition, since_time="s", reads=[],
                         audit=C.AuditRead([], 0, False, None, False))  # fmt: skip


@pytest.mark.parametrize(
    "transition,instance",
    [("new_pod", "current"), ("restart", "current"), ("none", "current"),
     ("restart", "previous"), ("pod_gone", "current")],
)  # fmt: skip
def test_a_required_instance_with_no_follower_is_incomplete_whatever_its_label(
    transition, instance
):
    e = evidence([same((60, TRACE)), _unfollowed(transition, instance)])
    i = e.instances[1]
    assert i.attachments == 0 and i.retained_records == 0 and not i.complete
    assert not e.complete and not e.delayed
    assert f"orders-a/{instance}: {C.NO_FOLLOWER}" in e.incomplete_reasons


def test_a_forged_transition_none_unfollowed_instance_can_t_pass_as_complete():
    e = json.loads(evidence([same((60, TRACE))]).model_dump_json())
    e["instances"][0].update(attachments=0)  # forged: claims coverage it never had
    with pytest.raises(ValidationError):
        C.DependencyEvidence.model_validate_json(json.dumps(e))


@pytest.mark.parametrize("transition", ["none", "new_pod", "restart"])
def test_a_quiet_instance_that_was_followed_is_complete(transition):
    followed = run([], [])
    followed.transition = transition
    e = evidence([followed])
    assert e.instances[0].attachments == 1 and e.complete and e.delayed


# --- the stored evidence validates its derived values ---------------------------------------------


def _kwargs():
    return dict(
        fault_id="network-latency", runs=[same((60, TRACE))], not_before=NB,
        collector_started_at=START, workload_started_at=WL, injected_at=INJ, fired_at=FIRED,
        decision_read_time=CUT, finalized_at=FIN, since_time="s", drain_bound_s=30.0,
        drain_result="not_needed", initial_topology=TOPO, final_topology=TOPO, reattachments=0,
        postgres_ready_endpoints=1, gateway_timeout_lines=40, gateway_complete=False,
    )  # fmt: skip


def _mutated(**changes):
    e = json.loads(evidence([same((53, POOL), (60, TRACE))]).model_dump_json())
    for path, value in changes.items():
        target = e
        *head, last = path.split(".")
        for k in head:
            target = target[int(k)] if k.isdigit() else target[k]
        target[last] = value
    return json.dumps(e)


@pytest.mark.parametrize(
    "changes",
    [
        {"delayed": False},
        {"unavailable": True},
        {"complete": False},
        {"incomplete_reasons": ["made up"]},
        {"window_s": 1.0},
        {"absence_window_s": 0.0},
        {"failures.pre_alert_count": 0},
        {"failures.whole_interval_count": 5},
        {"failures.examples.0.partition": "post_alert"},
        {"topology_changed": True},
        {"drain_attempted": True},
        {"ordering_problems": [C.FAILURE_BEFORE_INJECTION]},
        {"instances.0.complete": False},
        {"instances.0.missing_records": 1},
        {"instances.0.retention_covers": False},
        {"fired_at": "2026-12-05T19:59:00Z"},
        {"line_counts": {"error": 1}},
    ],
)
def test_contradictory_evidence_is_rejected(changes):
    with pytest.raises(ValidationError):
        C.DependencyEvidence.model_validate_json(_mutated(**changes))


def test_the_assembled_evidence_round_trips():
    e = evidence([same((53, POOL), (60, TRACE))])
    assert C.DependencyEvidence.model_validate_json(e.model_dump_json()) == e


def test_examples_are_bounded_and_the_count_is_kept():
    e = evidence([same(*[(51 + i * 0.001, POOL) for i in range(50)])])
    assert e.failures.pre_alert_count == 50
    assert len([x for x in e.failures.examples if x.partition == "pre_alert"]) == C.MAX_EXAMPLES
