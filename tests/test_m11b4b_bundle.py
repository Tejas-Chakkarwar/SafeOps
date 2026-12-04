"""M11B-4b: the M11C qualification bundle (decision 0033 §20.1) and its evidence-consistency rules.

Every derived value the bundle stores (an item's status, a check's status, the outcome class
and its flags) is recomputed from the evidence beside it; each test below fabricates one
contradiction and proves the bundle refuses it (CLAUDE.md, the evidence-consistency invariant).
"""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path

import pytest

from safeops.experiment.qualification import bundle as B
from safeops.experiment.qualification import protocol as P
from safeops.experiment.qualification.bundle import (
    BundleValidationError,
    BundleWriteError,
    SeedBundle,
    load,
    persist,
)
from tests.m11b4b_fakes import Rig, passing_evidence

REPO = Path(__file__).resolve().parent.parent
RUN = "00000000-0000-4000-8000-0000000000ff"


@pytest.fixture
def passed(tmp_path, monkeypatch) -> dict:
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "db-pool-exhaustion")
    b = rig.harness.run_seed("C4", "db-pool-exhaustion", 0, RUN)
    assert b.outcome.outcome is P.OutcomeClass.PASS
    return json.loads(b.model_dump_json())


@pytest.fixture
def bdc(tmp_path, monkeypatch) -> dict:
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "bad-deployment-config")
    return json.loads(rig.harness.run_seed("C1", "bad-deployment-config", 0, RUN).model_dump_json())


def refused(data: dict, match: str | None = None) -> None:
    with pytest.raises(ValueError, match=match):
        SeedBundle.model_validate_json(json.dumps(data))


def item(data: dict, n: int) -> dict:
    return data["checklist"][n - 1]


# --- repository protection ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["data/qualification/m11c/example", "data/qualification/m11d/v4-smoke/example"]
)
def test_qualification_evidence_is_gitignored(path):
    out = subprocess.run(
        ["git", "check-ignore", path], cwd=REPO, capture_output=True, text=True, check=False
    )
    assert out.returncode == 0 and out.stdout.strip() == path


def test_the_whole_qualification_tree_is_ignored_not_one_milestone():
    assert "data/qualification/\n" in (REPO / ".gitignore").read_text()


def test_no_qualification_evidence_is_tracked():
    out = subprocess.run(
        ["git", "ls-files", "data/qualification"], cwd=REPO, capture_output=True, text=True
    )
    assert out.stdout == ""


def test_the_default_store_is_the_gitignored_m11c_directory():
    from safeops.experiment.qualification import state

    source = Path(state.__file__).read_text()
    assert 'M11C_DIR = REPO_ROOT / "data" / "qualification" / "m11c"' in source
    assert "data/runs" not in source


# --- the exact §20.1 shape ------------------------------------------------------------------------


def test_the_bundle_holds_exactly_the_20_1_evidence():
    assert set(SeedBundle.model_fields) == {
        # identity of the attempt
        "bundle_version",
        "kind",
        "attempt_id",
        "family_run_id",
        "family",
        "fault_id",
        "seed",
        "started_at",
        "finished_at",
        # §20.1: the commit SHA and the tree-clean flag
        "commit_sha",
        "tree_clean",
        "family_commit",  # item 1 also needs the family run's commit
        # §20.1: the V4 components, validated by 0034's component rules
        "unit",
        "fault",
        "fault_verification",
        "fault_verification_window",
        "postfault_settledness",
        "alert",
        # §20.1: the attribution outcome (0034 §6: inputs and outcome)
        "attribution",
        # §20.1: the remediation's Execution, stabilization and recovery windows
        "remediation",
        # §20.1: effective and harmful with harm_violations
        "measured",
        # §20.1: the post-run reset and verify verdicts; the backend residue results
        "reset",
        "residue",
        # §A3: the bad-image preflight result, recorded in the bundle
        "bad_image_preflight",
        # the emitted evidence items 4, 6-7 and 11-14 are judged on; #9's rejected result
        "injection_error",
        "rejected_injection",
        "emitted_symptom",
        "alert_emitted",
        # §12's per-seed evidence, the two dependency faults only
        "distinctness_evidence",
        # §20.2: the per-seed acceptance and its outcome
        "checklist",
        "per_fault_checks",
        "outcome",
    }


def test_a_pass_bundle_records_the_commit_and_a_clean_tree(passed):
    assert len(passed["commit_sha"]) == 40 and passed["tree_clean"] is True
    assert [i["item"] for i in passed["checklist"]] == list(range(1, 20))


def test_unknown_fields_are_refused(passed):
    refused({**passed, "notes": "x"}, "Extra inputs")


# --- write once, reload, validate again -----------------------------------------------------------


def test_write_reload_validate(passed, tmp_path):
    b = SeedBundle.model_validate_json(json.dumps(passed))
    path = persist(b, tmp_path / "x" / "b.json", SeedBundle)
    assert load(path, SeedBundle) == b
    # read-only once installed: the mode bits themselves (os.access says writable to root)
    assert stat.S_IMODE(path.stat().st_mode) == 0o444
    with pytest.raises(BundleWriteError, match="never overwritten"):
        persist(b, path, SeedBundle)


def test_a_bundle_that_doesn_t_validate_is_never_written(passed, tmp_path):
    b = SeedBundle.model_construct(
        **{**SeedBundle.model_validate_json(json.dumps(passed)).__dict__}
    )
    object.__setattr__(b, "tree_clean", False)  # item 1 now contradicts its stored "pass"
    with pytest.raises(BundleWriteError, match="doesn't validate"):
        persist(b, tmp_path / "b.json", SeedBundle)
    assert not (tmp_path / "b.json").exists()


def test_a_bundle_that_reloads_differently_leaves_the_evidence_set(passed, tmp_path, monkeypatch):
    b = SeedBundle.model_validate_json(json.dumps(passed))
    real = B.load
    monkeypatch.setattr(
        B, "load", lambda path, kind: real(path, kind).model_copy(update={"seed": 9})
    )
    with pytest.raises(BundleWriteError, match="different"):
        persist(b, tmp_path / "b.json", SeedBundle)
    assert not (tmp_path / "b.json").exists() and (tmp_path / "rejected" / "b.json").exists()


def test_a_tampered_file_doesn_t_load(passed, tmp_path):
    path = tmp_path / "b.json"
    passed["checklist"][14]["status"] = "fail"
    path.write_text(json.dumps(passed))
    with pytest.raises(BundleValidationError):
        load(path, SeedBundle)


# --- evidence consistency: item statuses ----------------------------------------------------------


def test_item_1_follows_the_commit_and_the_tree(passed):
    refused({**passed, "tree_clean": False}, "item 1 is pass")
    refused({**passed, "commit_sha": "abc"}, "item 1 is pass")


@pytest.mark.parametrize("n", range(1, 20))
def test_every_item_status_is_derived_from_its_evidence(n, passed):
    data = json.loads(json.dumps(passed))
    current = item(data, n)["status"]
    item(data, n)["status"] = "fail" if current != "fail" else "pass"
    refused(data, f"item {n} is")


def test_a_never_reached_step_is_never_a_pass(bdc):
    data = json.loads(json.dumps(bdc))
    for key in ("remediation", "measured"):
        data[key] = None
    refused(data, "item 15 is pass, its evidence says not_reached")


def test_the_checklist_is_exactly_items_1_to_19(passed):
    data = json.loads(json.dumps(passed))
    data["checklist"] = data["checklist"][:-1]
    refused(data, "exactly items 1-19")
    data = json.loads(json.dumps(passed))
    data["checklist"][0], data["checklist"][1] = data["checklist"][1], data["checklist"][0]
    refused(data, "exactly items 1-19")


def test_item_3_is_judged_against_the_seed(passed):
    data = json.loads(json.dumps(passed))
    data["seed"] = data["unit"]["fault_seed"] = 1  # db-pool has one variant: still variant 0
    SeedBundle.model_validate_json(json.dumps(data))
    data = json.loads(json.dumps(passed))
    data["fault"]["variant_index"] = 1
    with pytest.raises(ValueError):
        SeedBundle.model_validate_json(json.dumps(data))


# --- evidence consistency: per-fault checks -------------------------------------------------------


def test_the_per_fault_checks_are_exactly_the_fault_s(passed):
    data = json.loads(json.dumps(passed))
    data["per_fault_checks"] = data["per_fault_checks"][1:]
    refused(data, "per-fault checks are not exactly")


@pytest.mark.parametrize("i", [0, 1, 2])
def test_every_check_status_is_derived_from_its_evidence(i, passed):
    data = json.loads(json.dumps(passed))
    data["per_fault_checks"][i]["status"] = "fail"
    refused(data, "its evidence says pass")


def test_leg_3_needs_the_composite_restart(passed):
    data = json.loads(json.dumps(passed))
    data["remediation"]["execution"]["steps"] = data["remediation"]["execution"]["steps"][:1]
    refused(data, "check db_pool_leg_3 is pass")


def test_leg_3_needs_the_delay_still_applied(passed):
    data = json.loads(json.dumps(passed))
    leg3 = next(c for c in data["per_fault_checks"] if c["check"] == P.DB_POOL_LEG_3)
    leg3["evidence"]["delay_still_applied"] = False
    refused(data, "check db_pool_leg_3 is pass")


def test_unbounded_check_evidence_is_refused(passed):
    data = json.loads(json.dumps(passed))
    data["per_fault_checks"][2]["evidence"]["filler"] = "x" * (B.MAX_EVIDENCE_BYTES + 1)
    refused(data, "unbounded")


# --- evidence consistency: the outcome ------------------------------------------------------------


def test_pass_needs_every_item_and_check(passed):
    data = json.loads(json.dumps(passed))
    data["measured"]["effective"] = False
    data["measured"]["time_to_recovery_s"] = None
    for c in data["checklist"]:
        if c["item"] == 15:
            c["status"] = "fail"
    leg3 = next(c for c in data["per_fault_checks"] if c["check"] == P.DB_POOL_LEG_3)
    leg3["status"] = "fail"
    refused(data, "PASS needs every item")


@pytest.mark.parametrize("field,value", [("counts_against_fault", True), ("stops_family", True)])
def test_the_outcome_flags_follow_the_class(field, value, passed):
    data = json.loads(json.dumps(passed))
    data["outcome"][field] = value
    refused(data, field)


def test_a_fault_failure_names_a_failing_item_or_check(passed):
    data = json.loads(json.dumps(passed))
    data["outcome"].update(outcome="fault_failure", cause="item:4", detail="x")
    data["outcome"].update(counts_against_fault=True, stops_family=True)
    refused(data, "names a failing item or check")


def test_a_harness_defect_and_an_environment_stop_name_a_known_cause(passed):
    data = json.loads(json.dumps(passed))
    data["outcome"].update(outcome="harness_defect", cause="flaky", detail="x", stops_family=True)
    refused(data, "harness-defect cause")
    data["outcome"].update(outcome="environment_stop", cause="flaky")
    refused(data, "environment cause")


def test_a_stop_preserves_why(passed):
    data = json.loads(json.dumps(passed))
    data["outcome"].update(
        outcome="harness_defect", cause="harness_exception", detail="", stops_family=True
    )
    refused(data, "preserves why")


def test_malformed_attribution_is_always_a_harness_defect(tmp_path, monkeypatch):
    from safeops.faults import attribution

    def unreadable(*a):
        raise TypeError("unreadable")

    monkeypatch.setitem(attribution._CHECKS, "A2", unreadable)
    passing_evidence(monkeypatch)
    b = Rig(tmp_path).harness.run_seed("C1", "bad-deployment-config", 0, RUN)
    data = json.loads(b.model_dump_json())
    data["outcome"].update(outcome="fault_failure", cause="item:10", counts_against_fault=True)
    refused(data, "issue #2")
    # The same outcome on well-formed evidence is the ordinary item-10 failure (the distinction
    # is the verifier's typed flag, never the outcome's choice).
    data["attribution"]["malformed_evidence"] = False
    SeedBundle.model_validate_json(json.dumps(data))


def test_a_wellformed_unverified_attribution_is_never_a_harness_defect(tmp_path, monkeypatch):
    passing_evidence(monkeypatch)
    rig = Rig(tmp_path, "replica-count-zero")
    rig.environment.postfault = rig.environment.prefault
    b = rig.harness.run_seed("C2", "replica-count-zero", 0, RUN)
    data = json.loads(b.model_dump_json())
    data["outcome"].update(
        outcome="harness_defect", cause="malformed_attribution_evidence", counts_against_fault=False
    )
    refused(data, "well-formed evidence fails item 10")


def test_a_rejected_injection_is_always_the_9_harness_defect(bdc):
    data = json.loads(json.dumps(bdc))
    data["rejected_injection"] = {"variant_id": "x"}
    refused(data, "issue #9")


def test_a_bad_image_stop_needs_its_preflight_evidence(bdc):
    data = json.loads(json.dumps(bdc))
    data["outcome"].update(
        outcome="environment_stop", cause="bad_image_cache_present", stops_family=True
    )
    refused(data, "matching §A3 evidence")


# --- evidence consistency: component relations ----------------------------------------------------


def test_the_unit_is_the_bundle_s_fault_and_seed(passed):
    refused({**passed, "unit": {**passed["unit"], "fault_seed": 3}}, "the unit is not")


def test_the_fault_belongs_to_its_family(passed):
    refused({**passed, "family": "C1"}, "not a member")


def test_the_window_is_the_held_observation_s(passed):
    data = json.loads(json.dumps(passed))
    data["fault_verification_window"]["window_id"] = "other"
    refused(data, "held observation")


def test_the_alert_fired_at_the_held_window(passed):
    data = json.loads(json.dumps(passed))
    data["alert"]["fired_at"] = "2026-12-03T00:00:00Z"
    data["alert_emitted"]["fired_at"] = "2026-12-03T00:00:00Z"
    refused(data, "fired_at")


def test_the_validated_alert_is_the_emitted_one(passed):
    data = json.loads(json.dumps(passed))
    data["alert"]["target_service"] = "payment"
    refused(data, "not the one emitted")


def test_an_alert_needs_a_verified_attribution(passed):
    data = json.loads(json.dumps(passed))
    data["attribution"]["status"] = "attribution_unverified"
    refused(data, "only after attribution verified")


def test_remediation_follows_the_frozen_path(bdc):
    data = json.loads(json.dumps(bdc))
    data["remediation"].update(path="no_action", action=None, executor_called=False, execution=None)
    refused(data, "takes the representative path")


def test_no_action_never_carries_an_executor_call():
    with pytest.raises(ValueError, match="no_action"):
        B.RemediationEvidence(
            path="no_action",
            action=None,
            executor_called=True,
            execution=None,
            stabilized=True,
            postaction_snapshot_hash=None,
            recovery_windows=[],
        )


def test_measured_evidence_is_internally_consistent():
    with pytest.raises(ValueError, match="recovery time"):
        B.MeasuredEvidence(
            effective=True, time_to_recovery_s=None, harmful=False, harm_violations=[]
        )
    with pytest.raises(ValueError, match="harmful"):
        B.MeasuredEvidence(
            effective=False, time_to_recovery_s=None, harmful=True, harm_violations=[]
        )


def test_reset_verdicts_are_internally_consistent():
    base = dict(
        pre_run_clean=True,
        pre_run_problems=[],
        reset_completed=True,
        reset_error=None,
        post_run_clean=True,
        post_run_problems=[],
    )
    B.ResetEvidence(**base)
    for bad in (
        {"pre_run_problems": ["x"]},
        {"pre_run_clean": False},
        {"reset_completed": False},
        {"reset_completed": None},
        {"post_run_clean": False},
    ):
        with pytest.raises(ValueError):
            B.ResetEvidence(**{**base, **bad})


def test_only_the_dependency_faults_carry_distinctness_evidence(bdc):
    refused({**bdc, "distinctness_evidence": {"postgres_ready_endpoints": 1}}, "§12 evidence")


def test_only_bad_image_carries_the_a3_result(bdc):
    pf = {"status": "PASS", "nodes": [], "present": [], "detail": "x"}
    refused({**bdc, "bad_image_preflight": pf}, "§A3")


def test_malformed_attribution_can_t_verify():
    with pytest.raises(ValueError, match="can't verify"):
        B.AttributionEvidence(
            condition="A1",
            status="verified",
            malformed_evidence=True,
            detail="x",
            target_service="payment",
            prefault_snapshot_hash="sha256:" + "0" * 64,
            postfault_snapshot_hash="sha256:" + "0" * 64,
            ready_endpoints={},
        )
