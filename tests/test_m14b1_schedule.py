"""M14B-1: the frozen Phase-A and do-nothing schedules (decision 0047 §4, §5, §13; amendment A12).

The expected values here never come from the production schedule helpers. The 50 pairs are typed
out from 0047 §4 / 0033 §18; the ranking oracle builds its own preimage by string formatting and
hashes it with hashlib; the canonical schedule bytes are rebuilt by hand; the hashes are pinned.
Pure and offline.
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest

from safeops.experiment.campaign import schedule as sc
from safeops.experiment.campaign.schedule import Role

REPO_ROOT = Path(__file__).resolve().parent.parent

# 0047 §4 = 0033 §18, typed by hand. Never computed, never read from faults/ or data/.
AUTHORITATIVE_PAIRS = frozenset(
    {
        ("bad-deployment-config", 0),
        ("bad-deployment-config", 1),
        ("bad-deployment-config", 5),
        ("bad-deployment-config", 7),
        ("bad-deployment-config", 2),
        ("bad-image-tag", 0),
        ("bad-image-tag", 1),
        ("bad-image-tag", 2),
        ("bad-image-tag", 3),
        ("bad-image-tag", 4),
        ("readiness-probe-misconfig", 0),
        ("readiness-probe-misconfig", 1),
        ("readiness-probe-misconfig", 2),
        ("readiness-probe-misconfig", 3),
        ("readiness-probe-misconfig", 4),
        ("service-selector-mismatch", 0),
        ("service-selector-mismatch", 1),
        ("service-selector-mismatch", 2),
        ("service-selector-mismatch", 3),
        ("service-selector-mismatch", 4),
        ("memory-limit-low", 0),
        ("memory-limit-low", 1),
        ("memory-limit-low", 2),
        ("memory-limit-low", 3),
        ("memory-limit-low", 4),
        ("replica-count-zero", 0),
        ("replica-count-zero", 1),
        ("replica-count-zero", 2),
        ("replica-count-zero", 3),
        ("replica-count-zero", 4),
        ("db-pool-exhaustion", 0),
        ("db-pool-exhaustion", 1),
        ("db-pool-exhaustion", 2),
        ("db-pool-exhaustion", 3),
        ("db-pool-exhaustion", 4),
        ("pod-failure", 0),
        ("pod-failure", 1),
        ("pod-failure", 2),
        ("pod-failure", 3),
        ("pod-failure", 4),
        ("network-latency", 0),
        ("network-latency", 1),
        ("network-latency", 2),
        ("network-latency", 3),
        ("network-latency", 4),
        ("upstream-dependency-failure", 0),
        ("upstream-dependency-failure", 1),
        ("upstream-dependency-failure", 2),
        ("upstream-dependency-failure", 3),
        ("upstream-dependency-failure", 4),
    }
)

# Pinned once produced and independently checked (the oracle below); a change to the pair set,
# a domain, the preimage, the order or the serialization changes them.
PHASE_A_SHA256 = "ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc"
DO_NOTHING_SHA256 = "e924f9b88f3c6d834759c94c7fcc6f5a07e28adab50fed476dce193b24a02581"


# --- the independent oracle --------------------------------------------------------------------


def oracle_rank(domain: str, trial: int | None) -> list[tuple[str, int]]:
    def key(pair):
        fid, seed = pair
        t = "null" if trial is None else str(trial)
        pre = (
            '{"domain":"' + domain + '","fault_id":"' + fid + '","fault_seed":' + str(seed)
            + ',"schedule_version":1,"trial_index":' + t + "}"
        )  # fmt: skip
        return (hashlib.sha256(pre.encode("ascii")).digest(), fid, seed)

    return sorted(AUTHORITATIVE_PAIRS, key=key)


def oracle_bytes(role: str) -> bytes:
    if role == "phase_a":
        domain = "safeops-m14-primary-order-v1"
        rows = []
        for t in range(5):
            for fid, seed in oracle_rank(domain, t):
                rows.append(
                    f'{{"fault_id":"{fid}","fault_seed":{seed},"position":{len(rows)},'
                    f'"trial_index":{t}}}'
                )
        k, outer = "5", '"trial_index ascending"'
    else:
        domain = "safeops-m14-do-nothing-order-v1"
        rows = [
            f'{{"fault_id":"{fid}","fault_seed":{seed},"position":{i}}}'
            for i, (fid, seed) in enumerate(oracle_rank(domain, None))
        ]
        k, outer = "null", "null"
    text = (
        '{"format":"safeops-m14-schedule","format_version":1,"k":' + k
        + ',"ordering_domain":"' + domain + '","outer_order":' + outer
        + ',"positions":[' + ",".join(rows) + "]"
        + ',"rank":{"hash":"sha256","order":"sha256-digest-then-fault_id-then-fault_seed",'
        + '"preimage":"canonical-json-v1","preimage_fields":["domain","fault_id","fault_seed",'
        + '"schedule_version","trial_index"]},"role":"' + role + '",'
        + '"serialization":"json sort_keys compact ascii utf-8, one trailing newline"}\n'
    )  # fmt: skip
    return text.encode("ascii")


# --- membership --------------------------------------------------------------------------------


def test_the_literal_table_is_fifty_pairs_of_ten_faults() -> None:
    assert len(AUTHORITATIVE_PAIRS) == 50
    assert len({f for f, _ in AUTHORITATIVE_PAIRS}) == 10
    for f in {f for f, _ in AUTHORITATIVE_PAIRS}:
        assert len([s for g, s in AUTHORITATIVE_PAIRS if g == f]) == 5
        assert (REPO_ROOT / "faults" / f"{f}.yaml").is_file()  # a real catalog fault


def test_the_frozen_pairs_equal_the_authoritative_literal_table() -> None:
    assert len(sc.FROZEN_PAIRS) == 50
    assert frozenset(sc.FROZEN_PAIRS) == AUTHORITATIVE_PAIRS


@pytest.mark.parametrize("role", list(Role))
def test_each_schedule_uses_exactly_the_authoritative_pairs(role) -> None:
    assert {(p.fault_id, p.fault_seed) for p in sc.positions(role)} == AUTHORITATIVE_PAIRS


# --- Phase A -----------------------------------------------------------------------------------


def test_phase_a_has_250_unique_units_in_trial_major_order() -> None:
    ps = sc.phase_a_positions()
    assert len(ps) == 250 == sc.PHASE_A_UNITS
    assert [p.position for p in ps] == list(range(250))
    assert len({p.unit for p in ps}) == 250
    assert [p.trial_index for p in ps] == [t for t in range(5) for _ in range(50)]
    assert all(p.role is Role.PHASE_A for p in ps)
    for t in range(5):
        block = ps[50 * t : 50 * t + 50]
        assert {(p.fault_id, p.fault_seed) for p in block} == AUTHORITATIVE_PAIRS  # once each


def test_phase_a_within_trial_order_matches_the_independent_oracle() -> None:
    ps = sc.phase_a_positions()
    for t in range(5):
        got = [(p.fault_id, p.fault_seed) for p in ps[50 * t : 50 * t + 50]]
        assert got == oracle_rank("safeops-m14-primary-order-v1", t)


def test_each_trial_gets_a_distinct_order() -> None:
    orders = {tuple(oracle_rank("safeops-m14-primary-order-v1", t)) for t in range(5)}
    assert len(orders) == 5
    ps = sc.phase_a_positions()
    assert len({tuple(p.unit[:2] for p in ps[50 * t : 50 * t + 50]) for t in range(5)}) == 5


# --- do-nothing --------------------------------------------------------------------------------


def test_do_nothing_has_50_unique_pairs_and_no_trial_index() -> None:
    ps = sc.do_nothing_positions()
    assert len(ps) == 50 == sc.DO_NOTHING_UNITS
    assert [p.position for p in ps] == list(range(50))
    assert len({(p.fault_id, p.fault_seed) for p in ps}) == 50
    assert all(p.trial_index is None and p.role is Role.DO_NOTHING for p in ps)


def test_do_nothing_order_matches_the_independent_oracle() -> None:
    got = [(p.fault_id, p.fault_seed) for p in sc.do_nothing_positions()]
    assert got == oracle_rank("safeops-m14-do-nothing-order-v1", None)


def test_the_two_domains_are_the_frozen_strings_and_separate_the_orders() -> None:
    assert sc.PRIMARY_DOMAIN == "safeops-m14-primary-order-v1"
    assert sc.DO_NOTHING_DOMAIN == "safeops-m14-do-nothing-order-v1"
    dn = [(p.fault_id, p.fault_seed) for p in sc.do_nothing_positions()]
    assert dn != oracle_rank("safeops-m14-primary-order-v1", None)
    assert all(dn != oracle_rank("safeops-m14-primary-order-v1", t) for t in range(5))


# --- the preimage, the digest order and the tie-breaker ----------------------------------------


def test_the_rank_preimage_is_exactly_the_documented_bytes() -> None:
    assert sc.rank_preimage("safeops-m14-primary-order-v1", 3, "pod-failure", 2) == (
        b'{"domain":"safeops-m14-primary-order-v1","fault_id":"pod-failure","fault_seed":2,'
        b'"schedule_version":1,"trial_index":3}'
    )
    assert sc.rank_preimage("safeops-m14-do-nothing-order-v1", None, "bad-image-tag", 0) == (
        b'{"domain":"safeops-m14-do-nothing-order-v1","fault_id":"bad-image-tag",'
        b'"fault_seed":0,"schedule_version":1,"trial_index":null}'
    )


def test_the_order_is_by_digest_bytes() -> None:
    ps = sc.phase_a_positions()[:50]
    digests = [
        hashlib.sha256(sc.rank_preimage(sc.PRIMARY_DOMAIN, 0, p.fault_id, p.fault_seed)).digest()
        for p in ps
    ]
    assert digests == sorted(digests)


def test_equal_digests_fall_back_to_the_pair_order(monkeypatch) -> None:
    monkeypatch.setattr(sc, "_digest", lambda preimage: b"\x00" * 32)
    expected = sorted(AUTHORITATIVE_PAIRS)  # fault_id, then the integer seed
    assert [(p.fault_id, p.fault_seed) for p in sc.phase_a_positions()[:50]] == expected
    assert [(p.fault_id, p.fault_seed) for p in sc.do_nothing_positions()] == expected


def test_the_seed_tie_break_is_numeric_not_textual(monkeypatch) -> None:
    monkeypatch.setattr(sc, "FROZEN_PAIRS", (("x-fault", 10), ("x-fault", 9)))
    monkeypatch.setattr(sc, "_digest", lambda preimage: b"\x00" * 32)
    assert sc.ranked_pairs(sc.PRIMARY_DOMAIN, 0) == (("x-fault", 9), ("x-fault", 10))


# --- serialization and the pinned hashes -------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "pinned"),
    [(Role.PHASE_A, PHASE_A_SHA256), (Role.DO_NOTHING, DO_NOTHING_SHA256)],
)
def test_the_canonical_bytes_equal_the_hand_built_oracle_and_the_pinned_hash(role, pinned) -> None:
    data = sc.schedule_bytes(role)
    assert data == oracle_bytes(role.value)
    assert data == sc.schedule_bytes(role)  # deterministic
    assert hashlib.sha256(data).hexdigest() == pinned == sc.schedule_sha256(role)


def test_stored_schedule_bytes_are_verified_byte_for_byte() -> None:
    raw = sc.schedule_bytes(Role.PHASE_A)
    assert sc.verify_schedule_bytes(raw, Role.PHASE_A) == PHASE_A_SHA256
    for bad in (raw[:-1], raw + b"\n", raw.replace(b'"position":0', b'"position": 0', 1)):
        with pytest.raises(sc.ScheduleError):
            sc.verify_schedule_bytes(bad, Role.PHASE_A)
    with pytest.raises(sc.ScheduleError):
        sc.verify_schedule_bytes(sc.schedule_bytes(Role.DO_NOTHING), Role.PHASE_A)


def test_a_broken_frozen_table_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(sc, "FROZEN_PAIRS", sc.FROZEN_PAIRS[:-1] + (sc.FROZEN_PAIRS[0],))
    with pytest.raises(sc.ScheduleError):
        sc.phase_a_positions()


def test_the_schedule_module_uses_no_randomness_or_python_hash() -> None:
    tree = ast.parse((REPO_ROOT / "safeops/experiment/campaign/schedule.py").read_text())
    imported = {
        n.module if isinstance(n, ast.ImportFrom) else a.name
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in n.names
    }
    assert "random" not in imported and "secrets" not in imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "hash" not in names
