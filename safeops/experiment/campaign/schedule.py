"""The frozen campaign schedules (decision 0047 §4, §5, §13; amendment A12).

Pure and deterministic: standard library only, no randomness, no I/O.

**Membership.** The 50 `(fault_id, fault_seed)` pairs are 0047 §4's table, which restates 0033
§18's. They are written out below as literals, never derived, regenerated or read from fault
specs or retained evidence.

**Order.** Phase A is `trial_index = 0, 1, 2, 3, 4` in that order (outer), and inside each trial
index the same 50 pairs ranked by SHA-256 (inner). The do-nothing block is the 50 pairs ranked
the same way under its own domain, with no trial index; it runs after Phase A.

**The rank preimage** (version 1) of one pair is the canonical JSON object

    {"domain": <ordering domain>, "fault_id": <fault id>, "fault_seed": <int>,
     "schedule_version": 1, "trial_index": <int, or null for do-nothing>}

serialized with sorted keys, separators `,` and `:`, ASCII only (`ensure_ascii`), no NaN, and
encoded as UTF-8. JSON string quoting makes every field boundary unambiguous. The rank key is
`(sha256(preimage).digest(), fault_id, fault_seed)`: digest bytes first, then the pair itself as
a deterministic total tie-breaker, so the order never depends on digests being distinct.

**The canonical schedule document** of a role is one JSON object (sorted keys, the same
separators, ASCII) plus one newline. Its SHA-256 is the schedule hash a later freeze records.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import StrEnum

from safeops.experiment.unit import RunUnit

SCHEDULE_FORMAT = "safeops-m14-schedule"
SCHEDULE_VERSION = 1
PRIMARY_DOMAIN = "safeops-m14-primary-order-v1"  # 0047 §13
DO_NOTHING_DOMAIN = "safeops-m14-do-nothing-order-v1"  # 0047 amendment A12
K = 5  # 0047 §4; 0031's M10C outcome amendment
RANK_PREIMAGE = "canonical-json-v1"
RANK_ORDER = "sha256-digest-then-fault_id-then-fault_seed"
PREIMAGE_FIELDS = ("domain", "fault_id", "fault_seed", "schedule_version", "trial_index")

# 0047 §4 (= 0033 §18), row for row, seeds in the table's own order. Never computed.
FROZEN_SEEDS: tuple[tuple[str, tuple[int, ...]], ...] = (
    ("bad-deployment-config", (0, 1, 5, 7, 2)),
    ("bad-image-tag", (0, 1, 2, 3, 4)),
    ("readiness-probe-misconfig", (0, 1, 2, 3, 4)),
    ("service-selector-mismatch", (0, 1, 2, 3, 4)),
    ("memory-limit-low", (0, 1, 2, 3, 4)),
    ("replica-count-zero", (0, 1, 2, 3, 4)),
    ("db-pool-exhaustion", (0, 1, 2, 3, 4)),
    ("pod-failure", (0, 1, 2, 3, 4)),
    ("network-latency", (0, 1, 2, 3, 4)),
    ("upstream-dependency-failure", (0, 1, 2, 3, 4)),
)
FROZEN_PAIRS: tuple[tuple[str, int], ...] = tuple(
    (fault_id, seed) for fault_id, seeds in FROZEN_SEEDS for seed in seeds
)
PHASE_A_UNITS = len(FROZEN_PAIRS) * K  # 250
DO_NOTHING_UNITS = len(FROZEN_PAIRS)  # 50


class ScheduleError(ValueError):
    """A schedule (or schedule bytes) that is not the frozen one."""


class Role(StrEnum):
    """Campaign-only roles (never in safeops.enums; 0047 §5, §11)."""

    PHASE_A = "phase_a"
    DO_NOTHING = "do_nothing"


DOMAIN_OF = {Role.PHASE_A: PRIMARY_DOMAIN, Role.DO_NOTHING: DO_NOTHING_DOMAIN}


@dataclass(frozen=True)
class Position:
    """One planned schedule position. `trial_index` is None exactly for do-nothing."""

    role: Role
    position: int
    fault_id: str
    fault_seed: int
    trial_index: int | None

    @property
    def unit(self) -> tuple[str, int, int | None]:
        return (self.fault_id, self.fault_seed, self.trial_index)


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("utf-8")


def rank_preimage(domain: str, trial_index: int | None, fault_id: str, fault_seed: int) -> bytes:
    """Version 1's exact rank preimage (module docstring)."""
    return _canonical(
        {
            "domain": domain,
            "fault_id": fault_id,
            "fault_seed": fault_seed,
            "schedule_version": SCHEDULE_VERSION,
            "trial_index": trial_index,
        }
    )


def _digest(preimage: bytes) -> bytes:
    return hashlib.sha256(preimage).digest()


def rank_key(
    domain: str, trial_index: int | None, fault_id: str, fault_seed: int
) -> tuple[bytes, str, int]:
    return (_digest(rank_preimage(domain, trial_index, fault_id, fault_seed)), fault_id, fault_seed)


def ranked_pairs(domain: str, trial_index: int | None) -> tuple[tuple[str, int], ...]:
    return tuple(sorted(FROZEN_PAIRS, key=lambda p: rank_key(domain, trial_index, p[0], p[1])))


def _check_frozen_pairs() -> None:
    if len(FROZEN_PAIRS) != 50 or len(set(FROZEN_PAIRS)) != 50:
        raise ScheduleError("the frozen fault/seed table is not 50 distinct pairs")
    for fault_id, seed in FROZEN_PAIRS:
        RunUnit(fault_id, seed, 0)  # the unit grammar every other path uses


def phase_a_positions() -> tuple[Position, ...]:
    _check_frozen_pairs()
    out: list[Position] = []
    for trial in range(K):  # outer order: trial_index 0, 1, 2, 3, 4
        for fault_id, seed in ranked_pairs(PRIMARY_DOMAIN, trial):
            out.append(Position(Role.PHASE_A, len(out), fault_id, seed, trial))
    return tuple(out)


def do_nothing_positions() -> tuple[Position, ...]:
    _check_frozen_pairs()
    return tuple(
        Position(Role.DO_NOTHING, i, fault_id, seed, None)
        for i, (fault_id, seed) in enumerate(ranked_pairs(DO_NOTHING_DOMAIN, None))
    )


def positions(role: Role) -> tuple[Position, ...]:
    if role is Role.PHASE_A:
        return phase_a_positions()
    if role is Role.DO_NOTHING:
        return do_nothing_positions()
    raise ScheduleError(f"unknown role {role!r}")


def schedule_document(role: Role) -> dict:
    """The strict versioned representation of one role's frozen schedule."""
    rows = []
    for p in positions(role):
        row = {"position": p.position, "fault_id": p.fault_id, "fault_seed": p.fault_seed}
        if role is Role.PHASE_A:
            row["trial_index"] = p.trial_index
        rows.append(row)
    return {
        "format": SCHEDULE_FORMAT,
        "format_version": SCHEDULE_VERSION,
        "role": role.value,
        "ordering_domain": DOMAIN_OF[role],
        "k": K if role is Role.PHASE_A else None,
        "outer_order": "trial_index ascending" if role is Role.PHASE_A else None,
        "rank": {
            "preimage": RANK_PREIMAGE,
            "preimage_fields": list(PREIMAGE_FIELDS),
            "hash": "sha256",
            "order": RANK_ORDER,
        },
        "serialization": "json sort_keys compact ascii utf-8, one trailing newline",
        "positions": rows,
    }


def schedule_bytes(role: Role) -> bytes:
    return _canonical(schedule_document(role)) + b"\n"


def schedule_sha256(role: Role) -> str:
    return hashlib.sha256(schedule_bytes(role)).hexdigest()


def verify_schedule_bytes(raw: bytes, role: Role) -> str:
    """The SHA-256 of `raw` if it is exactly the frozen schedule of `role`, else ScheduleError.
    A stored schedule is never trusted: it is compared byte for byte with the regenerated one."""
    expected = schedule_bytes(role)
    if raw != expected:
        raise ScheduleError(f"the {role.value} schedule bytes are not the frozen schedule")
    return hashlib.sha256(raw).hexdigest()
