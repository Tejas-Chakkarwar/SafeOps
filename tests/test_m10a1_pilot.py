"""Milestone 10A-1: the offline pilot analysis end to end, and the operator entry points, over
a temporary state directory and runs directory. Synthetic records only: nothing here is a
pilot result, and no k, delta, factor or p95 rule derived here is written anywhere."""

from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path

import pytest

from safeops import cluster as cluster_module
from safeops.analysis import manifest as mf
from safeops.analysis import pilot
from safeops.analysis.manifest import PilotManifest
from safeops.analysis.rate_card import load_rate_cards
from safeops.features.policy import load_policy
from safeops.kind_identity import identity_path
from safeops.models.request import MODEL_ID
from safeops.topology import load_topology_condition
from tests.m10a1_fakes import (
    ERR,
    edit,
    injection_failed,
    unit_of,
    valid_action,
    validated,
    with_ledger,
)

# The historical version-3 run path: until M11B-4 the production writer writes version 3, which
# can't represent the M11 symptom, so this module injects the historical-surface fixture copy
# of bad-deployment-config (tests/conftest.py, decision 0035 §1).
pytestmark = pytest.mark.historical_v3_run_path

A = "a" * 64
SPEC = [
    ERR,
    ("response", "tool_use", 1200, 60, 0, 1000),
    ("response", "end_turn", 1300, 90, 1000, 0),
]


def _real(d: dict) -> dict:
    d = edit(d, ("provenance", "model_id"), MODEL_ID)
    d = edit(d, ("provenance", "topology_hash"), load_topology_condition().sha256)
    return edit(d, ("provenance", "action_semantics_hash"), load_policy().action_semantics.sha256)


@pytest.fixture
def world(tmp_path):
    """A manifest with a qualification, a replaced pre-agent discard and five completed runs,
    and every record written where the analysis reads them."""
    valid = with_ledger(_real(valid_action(tmp_path / "v")), SPEC)
    pre = _real(injection_failed(tmp_path / "p"))
    runs = tmp_path / "runs"
    runs.mkdir()
    m = PilotManifest.create(tmp_path / ".safeops" / mf.PILOT_MANIFEST_FILE)
    m.observe_identity(A)

    def unit(role: str, base: dict) -> None:
        label = m.reserve(role, A)
        d = edit(unit_of(base, label), ("run_id",), str(uuid.uuid4()))
        rec = validated(d)
        (runs / f"{rec.run_id}.json").write_text(json.dumps(d))
        m.record_result(label, record=rec, control_plane_container_id=A)

    unit("qualification", valid)
    m.start_batch()
    unit("measurement", pre)
    for _ in range(5):
        unit("measurement", valid)
    return m, runs


def _digests(runs: Path) -> dict:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in runs.iterdir()}


def test_the_analysis_before_selection_has_no_k(world, tmp_path) -> None:
    m, runs = world
    out = tmp_path / "out" / "pilot.json"
    assert pilot.main(["--out", str(out), "--manifest", str(m.path), "--runs", str(runs)]) == 0
    result = json.loads(out.read_text())
    assert result["variance_and_k"] == {"k": None, "reason": "the final five are not selected yet"}
    assert len(result["membership"]["recorded_run_ids"]) == 7


def test_the_full_analysis_is_offline_deterministic_and_labelled(world, tmp_path) -> None:
    m, runs = world
    m.select_final_five()
    before = _digests(runs)
    args = ["--manifest", str(m.path), "--runs", str(runs)]
    first, second = tmp_path / "a.json", tmp_path / "b.json"
    pilot.main(["--out", str(first), *args])
    pilot.main(["--out", str(second), *args])
    assert first.read_text() == second.read_text()  # deterministic
    assert _digests(runs) == before  # no record written or changed
    r = json.loads(first.read_text())

    assert r["accounting"]["by_state"] == {"A": 6, "B": 1, "C": 0, "D": 0}
    selected = r["cost"]["selected"]
    assert len(selected["per_run"]) == 5
    for run in selected["per_run"]:
        assert run["cost_complete"] is False and run["unknown_usage_attempts"] == 1
        assert {"rate_card_id", "effective_date", "retrieved_at", "pricing_scope"} <= set(
            run["rate_card"]
        )
    assert selected["populations"]["cost_complete_runs"]["observed_usd"]["n"] == 0
    assert selected["per_effective_remediation"]["usd_per_effective_remediation"] is None
    escalation = selected["per_escalation"]
    assert escalation["live_escalation_count"] == 0 and escalation["usd_per_escalation"] is None
    assert escalation["escalation_cost_units"] == 1.0
    assert selected["populations"]["rate_cards"][0]["effective_date"] == "2026-10-07"

    effects = r["selection_effects"]
    assert effects["cohort_g_membership"]["numerator"] == 6
    assert effects["incomplete_cost"]["numerator"] == 6
    assert effects["retry"]["retry_rate"] == 0.5
    assert effects["response_budget_terminations"]["numerator"] == 0

    tokens = r["tokens_and_cache"]["selected"]
    assert tokens["cache_read_share_of_input"] is None  # the provider errors leave input unknown
    assert tokens["known_tokens"]["cache_read"] == 5000

    runtime = r["runtime"]["all_recorded"]["agent_seconds"]
    assert runtime["null_n"] == 1 and runtime["observed_n"] == 6

    table = r["feature_activation"]["selected_cohort_g"]
    assert len(table) == 8 and all(row["cohort_g_n"] == 5 for row in table)
    assert r["variance_and_k"]["partition"] == [5] and r["variance_and_k"]["k"] == 5
    assert r["decision_0025"]["strata"]["n"] == 6
    assert r["decision_0024_late_recovery_window"]["late_recovery_window_observed"] is False
    plumbing = r["decision_0028_inputs"]["selected"]
    assert plumbing["n"] == 5 and plumbing["not_selected_here"]["delta"] is None


def test_the_analysis_refuses_a_manifest_run_with_no_record(world, tmp_path) -> None:
    m, runs = world
    victim = next(runs.iterdir())
    victim.unlink()
    with pytest.raises(FileNotFoundError):
        pilot.main(
            ["--out", str(tmp_path / "x.json"), "--manifest", str(m.path), "--runs", str(runs)]
        )


def test_analyze_pilot_names_missing_records(world) -> None:
    m, _ = world
    with pytest.raises(ValueError, match="no record file"):
        pilot.analyze_pilot(m.summary(), {}, load_rate_cards(), load_policy(), None, None)


def test_report_py_is_still_the_milestone_15_stub() -> None:
    import inspect

    from safeops.analysis import report

    assert "Implemented at Milestone 15" in inspect.getsource(report)
    assert "stub(milestone=15)" in inspect.getsource(report)


# --- the operator entry point ------------------------------------------------------------------


@pytest.fixture
def state(tmp_path, monkeypatch):
    from tests.conftest import scratch_cluster_config

    s = tmp_path / ".safeops"
    s.mkdir()
    cfg = scratch_cluster_config(s)
    monkeypatch.setattr(cluster_module, "load_cluster_config", lambda: cfg)
    return cfg


def _pin(cfg, container_id: str) -> None:
    identity_path(cfg.state_dir).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "cluster_name": cfg.cluster_name,
                "control_plane_container": f"{cfg.cluster_name}-control-plane",
                "container_id": container_id,
            }
        )
    )


def test_the_manifest_cli_reserves_only_with_a_resolved_identity(state, capsys) -> None:
    assert mf.main(["init"]) == 0
    assert mf.main(["reserve", "--role", "qualification"]) == 1  # no identity record: refused
    assert "missing or changed" in capsys.readouterr().out
    _pin(state, A)
    assert mf.main(["reserve", "--role", "qualification"]) == 0
    out = capsys.readouterr().out
    assert "--fault bad-deployment-config --seed 42 --trial 0" in out
    m = PilotManifest.load(mf.manifest_path(state.state_dir))
    assert m.summary()["active_trial_index"] == 0
    assert mf.main(["result", "--trial-index", "0", "--no-record", "r1_no_record"]) == 0
    assert PilotManifest.load(m.path).summary()["units"][0]["state"] == "D"
