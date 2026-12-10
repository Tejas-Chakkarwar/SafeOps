"""M14B-2: every new or modified control-plane module is classified by the frozen 0033 §20.3
invalidation classifier's existing `campaign/*` rule to C1-C4 for all ten faults, with no change
to the classifier (decision 0047 §18 item 16). Offline; no git, no cluster."""

from __future__ import annotations

import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

B2_NEW = (
    "safeops/experiment/campaign/admission.py",
    "safeops/experiment/campaign/evidence.py",
    "safeops/experiment/campaign/freeze.py",
    "safeops/experiment/campaign/money.py",
)
B2_MODIFIED = (
    "safeops/experiment/campaign/manifest.py",
    "safeops/experiment/campaign/state.py",
)
TEN_FAULTS = {
    "bad-deployment-config",
    "bad-image-tag",
    "readiness-probe-misconfig",
    "service-selector-mismatch",
    "memory-limit-low",
    "replica-count-zero",
    "db-pool-exhaustion",
    "pod-failure",
    "network-latency",
    "upstream-dependency-failure",
}


@pytest.mark.parametrize("path", B2_NEW + B2_MODIFIED)
@pytest.mark.parametrize(("old", "new"), [("x = 1\n", "x = 2\n"), (None, "x = 1\n")])
def test_every_b2_module_invalidates_c1_to_c4(path, old, new) -> None:
    (reason,) = V.classify(V.FileChange(path, old, new))
    assert reason.families == frozenset(FAMILY_ORDER) == frozenset({"C1", "C2", "C3", "C4"})
    assert reason.why == "shared surface: the M14 campaign evidence core"


def test_the_whole_b2_change_requalifies_all_ten_faults() -> None:
    result = V.affected([V.FileChange(p, None, "x = 1\n") for p in B2_NEW + B2_MODIFIED])
    assert result.families == frozenset(FAMILY_ORDER)
    assert set(result.requalified_faults) == TEN_FAULTS
    assert len(result.requalified_faults) == 10
