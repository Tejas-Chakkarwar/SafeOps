"""Milestone 11B-1: versions 1-3 are historical contracts (decision 0034 §1, §8, §10 items 1-2, 18).

Written and run against the pre-M11B baseline (494e432) before the schema changed, then kept
unchanged: every case below is accepted or rejected exactly as it was at 494e432.

The golden records:
- tests/fixtures/records_v1 and records_v2: the frozen version-1 and version-2 records;
- tests/fixtures/records_v3: version-3 records written by the baseline (494e432) offline
  runner and writer from fabricated components (no provider, no cluster), frozen before the
  change. They are M10-shaped (bad-deployment-config, http_5xx_rate, HighErrorRate). They
  are generated, not copied from data/runs/, which is never read or modified by a test.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from safeops.experiment.schema import (
    SCHEMA_VERSIONS,
    RecordValidationError,
    RunRecordV1,
    RunRecordV2,
    RunRecordV3,
    validate_record_json,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GOLDEN = {
    1: sorted((FIXTURES / "records_v1").glob("*.json")),
    2: sorted((FIXTURES / "records_v2").glob("*.json")),
    3: sorted((FIXTURES / "records_v3").glob("*.json")),
}
CLASSES = {1: RunRecordV1, 2: RunRecordV2, 3: RunRecordV3}
ALL_GOLDEN = [p for v in (1, 2, 3) for p in GOLDEN[v]]


def _load(version: int, stem: str) -> dict:
    return json.loads((FIXTURES / f"records_v{version}" / f"{stem}.json").read_text())


def _set(rec: dict, path: tuple, value) -> dict:
    rec = copy.deepcopy(rec)
    target = rec
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    return rec


def _rejects(rec: dict, match: str) -> None:
    with pytest.raises(RecordValidationError, match=match):
        validate_record_json(json.dumps(rec))


def test_the_golden_corpus_exists() -> None:
    assert [p.stem for p in GOLDEN[1]] == ["completed", "injection_failed", "pre_run_dirty"]
    assert [p.stem for p in GOLDEN[2]] == [
        "completed",
        "effectiveness_failure",
        "silent_non_injection",
    ]
    assert [p.stem for p in GOLDEN[3]] == [
        "completed",
        "effectiveness_failure",
        "ineffective",
        "silent_non_injection",
    ]


@pytest.mark.parametrize("path", ALL_GOLDEN, ids=lambda p: f"{p.parent.name}/{p.stem}")
def test_every_golden_record_validates_as_its_own_version(path) -> None:
    raw = json.loads(path.read_text())
    rec = validate_record_json(path.read_text())
    assert type(rec) is CLASSES[raw["schema_version"]] is SCHEMA_VERSIONS[raw["schema_version"]]


def test_the_golden_v3_records_are_m10_shaped() -> None:
    for path in GOLDEN[3]:
        rec = json.loads(path.read_text())
        assert rec["unit"]["fault_id"] == "bad-deployment-config"
        assert rec["fault_verification"]["symptom"] == {
            "alert_name": "HighErrorRate",
            "target_service": "orders",
            "expression": "http_5xx_rate > 0.2 over 30s",
        }
        assert set(rec["fault"]) == {"variant_index", "variant", "injected_at", "backend"}
        assert set(rec["fault"]["variant"]) == {"env", "value"}


# --- the historical rejections -------------------------------------------------------------------

# (version, golden stem, path, value, match): each rejected at 494e432, each still rejected.
HISTORICAL_REJECTIONS = []
for _v in (1, 2, 3):
    HISTORICAL_REJECTIONS += [
        # The held/value rule (0028 §8; _evidence_problems item 3), on the historical metric.
        (_v, "completed", ("fault_verification", "observations", 0, "held"), False, "held"),
        (_v, "completed", ("fault_verification", "observations", 0, "value"), 0.5, "value !="),
        (
            _v,
            "completed",
            ("fault_verification", "observations", 0, "server_error_responses"),
            301,
            "more 5xx than attempts",
        ),
        (_v, "completed", ("fault_verified",), False, "fault_verified disagrees"),
        (_v, "completed", ("alert", "alert_name"), "WorkloadDegradation", "differs from the"),
        (_v, "completed", ("alert", "symptom"), "http_5xx_rate > 0.3 over 30s", "differs from"),
        (_v, "completed", ("schema_version",), 0, "unknown schema_version"),
        (_v, "completed", ("schema_version",), 5, "unknown schema_version"),
        (_v, "completed", ("schema_version",), "3", "unknown schema_version"),
        (_v, "completed", ("unit", "fault_seed"), "0", "fault_seed"),
    ]
# Version 3 only: its window rules (0028 §4, §8).
HISTORICAL_REJECTIONS += [
    (3, "completed", ("fault_verification_window", "window_id"), "w9", "matches 0 observations"),
    (3, "completed", ("fault_verification_window",), None, "fault_verification_window is"),
    (3, "completed", ("model_calls",), None, "model_calls"),
    (3, "silent_non_injection", ("fault_verification", "observations", 0, "held"), True, "held"),
]


@pytest.mark.parametrize(
    "version, stem, path, value, match",
    HISTORICAL_REJECTIONS,
    ids=[f"v{c[0]}-{c[1]}-{'.'.join(map(str, c[2]))}={c[3]!r}" for c in HISTORICAL_REJECTIONS],
)
def test_historical_rejections_are_unchanged(version, stem, path, value, match) -> None:
    _rejects(_set(_load(version, stem), path, value), match)


def test_the_v3_held_contradiction_is_rejected_both_ways() -> None:
    """0034 §8's test: a golden V3 record whose observation contradicts `held`."""
    good = _load(3, "completed")
    _rejects(_set(good, ("fault_verification", "observations", 0, "held"), False), "held")
    silent = _load(3, "silent_non_injection")
    obs = silent["fault_verification"]["observations"][0]
    assert (obs["value"], obs["held"]) == (0.0, False)
    # 61 of 300 is above the historical 0.2, so held must be true.
    held_hidden = _set(silent, ("fault_verification", "observations", 0, "value"), 61 / 300)
    held_hidden = _set(
        held_hidden, ("fault_verification", "observations", 0, "server_error_responses"), 61
    )
    _rejects(held_hidden, "held disagrees with value > 0.2")
    # Exactly 0.2 does not hold under the historical strict ">".
    at_threshold = _set(silent, ("fault_verification", "observations", 0, "value"), 60 / 300)
    at_threshold = _set(
        at_threshold, ("fault_verification", "observations", 0, "server_error_responses"), 60
    )
    validate_record_json(json.dumps(at_threshold))


# --- the version-4 vocabulary is not version 3's ------------------------------------------------

V4_ONLY = {
    "fault.variant_id": (("fault", "variant_id"), "payment-url-host-typo"),
    "fault.backends": (("fault", "backends"), [{"name": "kubernetes-api", "version": None}]),
    "fault.variant.mechanism": (("fault", "variant", "mechanism"), "set_container_env"),
    "observation.succeeded": (("fault_verification", "observations", 0, "succeeded"), 0),
    "provenance.fault_backends": (
        ("provenance", "fault_backends"),
        [{"name": "kubernetes-api", "version": None}],
    ),
}


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("field", sorted(V4_ONLY))
def test_versions_1_to_3_refuse_every_version_4_field(version, field) -> None:
    """0034 §10 item 2."""
    path, value = V4_ONLY[field]
    _rejects(_set(_load(version, "completed"), path, value), "Extra inputs are not permitted")


@pytest.mark.parametrize("version", [1, 2, 3])
def test_versions_1_to_3_refuse_the_attribution_unverified_cause(version) -> None:
    stem = {1: "injection_failed", 2: "silent_non_injection", 3: "silent_non_injection"}[version]
    rec = _load(version, stem)
    rec = _set(rec, ("discard_reason", "cause"), "attribution_unverified")
    _rejects(rec, "discard_reason.cause")


@pytest.mark.parametrize("version", [1, 2, 3])
def test_versions_1_to_3_refuse_a_version_4_variant_shape(version) -> None:
    variant = {"mechanism": "set_container_image", "image": "safeops-testbed:latest"}
    _rejects(_set(_load(version, "completed"), ("fault", "variant"), variant), "fault.variant")


@pytest.mark.parametrize("version", [1, 2, 3])
def test_versions_1_to_3_keep_the_single_backend(version) -> None:
    rec = _load(version, "completed")
    _rejects(_set(rec, ("fault", "backend"), [rec["fault"]["backend"]]), "fault.backend")


# --- historical quirks, pinned exactly -----------------------------------------------------------


@pytest.mark.parametrize("version", [1, 2, 3])
def test_a_historical_alert_name_is_not_constrained_by_the_schema(version) -> None:
    """Versions 1-3 never checked the alert name against a list: only that the alert equals
    the verified symptom. That stays so (no rewrite of the historical meaning)."""
    rec = _load(version, "completed")
    rec = _set(rec, ("fault_verification", "symptom", "alert_name"), "SomethingElse")
    rec = _set(rec, ("alert", "alert_name"), "SomethingElse")
    validate_record_json(json.dumps(rec))


@pytest.mark.parametrize("version", [1, 2, 3])
def test_a_non_historical_metric_gets_no_held_check_in_versions_1_to_3(version) -> None:
    """At 494e432, an expression the historical grammar can't read (here the M11 metric) gave
    no threshold, so the held check was not applied, while value = 5xx / attempts still was.
    Versions 1-3 keep exactly that, whatever metrics the live fault-spec module supports."""
    rec = _load(version, "completed")
    expr = "failed_attempt_rate > 0.2 over 30s"
    rec = _set(rec, ("fault_verification", "symptom", "expression"), expr)
    rec = _set(rec, ("alert", "symptom"), expr)
    rec = _set(rec, ("fault_verification", "observations", 0, "held"), False)
    rec = _set(rec, ("fault_verified",), False)
    rec = _set(rec, ("fault_verification", "present"), False)
    # Not a valid completed run any more (an alert without a held symptom), but the reason
    # is never the held check.
    with pytest.raises(RecordValidationError) as err:
        validate_record_json(json.dumps(rec))
    assert "held disagrees" not in str(err.value)
    assert "an alert exists although the symptom was not verified to hold" in str(err.value)


@pytest.mark.parametrize("version", [1, 2, 3])
def test_a_non_historical_metric_record_that_contradicts_held_was_and_stays_valid(version) -> None:
    """The sharpest form of the pin above: a completed record whose observation says held at
    a value of 0.1. At 494e432 it validated, because the historical grammar couldn't read the
    metric. If versions 1-3 read the live fault-spec metric set (which gains
    failed_attempt_rate in M11B), it would start to be rejected: a changed historical meaning
    (decision 0034 §8). So it must stay valid."""
    rec = _load(version, "completed")
    expr = "failed_attempt_rate > 0.2 over 30s"
    rec = _set(rec, ("fault_verification", "symptom", "expression"), expr)
    rec = _set(rec, ("alert", "symptom"), expr)
    rec = _set(rec, ("fault_verification", "observations", 0, "server_error_responses"), 30)
    rec = _set(rec, ("fault_verification", "observations", 0, "value"), 0.1)
    assert rec["fault_verification"]["observations"][0]["held"] is True
    validate_record_json(json.dumps(rec))
