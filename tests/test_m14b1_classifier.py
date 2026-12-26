"""M14B-1: the new M14 production modules are classified on purpose by the frozen 0033 §20.3
invalidation classifier (decision 0047 §18 item 16), never by its fail-closed default and never by
a test allowlist. Offline; no git, no cluster."""

from __future__ import annotations

from pathlib import Path

import pytest

from safeops.experiment.qualification import invalidation as V
from safeops.experiment.qualification.protocol import FAMILY_ORDER

REPO_ROOT = Path(__file__).resolve().parent.parent

# Every production module of the campaign package, written out literally: M14B-1's, then the
# M14B-2 control plane's (admission, evidence, freeze, money), then M14B-3a's pure qualification
# and durable-evidence modules (qualification, durable, reconciliation), then M14B-3b-1's
# (opening, rebuild, refusal_detail), then M14B-4a-2's do-nothing record family (do_nothing_record),
# under the same package rule. The execution subpackage
# (campaign/execution/) is pinned in test_m14b3a_classifier.
CAMPAIGN_MODULES = (
    "safeops/experiment/campaign/__init__.py",
    "safeops/experiment/campaign/admission.py",
    "safeops/experiment/campaign/do_nothing_record.py",  # M14B-4a-2, the same package rule
    "safeops/experiment/campaign/durable.py",
    "safeops/experiment/campaign/evidence.py",
    "safeops/experiment/campaign/freeze.py",
    "safeops/experiment/campaign/manifest.py",
    "safeops/experiment/campaign/money.py",
    "safeops/experiment/campaign/opening.py",
    "safeops/experiment/campaign/oplock.py",  # M14B-3b-2a, the same package rule
    "safeops/experiment/campaign/population.py",
    "safeops/experiment/campaign/qualification.py",
    "safeops/experiment/campaign/rebuild.py",
    "safeops/experiment/campaign/reconciliation.py",
    "safeops/experiment/campaign/refusal_detail.py",
    "safeops/experiment/campaign/schedule.py",
    "safeops/experiment/campaign/state.py",
)
ANALYSIS_MODULES = ("safeops/analysis/cold_cache.py", "safeops/analysis/fisher.py")


def _one(path: str, old: str | None = "x = 1\n", new: str | None = "x = 2\n") -> V.Reason:
    (reason,) = V.classify(V.FileChange(path, old, new))
    return reason


def test_the_literal_module_list_is_the_whole_campaign_package() -> None:
    on_disk = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "safeops/experiment/campaign").glob("*.py")
    )
    assert on_disk == sorted(CAMPAIGN_MODULES)


@pytest.mark.parametrize("path", CAMPAIGN_MODULES)
@pytest.mark.parametrize(("old", "new"), [("x = 1\n", "x = 2\n"), (None, "x = 1\n"), ("x\n", None)])
def test_every_campaign_module_is_a_shared_surface_for_c1_to_c4(path, old, new) -> None:
    reason = _one(path, old, new)
    assert reason.families == frozenset(FAMILY_ORDER) == frozenset({"C1", "C2", "C3", "C4"})
    assert reason.why == "shared surface: the M14 campaign evidence core"
    assert V.affected([V.FileChange(path, old, new)]).families == frozenset(FAMILY_ORDER)


@pytest.mark.parametrize("path", ANALYSIS_MODULES)
def test_the_analysis_primitives_keep_their_existing_intentional_rule(path) -> None:
    reason = _one(path)
    assert reason.families == frozenset()
    assert reason.why == ("code M11C never exercised: the provider ledger, cost and analysis (§A1)")


def test_the_new_rule_is_the_only_campaign_entry_and_anchored_to_the_package() -> None:
    entries = [
        *(p for p, _ in V.SHARED_SURFACES),
        *(p for p, _ in V.NEVER_EXERCISED),
        *(p for p, _, _ in V.FAMILY_SURFACES),
        *V.COMPONENT_SURFACES,
    ]
    assert [p for p in entries if "campaign" in p] == ["safeops/experiment/campaign/*"]
    assert _one("safeops/experiment/campaignx.py").why == "unclassified: fail closed to shared"
    assert _one("safeops/experiment/runner.py").families == frozenset()  # unchanged neighbour


def test_the_whole_candidate_change_set_invalidates_every_family() -> None:
    changes = [V.FileChange(p, None, "x = 1\n") for p in (*CAMPAIGN_MODULES, *ANALYSIS_MODULES)]
    result = V.affected(changes)
    assert result.families == frozenset(FAMILY_ORDER)
    assert {r.path for r in result.reasons if r.families} == set(CAMPAIGN_MODULES)
