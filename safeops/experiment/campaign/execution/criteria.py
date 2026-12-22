"""Decision 0047 §10's qualification success criteria, judged from the stored record bytes only.

The qualification is structural (§10, A19.2): it proves the intended final path completed. The
record's `outcome` (effectiveness and harm) is never read here: those values are measured
because the real record path requires them, and are never qualification criteria. Each
criterion is a boolean; the attempt succeeds only on a completed record meeting all of them.

- provider_call_succeeded: the record's ledger ends in a provider response, and the record is not
  a provider-failure discard (the frozen retry policy ran to a response);
- valid_action_applied: `valid_action` reached the executor and was `applied` (cohort G, so the
  one-record replay has N = 1);
- gate_v1_and_shadow_complete: the feature vector and the shadow gates exist under Gate v1
  (`gate_feature_version` is the freeze's);
- always_act_execution_complete: the live always-act gate decided `execute`, the action was
  attempted and an execution result is recorded;
- strict_record_validation: the bytes validate strictly as the current record version (V4);
- provenance_matches_frozen_surface: the record's commit is the freeze's, its tree clean, its
  model the freeze's, `is_pilot_run` false (Q-A), its unit the qualification unit and its run id
  the reserved one (the image lock and freeze identity were verified at admission, §9);
- cleanup_and_reset_verified: the post-run reset verified clean (`reset_verified` true);
- one_record_replay_integrity: the one-record replay's integrity phase passes. Replay is imported
  only by the command line (decision 0045/0046), so its runner is supplied by the caller.
A record that fails strict validation meets no criterion (fail closed).
"""

from __future__ import annotations

from collections.abc import Callable

from safeops.experiment.campaign.admission import QUALIFICATION_UNIT
from safeops.experiment.campaign.freeze import Freeze
from safeops.experiment.campaign.qualification import CRITERIA, Criterion
from safeops.experiment.schema import RecordValidationError, validate_record_json

CURRENT_SCHEMA_VERSION = 4


def evaluate(
    raw: bytes,
    *,
    freeze: Freeze,
    run_id: str,
    replay_integrity: Callable[[], bool],
) -> dict[str, bool]:
    out = {c.value: False for c in CRITERIA}
    try:
        record = validate_record_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, RecordValidationError, RecursionError, ValueError):
        return out  # fail closed: nothing is judged from bytes that don't validate
    if record.schema_version != CURRENT_SCHEMA_VERSION:
        return out
    calls = record.model_calls or []
    provider_failed = (
        record.discarded
        and record.discard_reason is not None
        and record.discard_reason.cause == "provider_failure"
    )
    out[Criterion.STRICT_VALIDATION] = True
    out[Criterion.PROVIDER_CALL_SUCCEEDED] = bool(calls) and (
        calls[-1].outcome == "response" and not provider_failed
    )
    out[Criterion.VALID_ACTION_APPLIED] = (
        record.in_cohort_g
        and record.proposal_status == "valid_action"
        and record.execution is not None
        and record.execution.status == "applied"
    )
    pv = record.provenance
    out[Criterion.GATE_V1_AND_SHADOW] = (
        record.feature_vector is not None
        and record.shadow_gates is not None
        and pv.gate_feature_version == freeze.gate_feature_version
    )
    out[Criterion.ALWAYS_ACT_EXECUTED] = (
        record.gate is not None
        and record.gate.strategy == "always-act"
        and record.gate.decision == "execute"
        and record.action_attempted
        and record.execution is not None
    )
    unit = (record.unit.fault_id, record.unit.fault_seed, record.unit.trial_index)
    out[Criterion.PROVENANCE_MATCHES_FREEZE] = (
        pv.safeops_commit == freeze.campaign_commit
        and pv.safeops_tree_dirty is False
        and pv.model_id == freeze.model_id
        and pv.is_pilot_run is False
        and unit == QUALIFICATION_UNIT
        and record.run_id == run_id
    )
    out[Criterion.RESET_VERIFIED] = record.reset_verified is True and not record.discarded
    try:
        out[Criterion.REPLAY_INTEGRITY] = replay_integrity() is True
    except Exception:  # an integrity phase that raises has not passed
        out[Criterion.REPLAY_INTEGRITY] = False
    return {k: bool(v) for k, v in out.items()}
