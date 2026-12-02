"""The canonical proposal signature, the five-run partition, the dispersion statistic and the
repeat count `k` (decision 0031 §13-§16).

- A completed non-valid-action run's signature is its stored `proposal_status`, exactly.
- A valid action's signature is ("valid_action", type, target.kind, target.ns, target.name,
  params as sorted-key JSON with fixed separators). Nothing else enters: no prose, confidence,
  evidence, prerequisites, latency, tokens, outcomes, gate or cost.
- `provider_failure` never completes and is never a signature.

The partition of the five signatures selects `k`: all identical -> 5, 4/1 -> 7, anything less
stable -> 10 (the owner-set ceiling). V = 1 - sum(p_i^2) is reported beside it, descriptively.
This module computes; it chooses nothing. M10C applies it to the five real selected runs.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from fractions import Fraction

from safeops.enums import ProposalStatus

PILOT_SAMPLE_SIZE = 5
K_BY_PARTITION = {(5,): 5, (4, 1): 7}
K_CEILING = 10


class SignatureError(ValueError):
    """Not a completed run, or a provider failure: it has no proposal signature."""


def canonical_params(params: dict) -> str:
    return json.dumps(
        params, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def proposal_signature(record) -> str | tuple:
    if record.discarded:
        raise SignatureError(f"run {record.run_id} is discarded: no proposal signature")
    status = record.proposal_status
    if status is None:
        raise SignatureError(f"run {record.run_id} has no proposal_status")
    if status == ProposalStatus.PROVIDER_FAILURE:
        raise SignatureError("provider_failure never completes and is never a signature")
    if status != ProposalStatus.VALID_ACTION:
        return str(status)
    action = record.proposal.recommended_action
    return (
        "valid_action",
        str(action.type),
        action.target.kind,
        action.target.ns,
        action.target.name,
        canonical_params(action.params),
    )


def partition(signatures: Sequence) -> tuple[int, ...]:
    """The class sizes of identical signatures, largest first."""
    return tuple(sorted(Counter(signatures).values(), reverse=True))


def dispersion(signatures: Sequence) -> Fraction:
    """Gini-Simpson V = 1 - sum(p_i^2), exactly."""
    n = len(signatures)
    if n == 0:
        raise ValueError("no signatures")
    return 1 - sum(Fraction(c, n) ** 2 for c in Counter(signatures).values())


def k_for(signatures: Sequence) -> int:
    if len(signatures) != PILOT_SAMPLE_SIZE:
        raise ValueError(f"the k rule is defined for exactly {PILOT_SAMPLE_SIZE} signatures")
    return K_BY_PARTITION.get(partition(signatures), K_CEILING)


def variance_report(records: Sequence) -> dict:
    """For the final selected five: their signatures, partition, V and the rule's k."""
    signatures = [proposal_signature(r) for r in records]
    v = dispersion(signatures)
    return {
        "run_ids": [r.run_id for r in records],
        "signatures": [list(s) if isinstance(s, tuple) else s for s in signatures],
        "partition": list(partition(signatures)),
        "statistic": "Gini-Simpson V = 1 - sum(p_i^2) over canonical proposal signatures",
        "V": float(v),
        "V_exact": f"{v.numerator}/{v.denominator}",
        "k": k_for(signatures),
        "rule": "decision 0031 §14: 5 identical -> 5; 4/1 -> 7; otherwise -> 10",
    }
