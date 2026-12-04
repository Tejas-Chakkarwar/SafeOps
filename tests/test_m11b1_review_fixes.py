"""Milestone 11B-1 review fixes (decision 0035), offline, on fabricated inputs.

1. A run whose symptom the written record version can't represent is refused before anything
   is attempted (no record, no cluster contact).
2. A2 needs at least one changed resource owned by the target.
3. The attribution verifier is fail-closed on malformed evidence, never a crash.
4. Every SymptomObservation carries a consistent `succeeded`.
5. The manifest refuses a record whose provenance lacks a surface field.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from safeops.analysis.manifest import ManifestError, surface_of
from safeops.environment.snapshot import Snapshot
from safeops.experiment import schema
from safeops.experiment.records import RunRecordWriter
from safeops.experiment.schema import validate_record_json, written_symptom_problem
from safeops.faults.attribution import ATTRIBUTION_UNVERIFIED, verify_attribution
from safeops.faults.injector import SymptomObservation
from safeops.faults.spec import FaultSpecError
from tests.conftest import FakeInjector
from tests.m11b1_fixtures import v4_completed
from tests.test_m5_records import UNIT, AgentProvenance, _records, _runner
from tests.test_m11b1_attribution import (
    DELAY_ON_POSTGRES,
    NO_DELAY,
    PRE,
    SCENARIOS,
    TOPOLOGY,
    changed,
    check,
)

T0 = datetime(2026, 11, 19, 18, tzinfo=UTC)
M11_EXPR = "failed_attempt_rate > 0.2 over 30s"
HISTORICAL_EXPR = "http_5xx_rate > 0.2 over 30s"


# --- 1. the written record version must represent the symptom -------------------------------------


def test_the_version_3_rule_represented_only_the_historical_grammar(monkeypatch) -> None:
    """The rule as it stood under the version-3 writer (M11B-1 to M11B-3), kept as history."""
    monkeypatch.setattr(schema, "SCHEMA_VERSION", 3)
    assert written_symptom_problem(HISTORICAL_EXPR) is None
    for expr in (M11_EXPR, "latency_p95_ms > 0.2 over 30s", "", None, 0.2):
        problem = written_symptom_problem(expr)
        assert problem is not None and "run record version 3" in problem


def test_the_rule_follows_the_writer_to_version_4() -> None:
    assert schema.SCHEMA_VERSION == 4  # M11B-4a: the production writer writes version 4
    assert written_symptom_problem(M11_EXPR) is None
    for expr in (HISTORICAL_EXPR, "failed_attempt_rate > 0.20 over 30s", None):
        assert "requires 'failed_attempt_rate > 0.2 over 30s'" in written_symptom_problem(expr)


def _faults_dir(tmp_path, expression: str):
    """The production bad-deployment-config spec, with its symptom expression replaced."""
    from safeops.faults.spec import default_faults_dir

    d = tmp_path / "faults"
    d.mkdir()
    text = (default_faults_dir() / "bad-deployment-config.yaml").read_text()
    assert M11_EXPR in text
    (d / "bad-deployment-config.yaml").write_text(text.replace(M11_EXPR, expression))
    return d


class CountingProvenance(AgentProvenance):
    def __init__(self) -> None:
        self.collected = 0

    def collect(self) -> dict:
        self.collected += 1
        return super().collect()


def test_a_historical_spec_is_refused_before_provenance_and_the_cluster(tmp_path) -> None:
    """Under the version-4 writer the guard refuses the historical metric (0035 §1)."""
    prov = CountingProvenance()
    writer = RunRecordWriter(
        runs_dir=tmp_path / "runs",
        provenance=prov,
        faults_dir=_faults_dir(tmp_path, HISTORICAL_EXPR),
    )
    with pytest.raises(FaultSpecError, match="can't be recorded in run record version 4"):
        writer.capture_provenance(UNIT)
    assert prov.collected == 0  # nothing read, the cluster version probe included


def test_a_run_on_a_historical_spec_attempts_nothing_and_writes_no_record(tmp_path) -> None:
    writer = RunRecordWriter(
        runs_dir=tmp_path / "runs",
        provenance=AgentProvenance(),
        faults_dir=_faults_dir(tmp_path, HISTORICAL_EXPR),
    )
    injector = FakeInjector()
    r = _runner(tmp_path, records=writer, injector=injector)
    with pytest.raises(FaultSpecError):
        r.run(UNIT)
    assert _records(tmp_path) == []  # R1: nothing was attempted
    assert r.environment.calls == [] and injector.calls == []


def test_the_production_m11_spec_runs_and_writes_version_4(tmp_path) -> None:
    from safeops.faults.spec import default_faults_dir

    writer = RunRecordWriter(
        runs_dir=tmp_path / "runs", provenance=AgentProvenance(), faults_dir=default_faults_dir()
    )
    _runner(tmp_path, records=writer).run(UNIT)
    (rec,) = _records(tmp_path)
    assert rec["schema_version"] == 4 and not rec["discarded"]


def test_a_malformed_spec_is_left_to_the_loader(tmp_path) -> None:
    d = tmp_path / "faults"
    d.mkdir()
    (d / "bad-deployment-config.yaml").write_text("{not: [valid")
    writer = RunRecordWriter(runs_dir=tmp_path / "runs", provenance=AgentProvenance(), faults_dir=d)
    assert writer.capture_provenance(UNIT)["fault_definition_hash"].startswith("sha256:")


# --- 2. A2 needs a target-owned change ----------------------------------------------------------


def test_a2_refuses_a_diff_of_non_manageable_resources_alone() -> None:
    out = check("orders", "A2", SCENARIOS["upstream-dependency-failure"])
    assert out.status == ATTRIBUTION_UNVERIFIED
    assert "A2: no changed resource is owned by orders" in out.detail


def test_a2_still_verifies_the_frozen_a2_faults() -> None:
    for fault_id in ("bad-deployment-config", "db-pool-exhaustion"):
        assert check("orders", "A2", SCENARIOS[fault_id]).verified


def test_a2_accepts_a_target_owned_change_beside_a_non_manageable_one() -> None:
    post = changed(SCENARIOS["db-pool-exhaustion"], StatefulSet__postgres={"replicas": 1, "x": 1})
    assert check("orders", "A2", post).verified


# --- 3. fail-closed on malformed evidence --------------------------------------------------------


@pytest.mark.parametrize(
    "post",
    [
        Snapshot({**PRE.resources, ("Service",): {"ready_endpoint_count": 1}}),
        Snapshot({**PRE.resources, ("ConfigMap", "orders-config", "extra"): {}}),
        Snapshot({**PRE.resources, 7: {}}),
    ],
    ids=["one-element key", "three-element key", "non-tuple key"],
)
def test_a_malformed_snapshot_key_is_unverified_not_a_crash(post) -> None:
    out = check("orders", "A2", post)
    assert out.status == ATTRIBUTION_UNVERIFIED


def test_an_unhashable_condition_is_unverified_not_a_crash() -> None:
    out = verify_attribution("orders", ["A2"], PRE, PRE, TOPOLOGY, NO_DELAY)
    assert out.status == ATTRIBUTION_UNVERIFIED


def test_a_topology_without_its_shape_is_unverified_not_a_crash() -> None:
    class Broken:
        services = ("orders",)

    out = verify_attribution("orders", "A4", PRE, PRE, Broken(), DELAY_ON_POSTGRES)
    assert out.status == ATTRIBUTION_UNVERIFIED and "malformed attribution evidence" in out.detail


# --- 4. SymptomObservation.succeeded --------------------------------------------------------


def _obs(**kw) -> SymptomObservation:
    fields = dict(
        window_id="w",
        attempts=300,
        server_error_responses=0,
        value=1.0,
        held=True,
        observed_at=T0,
        succeeded=0,
    )
    return SymptomObservation(**{**fields, **kw})


def test_succeeded_is_required() -> None:
    with pytest.raises(TypeError):
        SymptomObservation("w", 300, 0, 1.0, True, T0)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    "kw, error",
    [
        ({"succeeded": None}, TypeError),
        ({"succeeded": True}, TypeError),
        ({"succeeded": 1.0}, TypeError),
        ({"succeeded": -1}, ValueError),
        ({"succeeded": 301}, ValueError),
        ({"succeeded": 290, "server_error_responses": 11}, ValueError),
        ({"attempts": 0, "succeeded": 0}, ValueError),
        ({"server_error_responses": -1}, ValueError),
    ],
)
def test_an_impossible_observation_is_refused(kw, error) -> None:
    with pytest.raises(error):
        _obs(**kw)


def test_a_consistent_observation_is_accepted() -> None:
    assert _obs(succeeded=290, server_error_responses=10).succeeded == 290


# --- 5. the manifest surface --------------------------------------------------------------------


def test_the_manifest_refuses_a_v4_surface_instead_of_dropping_its_backends() -> None:
    record = validate_record_json(json.dumps(v4_completed("db-pool-exhaustion")))
    with pytest.raises(
        ManifestError, match=r"version 4 has no surface field\(s\) \['fault_backend'\]"
    ):
        surface_of(record)


def test_the_manifest_surface_of_a_v3_record_is_unchanged() -> None:
    text = open("tests/fixtures/records_v3/completed.json").read()
    surface = surface_of(validate_record_json(text))
    assert surface["fault_backend"] == {"name": "kubernetes-api", "version": None}
    assert surface["cache_policy"] == json.loads(text)["provenance"]["cache_policy"]
