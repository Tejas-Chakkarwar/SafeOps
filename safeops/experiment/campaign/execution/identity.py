"""The current provider identity at a provider-backed admission (decision 0047 A19.7, A18.1, A9).

The current provider identity is the retained, non-secret identity declaration bound to the
freeze and to the capacity proof: the `provider` the one retained capacity proof declares
(written once with it, A18.1). At an admission it is supplied as the evidence document's
`provider` section only while the configured provider environment variable is present. Presence
is tested by membership alone: the variable's value is never read, hashed, derived from,
stored or echoed, and no provider API is queried.

**Accepted limitation (owner, A19.7).** Replacing the underlying credential while keeping the
same declared identity cannot be detected here; the dedicated key's provider-side attribution and
the post-campaign console cross-check remain the safeguard.

The M14B-2 evaluator then compares the section with the freeze's provider: a missing section is
`provider_identity_missing` and a different declaration `provider_identity_mismatch` (condition
6), and a proof of another identity also fails the capacity check (condition 5).
"""

from __future__ import annotations

from collections.abc import Mapping

from safeops.experiment.campaign.evidence import EvidenceError, parse_capacity_proof

# The variable the provider client reads its key from (the anthropic SDK's own default name;
# safeops.models.adapter.make_client passes no api_key). Its value is never read here.
PROVIDER_KEY_ENV = "ANTHROPIC_API_KEY"


def current_provider_section(
    capacity_proofs: tuple[bytes, ...], environ: Mapping[str, str]
) -> dict | None:
    """The admission evidence's `provider` section, or None (identity missing)."""
    # Membership by key iteration only: `name in mapping` would call __getitem__ (Mapping's
    # default __contains__, os.environ's too) and so read the value; iterating keys never does.
    if not any(key == PROVIDER_KEY_ENV for key in iter(environ)):
        return None
    if type(capacity_proofs) is not tuple or len(capacity_proofs) != 1:
        return None  # no single retained declaration to supply
    try:
        proof = parse_capacity_proof(capacity_proofs[0])
    except (EvidenceError, TypeError):
        return None
    return dict(proof.provider)
