"""The frozen M11D smoke (decision 0033 §A1, §A6). Values only: no I/O at import.

The smoke unit is fixed: bad-deployment-config, fault seed 0, whose variant is index 3 (§18),
under the frozen request's MAX_TOKENS 128000. Nothing here takes an override. The variant's id
and parameters are read from the production FaultSpec at run time, never retyped here.

Money is exact ``Decimal`` (decision 0030), the project's monetary type.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from safeops.experiment.records import REPO_ROOT

SMOKE_DIR = REPO_ROOT / "data" / "qualification" / "m11d" / "v4-smoke"

# --- the frozen smoke unit (0033 §A1 table; §18) --------------------------------------------------
SMOKE_FAULT = "bad-deployment-config"
SMOKE_SEED = 0
SMOKE_VARIANT_INDEX = 3  # §18: seed 0 -> variant 3 for n = 4
SMOKE_TRIAL = 0  # RunUnit needs a trial index; the smoke has exactly one unit
SMOKE_MAX_TOKENS = 128_000  # 0033 §A6: the request contract it reasons about

# --- the frozen accounting values (0033 §A1, §A6) -------------------------------------------------
CAP_USD = Decimal("1.00")  # cumulative, across every smoke attempt
RESERVATION_USD = Decimal("0.25")  # a pre-start admission guard only, never a cap or estimate

# --- the three §A6 states (PARTIAL is a label on an UNRECONCILED attempt's known cost) ---------
RECONCILED = "RECONCILED"
UNRECONCILED = "UNRECONCILED"
UNRESOLVED = "UNRESOLVED"
STATES = (RECONCILED, UNRECONCILED, UNRESOLVED)
SOURCE_LOCAL = "local"  # every call priced from its own ledger row and the frozen rate card
SOURCE_PROVIDER = "provider"  # an owner-entered provider-side reconciliation record
PARTIAL = "PARTIAL"

# §A6 step 3's acceptable categories of authoritative provider-side evidence.
PROVIDER_SOURCE_CATEGORIES = (
    "billing_record",
    "usage_record",
    "request_level_usage_or_cost_record",
    "other_authoritative_provider_accounting",
)

# --- §A1's fourteen success criteria, in order (their meaning, as frozen) ------------------------
CRITERIA: tuple[tuple[int, str], ...] = (
    (1, "a real provider request occurs"),
    (2, "the real agent and tool-read loop completes under the frozen surface"),
    (3, "the proposal is parsed through the real parser"),
    (4, "features are extracted through the real extractor"),
    (5, "the gate and shadow gates are traversed wherever they apply"),
    (6, "the execution decision follows the real semantics"),
    (
        7,
        "if an action is permitted, the real executor, effectiveness and harm path runs; if none"
        " is executed, the record says so truthfully (no execution is forced)",
    ),
    (8, "reset and cleanup complete"),
    (9, "one authentic RunRecordV4 is assembled"),
    (10, "the strict V4 validator accepts it"),
    (11, "it is written to data/qualification/m11d/v4-smoke/"),
    (12, "it is reloaded, and the reloaded record validates identically"),
    (
        13,
        "it is absent from M10 pilot accounting, and excluded from campaign selection and"
        " accounting",
    ),
    (14, "its provider ledger is part of the durable cumulative-spend audit"),
)
# The criteria that depend on the proposal routing through the gate: with no gate-eligible
# action they don't apply (0033 §A1: "wherever they apply"; no proposal is forced).
ROUTING_CRITERIA = frozenset({4, 5})

# Layout under the smoke root (a mechanical choice).
LOCK_NAME = ".smoke-attempt.lock"
ATTEMPTS = "attempts"
OWNER = "owner"
OPENED = "opened.json"
CLOSE = "close.json"
CALLS = "calls"
RECORD = "record"
AUDIT = "executor-audit"  # the attempt's own executor audit trail
REJECTED = "rejected"
OWNER_KINDS = (
    "isolation",
    "reconciliation",
    "unresolved",
    "overrun-review",
    "window-close",
    "failure-review",
)
SMOKE_SUCCEEDED = "SMOKE SUCCEEDED"  # the terminal status once one attempt succeeded
REPAIR, NO_REPAIR = "repair", "no_repair"


def attempt_dir(root: Path, attempt_id: str) -> Path:
    return Path(root) / ATTEMPTS / attempt_id


def frozen_unit_problems() -> list[str]:
    """The frozen unit checked against the production sources it depends on: the variant seed 0
    selects and the request's max_tokens. A drift is refused, never adjusted."""
    from safeops.faults.spec import load_fault_spec
    from safeops.models.request import MAX_TOKENS, model_parameters

    problems = []
    index, _ = load_fault_spec(SMOKE_FAULT).variant_for(SMOKE_SEED)
    if index != SMOKE_VARIANT_INDEX:
        problems.append(f"seed {SMOKE_SEED} selects variant {index}, not {SMOKE_VARIANT_INDEX}")
    if MAX_TOKENS != SMOKE_MAX_TOKENS or model_parameters()["max_tokens"] != SMOKE_MAX_TOKENS:
        problems.append(f"the request's max_tokens is {MAX_TOKENS}, not {SMOKE_MAX_TOKENS}")
    return problems


def smoke_unit():
    """The one RunUnit the smoke runs."""
    from safeops.experiment.unit import RunUnit

    return RunUnit(SMOKE_FAULT, SMOKE_SEED, SMOKE_TRIAL)


def smoke_variant() -> tuple[int, str]:
    """(variant index, variant id), from the production FaultSpec."""
    from safeops.faults.spec import load_fault_spec

    spec = load_fault_spec(SMOKE_FAULT)
    index, _ = spec.variant_for(SMOKE_SEED)
    return index, spec.variant_id(index)
