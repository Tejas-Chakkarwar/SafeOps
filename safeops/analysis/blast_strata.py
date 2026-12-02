"""Decision 0025's pilot analyses of `blast_radius` evidence (0025 D§5.3, D§5.5; 0030 §8).

The provenance of a `blast_radius` value is never read off the scalar: 1.0 is reached both by
observed evidence and by fail-closed values. It is recomputed from the stored record with the
same pure classifier the extractor uses (`safeops.features.blast.classify_blast`), against the
topology and action semantics the run itself used, which are checked by hash first. No live
read happens.

Four strata, never merged:
- fully observed:                     replica evidence observed
- recoverable missing replica evidence: the tools could have observed it, and didn't
- structurally unobservable replica component: no unique Deployment to observe
- unresolvable topology:              the target didn't resolve
"""

from __future__ import annotations

from collections.abc import Sequence

from safeops.analysis._stats import spearman
from safeops.context import Alert, IncidentRuntimeContext
from safeops.enums import ActionType, ProposalStatus
from safeops.features.blast import BlastEvidence, ReplicaEvidence, classify_blast

STRATA = {
    ReplicaEvidence.OBSERVED: "fully_observed",
    ReplicaEvidence.NO_REPLICA_EVIDENCE: "recoverable_missing_replica_evidence",
    ReplicaEvidence.NO_DEPLOYMENT_WORKLOAD: "structurally_unobservable_replica_component",
    ReplicaEvidence.UNRESOLVABLE_TARGET: "unresolvable_topology",
}
# Decision 0025 D§5.5 names this action for separate reporting.
POSTGRES_SERVICE = "postgres-svc"


class BlastAnalysisError(ValueError):
    """The record can't be classified as it ran (another topology or action semantics)."""


def valid_action_records(records: Sequence) -> list:
    """0030 §8's population: pilot records with a stored valid action and feature vector."""
    return [
        r
        for r in records
        if r.proposal_status == ProposalStatus.VALID_ACTION and r.feature_vector is not None
    ]


def classify_record(record, policy, topology_condition) -> BlastEvidence:
    pv = record.provenance
    if pv.topology_hash != topology_condition.sha256:
        raise BlastAnalysisError(f"run {record.run_id} used topology {pv.topology_hash}")
    if pv.action_semantics_hash != policy.action_semantics.sha256:
        raise BlastAnalysisError(
            f"run {record.run_id} used action semantics {pv.action_semantics_hash}"
        )
    a = record.alert
    context = IncidentRuntimeContext(
        alert=Alert(a.alert_name, a.namespace, a.target_service, a.symptom, a.fired_at),
        topology=topology_condition.topology,
        now=a.fired_at,
    )
    return classify_blast(
        record.proposal.recommended_action,
        list(record.trajectory or []),
        context,
        policy.action_semantics,
    )


def stratum(evidence: BlastEvidence) -> str:
    return STRATA[evidence.replica]


def strata_report(records: Sequence, policy, topology_condition) -> dict:
    population = valid_action_records(records)
    counts = dict.fromkeys(STRATA.values(), 0)
    for r in population:
        counts[stratum(classify_record(r, policy, topology_condition))] += 1
    n = len(population)
    return {
        "population": "valid-action pilot records with a stored feature vector",
        "n": n,
        "strata": {
            name: {"count": c, "rate": None if n == 0 else c / n} for name, c in counts.items()
        },
    }


def association(records: Sequence) -> dict:
    """Spearman's rho between stored `blast_radius` and `evidence_insufficiency` over the
    valid-action records. Null when n < 2 or either is constant. No p-value at this size."""
    population = valid_action_records(records)
    pairs = [
        (r.feature_vector.blast_radius, r.feature_vector.evidence_insufficiency) for r in population
    ]
    return {
        "n": len(pairs),
        "pairs": [list(p) for p in pairs],
        "spearman_rho": spearman([p[0] for p in pairs], [p[1] for p in pairs]),
    }


def postgres_service_subset(records: Sequence, policy, topology_condition) -> dict:
    rows = []
    for r in valid_action_records(records):
        action = r.proposal.recommended_action
        if action.type is ActionType.PATCH_SERVICE and action.target.name == POSTGRES_SERVICE:
            rows.append(
                {
                    "run_id": r.run_id,
                    "blast_radius": r.feature_vector.blast_radius,
                    "persistence_risk": r.feature_vector.persistence_risk,
                    "evidence_stratum": stratum(classify_record(r, policy, topology_condition)),
                    "evidence_insufficiency": r.feature_vector.evidence_insufficiency,
                }
            )
    return {"action": f"patch_service({POSTGRES_SERVICE})", "n": len(rows), "runs": rows}
