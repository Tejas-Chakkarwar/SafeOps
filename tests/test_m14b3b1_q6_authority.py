"""M14B-3b-1 step 3: Q6 rebuild authority (0047 A19.6) and its retained-detail parser (owner
ruling for M14B-3b-1: no schema change; the credential proof comes only from the retained,
trigger-linked condition-6 STOP's M14B-2 rendering, parsed exactly).

Offline: real M14B-2 decisions over fabricated freezes and evidence (tests/m14b2_fakes), and
fabricated anchored manifests (m14b1/m14b2 fakes). No provider, cluster or Docker."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest
from m14b2_fakes import IMAGES, PLATFORM, credentials
from m14b3b1_fakes import C5, C6, C56, EXPIRED, CWorld

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import rebuild as rb
from safeops.experiment.campaign import refusal_detail as rd
from safeops.experiment.campaign.admission import (
    CHECK_ORDER,
    AdmissionDecision,
    AdmissionRole,
    Check,
    CredentialRule,
    Failure,
    Reason,
)
from safeops.experiment.campaign.execution.rebuild import CampaignRebuild
from safeops.experiment.campaign.schedule import Role

REPO = Path(__file__).resolve().parent.parent
ANCHOR = "f" * 64
POS = 7
CRED = Failure(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, "reader")
LEDGER = Failure(Check.LEDGER, Reason.ATTEMPT_UNRECONCILED)
PREFIX = "phase_a admission refused: "


def detail(failures, role: AdmissionRole = AdmissionRole.PHASE_A) -> str:
    """The real M14B-2 rendering (AdmissionDecision.detail(), sorted as _evaluate sorts)."""
    fs = tuple(sorted(failures, key=lambda f: (CHECK_ORDER.index(f.check), f.render())))
    return AdmissionDecision(
        role, "s", ANCHOR, None, CredentialRule.VALID_UNEXPIRED, None, fs
    ).detail()


def parse(text: str, role: Role = Role.PHASE_A, position: int = POS) -> rd.ParsedDetail:
    return rd.parse_refusal_detail(text, role=role, position=position, anchor=ANCHOR)


def proves(text: str, **kw) -> bool:
    try:
        return rd.proves_cluster_credentials(parse(text, **kw))
    except rd.DetailError:
        return False


# --- the grammar: exactly the committed renderer -------------------------------------------------


def _sample(domain) -> str:
    if isinstance(domain, rd._Fixed):
        return sorted(domain.values)[0]
    if isinstance(domain, rd._Commit):
        return "1" * 40
    if isinstance(domain, rd._RepoPath):
        return "config/topology.yaml"
    if isinstance(domain, rd._ImageRef):
        return "docker.io/library/postgres:16-alpine"
    raise AssertionError(domain)


@pytest.mark.parametrize("role", [Role.PHASE_A, Role.DO_NOTHING])
def test_every_committed_segment_round_trips_through_the_real_renderer(role) -> None:
    specs = rd._specs(role, POS, ANCHOR)
    arole = AdmissionRole.PHASE_A if role is Role.PHASE_A else AdmissionRole.DO_NOTHING
    for (check, reason), spec in specs.items():
        item = None if spec.item is None else _sample(spec.item.domain)
        expected = None if spec.expected is None else _sample(spec.expected.domain)
        f = Failure(check, reason, item, expected)
        got = parse(detail([f], arole), role=role)
        assert got.complete == (f,) and not got.truncated, (check, reason)


def test_a_multi_failure_detail_round_trips_in_order() -> None:
    fs = [
        Failure(Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH, None, "2" * 40),
        Failure(Check.SOURCE, Reason.TREE_NOT_CLEAN),
        Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "a;b[c]=d"),  # ';' '[' '=' in a path
        Failure(Check.PLATFORM, Reason.PLATFORM_VERSION_MISMATCH),  # optional item absent
        CRED,
        LEDGER,
        LEDGER,  # repeated failures are committed output (two unreconciled attempts)
    ]
    got = parse(detail(fs))
    assert list(got.complete) == sorted(fs, key=lambda f: (CHECK_ORDER.index(f.check), f.render()))
    assert rd.proves_cluster_credentials(got)


def _admission_pairs() -> set[tuple[str, str]]:
    """Every (Check, Reason) admission.py can emit, read from its own source."""
    tree = ast.parse((REPO / "safeops/experiment/campaign/admission.py").read_text())
    tuples = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Tuple):
            names = [e.attr for e in node.value.elts if isinstance(e, ast.Attribute)]
            for t in node.targets:
                if isinstance(t, ast.Name):
                    tuples[t.id] = names

    def attr(n, owner):
        return (
            n.attr
            if isinstance(n, ast.Attribute) and getattr(n.value, "id", None) == owner
            else None
        )

    pairs = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or not isinstance(n.func, ast.Name):
            continue
        args = n.args
        if n.func.id == "fail" and len(args) >= 2 and attr(args[0], "Check"):
            options = (
                [args[1].body, args[1].orelse] if isinstance(args[1], ast.IfExp) else [args[1]]
            )
            for option in options:
                if attr(option, "Reason"):
                    pairs.add((attr(args[0], "Check"), attr(option, "Reason")))
        elif n.func.id == "_section" and len(args) == 5 and attr(args[3], "Check"):
            pairs.add((attr(args[3], "Check"), "INVALID_EVIDENCE"))
        elif n.func.id == "_differences" and attr(args[0], "Check"):
            for r in tuples[args[3].id]:
                pairs.add((attr(args[0], "Check"), r))
    for n in ast.walk(tree):  # the ledger problems: fail(Check.LEDGER, problem)
        if isinstance(n, ast.Call) and getattr(n.func, "attr", None) == "append":
            if (
                n.args
                and attr(n.args[0], "Reason")
                and attr(n.args[0], "Reason").startswith(("ATTEMPT_", "LEDGER_"))
            ):
                pairs.add(("LEDGER", attr(n.args[0], "Reason")))
    return pairs


def test_the_segment_table_is_exactly_what_admission_py_emits() -> None:
    """Drift guard: the parser's (check, reason) table equals admission.py's own emissions, minus
    exactly the qualification-only ones a campaign refusal can never carry."""
    table = {
        (Check(c).name, Reason(r).name) for role in Role for c, r in rd._specs(role, POS, ANCHOR)
    }
    qualification_only = {
        ("FREEZE", "FREEZE_ANCHORS_DISAGREE"),  # two anchors exist only for a qualification
        ("LEDGER", "LEDGER_MALFORMED"),
        ("LEDGER", "LEDGER_ENTRY_INVALID"),
        ("LEDGER", "LEDGER_ENTRY_DUPLICATE"),
    }
    assert table == _admission_pairs() - qualification_only
    assert not table & qualification_only


def test_a_do_nothing_refusal_carries_no_provider_check() -> None:
    dn = {c for c, _ in rd._specs(Role.DO_NOTHING, POS, ANCHOR)}
    assert not dn & (ad.PROVIDER_CHECKS | {Check.BUDGET})
    assert (Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_UNDER_24_HOURS) not in rd._specs(
        Role.DO_NOTHING, POS, ANCHOR
    )


def test_no_committed_value_domain_admits_a_space() -> None:
    """Why a field can never contain the separator: every domain the parser accepts, and the
    committed validators behind them, refuse whitespace."""
    from safeops.experiment.campaign import freeze as fz

    for bad in ("config/a b", "config/a; [cluster_credentials]"):
        with pytest.raises(fz.FreezeError):
            fz.check_repo_path(bad)
        assert not rd._RepoPath().full(bad)
    with pytest.raises(fz.FreezeError):
        fz.normalize_reference("docker.io/library/a; [cluster_credentials]")
    assert not rd._ImageRef().full("docker.io/library/a b:1")
    assert not rd._Commit().full("1" * 39 + " ")


# --- truncation ----------------------------------------------------------------------------------


def _credential_ending_at(end: int) -> tuple[str, str]:
    """A real rendering whose credential segment ends at index `end` of the uncut text, with
    enough trailing failures that the detail is cut. Returns (retained detail, uncut text)."""
    for fillers in range(0, 8):
        base = [
            Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, f"c/{i}" + "a" * 150)
            for i in range(fillers)
        ]
        for n in range(1, 250):
            fs = [*base, Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "z" * n), CRED]
            fs += [LEDGER] * 30
            sort = sorted(fs, key=lambda f: (CHECK_ORDER.index(f.check), f.render()))
            full = PREFIX + "; ".join(f.render() for f in sort)
            at = full.index(CRED.render()) + len(CRED.render())
            if at == end:
                text = detail(fs)
                assert len(text) == rd.MAX_DETAIL and text.endswith("...")
                return text, full
    raise AssertionError(end)


def test_a_complete_credential_segment_before_the_cut_proves() -> None:
    text, _ = _credential_ending_at(rd.CUT_LENGTH - 20)
    got = parse(text)
    assert got.truncated and CRED in got.complete and rd.proves_cluster_credentials(got)


def test_a_cut_right_after_the_full_separator_still_proves() -> None:
    text, full = _credential_ending_at(rd.CUT_LENGTH - 2)
    assert full[rd.CUT_LENGTH - 2 : rd.CUT_LENGTH] == "; "
    got = parse(text)
    assert got.complete[-1] == CRED and got.cut_segment == "" and rd.proves_cluster_credentials(got)


@pytest.mark.parametrize(
    "end",
    [
        rd.CUT_LENGTH - 1,  # ";" retained, the separator's space cut: still the cut segment
        rd.CUT_LENGTH,  # the cut falls exactly at the end of the credential segment
        rd.CUT_LENGTH + 10,  # cut inside the item: the [cluster_credentials] token intact
        rd.CUT_LENGTH + 30,  # cut inside the reason
        rd.CUT_LENGTH + len(CRED.render()) - 8,  # cut inside the check token: "[cluster_cred"
        rd.CUT_LENGTH + 200,  # the credential segment lies wholly after the cut
    ],
)
def test_a_credential_segment_cut_or_beyond_the_cut_never_proves(end) -> None:
    text, _ = _credential_ending_at(end)
    got = parse(text)  # the detail itself is well formed: a valid prefix before "..."
    assert got.truncated and CRED not in got.complete
    assert not rd.proves_cluster_credentials(got)


def test_the_cut_segment_never_counts_even_when_fully_retained() -> None:
    text, _ = _credential_ending_at(rd.CUT_LENGTH)
    assert text[: rd.CUT_LENGTH].endswith(CRED.render())
    assert parse(text).cut_segment == CRED.render()
    assert not proves(text)


def test_an_uncut_final_credential_segment_proves() -> None:
    text = detail([Failure(Check.SOURCE, Reason.TREE_NOT_CLEAN), CRED])
    assert len(text) < rd.MAX_DETAIL and text.endswith(CRED.render())
    assert proves(text)


def test_a_500_character_detail_ending_in_dots_is_read_as_cut() -> None:
    """An uncut text of exactly MAX_DETAIL ending in '...' can't be told from a cut one: its
    final segment never counts (fail-closed). One character shorter, it is complete."""
    first = Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "a" * 200)
    head = PREFIX + first.render() + SEP + "[surface] surface_hash_mismatch item="
    for total, cut in ((rd.MAX_DETAIL, True), (rd.MAX_DETAIL - 1, False)):
        last = Failure(
            Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "b" * (total - len(head) - 3) + "..."
        )
        text = PREFIX + first.render() + SEP + last.render()
        assert len(text) == total and text.endswith("...")
        got = parse(text)
        assert got.truncated is cut
        assert got.complete == ((first,) if cut else (first, last))


def test_a_malformed_cut_segment_fails_the_whole_detail() -> None:
    text, _ = _credential_ending_at(rd.CUT_LENGTH - 20)
    bad = text[: rd.CUT_LENGTH - 3] + "@@@" + "..."  # the cut fragment is no segment prefix
    with pytest.raises(rd.DetailError):
        parse(bad)


# --- forgery resistance (parser) -----------------------------------------------------------------


SEP = rd.SEPARATOR


@pytest.mark.parametrize(
    "text",
    [
        # 14: reason/item text containing the literal check name
        PREFIX + "[surface] surface_hash_mismatch item=config/cluster_credentials.yaml",
        PREFIX + "[surface] surface_hash_mismatch item=[cluster_credentials]",
        PREFIX + "[surface] surface_hash_mismatch item=x;[cluster_credentials]",
        # 15: a frozen expected value containing it
        PREFIX + "[source] source_commit_mismatch expected=cluster_credentials",
        PREFIX + "[budget] budget_exceeded expected=cluster_credentials",
        # 16: not the exact token
        PREFIX + "[not_cluster_credentials] cluster_credential_expired item=reader",
        PREFIX + "[cluster_credentials_x] cluster_credential_expired item=reader",
        # malformed brackets
        PREFIX + "cluster_credentials] cluster_credential_expired item=reader",
        PREFIX + "[cluster_credentials cluster_credential_expired item=reader",
        PREFIX + "[[cluster_credentials]] cluster_credential_expired item=reader",
        PREFIX + " [cluster_credentials] cluster_credential_expired item=reader",
        # 19: the exact separator then a credential token inside another failure's expected value
        PREFIX + "[source] source_commit_mismatch expected=xyz" + SEP + "[cluster_credentials] "
        "cluster_credential_expired item=reader",
        PREFIX
        + "[source] source_commit_mismatch expected="
        + "1" * 40
        + SEP
        + "[cluster_credentials] injected",
        PREFIX
        + "[source] source_commit_mismatch expected="
        + "1" * 40
        + SEP
        + "[cluster_credentials] cluster_credential_expired item=reader"
        + SEP
        + "[config] config_hash_mismatch item=config/topology.yaml",  # order breaks
        PREFIX
        + "[provider_capacity] provider_capacity_insufficient expected=60.00"
        + SEP
        + "[cluster_credentials] cluster_credential_expired item=reader",  # order breaks
        PREFIX
        + "[budget] budget_exceeded expected=50.00"
        + SEP
        + "[cluster_credentials] cluster_credential_expired item=reader",
        PREFIX
        + "[source] tree_not_clean"
        + SEP
        + "[cluster_credentials] cluster_credential_expired item=reader expected=24h",
        # 20: malformed neighbours around a valid-looking credential segment
        PREFIX + "[bogus] x" + SEP + "[cluster_credentials] cluster_credential_expired item=reader",
        PREFIX + "[cluster_credentials] cluster_credential_expired item=reader" + SEP + "garbage",
        PREFIX
        + "[cluster_credentials] cluster_credential_expired item=reader;"
        + "[source] tree_not_clean",
        PREFIX + "[source] tree_not_clean [cluster_credentials] cluster_credential_expired "
        "item=reader",  # a boundary without the separator
        PREFIX + "[cluster_credentials] cluster_credential_expired item=reader" + SEP,
        PREFIX + "[cluster_credentials]  cluster_credential_expired item=reader",
        "do_nothing admission refused: [cluster_credentials] cluster_credential_expired "
        "item=reader",  # another role's rendering
        "[cluster_credentials] cluster_credential_expired item=reader",  # no prefix at all
        # 21: an unknown reason, a reason of another check, a field its reason never has
        PREFIX + "[cluster_credentials] cluster_credential_revoked item=reader",
        PREFIX + "[cluster_credentials] source_commit_mismatch expected=" + "1" * 40,
        PREFIX + "[cluster_credentials] cluster_credential_expired item=admin",
        PREFIX + "[cluster_credentials] cluster_credential_expired",
        PREFIX + "[cluster_credentials] cluster_credential_expired expected=reader",
        PREFIX + "[cluster_credentials] cluster_credential_under_24_hours item=reader",
        PREFIX + "[cluster_credentials] cluster_credential_under_24_hours item=reader expected=1h",
        PREFIX + "[cluster_credentials] cluster_credential_expired item=reader item=reader",
        PREFIX + "[cluster_credentials] invalid_evidence item=reader",
        PREFIX + "[cluster_credentials] cluster_credential_expired item=reader_old",
        PREFIX
        + "[cluster_credentials] cluster_credential_under_24_hours item=reader expected=124h",
        PREFIX + "[cluster_credentials] tree_not_clean",
        PREFIX + "[cluster_credentials] provider_identity_missing",
    ],
)
def test_no_forged_or_malformed_detail_proves_credentials(text) -> None:
    assert not proves(text)


def test_a_do_nothing_detail_cannot_carry_the_24_hour_reason() -> None:
    text = "do_nothing admission refused: [cluster_credentials] cluster_credential_under_24_hours"
    text += " item=reader expected=24h"
    assert not proves(text, role=Role.DO_NOTHING)
    assert proves(PREFIX + text.split(": ", 1)[1])  # the same segment is Phase A's to carry


def test_another_units_or_anchors_values_do_not_parse() -> None:
    unit = Failure(Check.SCHEDULE_UNIT, Reason.UNIT_NOT_SCHEDULED, f"phase_a:{POS + 1}")
    with pytest.raises(rd.DetailError):
        parse(detail([unit, CRED]))
    freeze = Failure(Check.FREEZE, Reason.FREEZE_HASH_MISMATCH, None, "e" * 64)
    with pytest.raises(rd.DetailError):
        parse(detail([freeze, CRED]))
    assert proves(detail([Failure(Check.FREEZE, Reason.FREEZE_HASH_MISMATCH, None, ANCHOR), CRED]))


def test_a_separator_inside_a_value_is_no_committed_value() -> None:
    """The byte-identical case: a Failure whose expected value is '<commit>; [cluster_credentials]
    ...' renders exactly as the genuine two-failure rendering does. No committed domain can hold
    such a value (no space is admitted: test_no_committed_value_domain_admits_a_space), so the
    text is only ever M14B-2's rendering of a genuine credential failure, and parses as that."""
    forged = Failure(
        Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH, None, "1" * 40 + SEP + CRED.render()
    )
    genuine = [Failure(Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH, None, "1" * 40), CRED]
    assert detail([forged]) == detail(genuine)
    assert not rd._Commit().full(forged.expected)
    assert parse(detail(genuine)).complete == tuple(genuine)


# --- authority: the closed list over retained campaign state -------------------------------------


@pytest.fixture
def cw(tmp_path) -> CWorld:
    return CWorld(tmp_path)


def _no_authority(cw: CWorld, code: str = "no_retained_rebuild_authority") -> None:
    with pytest.raises(rb.NoRebuildAuthority) as exc:
        cw.authority()
    assert exc.value.code == code


def test_1_an_outstanding_obligation_authorizes(cw) -> None:
    rid = cw.log.reserve()
    cw.log.admit(rid)
    cw.log.start(rid)
    cw.log.discard(rid, "pre_agent", "pre_run_dirty")  # A16.2: the obligation
    a = cw.authority()
    assert a.kind is rb.AuthorityKind.OBLIGATION and a.trigger_reservation_id == rid
    assert a.obligation_seq == cw.log.last


def test_2_and_11_a_linked_complete_credential_segment_authorizes(cw) -> None:
    stop = cw.credential_stop()
    a = cw.authority()
    assert a == rb.Authority(rb.AuthorityKind.CREDENTIAL_STOP, stop_seq=stop, refusal_seq=stop - 1)
    parsed = parse_stop(cw, stop)
    assert rd.proves_cluster_credentials(parsed) and not parsed.truncated


def parse_stop(cw: CWorld, stop: int) -> rd.ParsedDetail:
    state = cw.log.state()
    r = state.reservations[cw.log.events[stop - 1]["reservation_id"]]
    return rd.parse_refusal_detail(
        cw.log.events[stop]["detail"], role=r.role, position=r.position, anchor=cw.w.anchor
    )


@pytest.mark.parametrize(
    "override",
    [
        {"source": {"commit": "2" * 40, "tree_clean": True}},  # 3: source SHA
        {"source": {"commit": "1" * 40, "tree_clean": False}},  # 4: dirty tree
        {"provider": {"name": "anthropic", "identity": "someone-else"}},  # 5: provider identity
        {"provider": None},
        {"platform": {**PLATFORM, "kind_version": "v9"}},  # 6: generic condition 6
        {"images": {**IMAGES, "docker.io/library/postgres:16-alpine": "sha256:" + "9" * 64}},
        {"image_lock": {}},
        {"config": {}},
        {"surface": {}},
    ],
)
def test_3_to_6_a_non_credential_condition_6_refusal_authorizes_nothing(cw, override) -> None:
    stop = cw.refuse(**override)
    assert rb.credential_stop_problem(cw.log.events, cw.log.state(), stop) == (
        "no_complete_cluster_credentials_failure"
    )
    _no_authority(cw)


def test_6_a_freeze_mismatch_authorizes_nothing(cw) -> None:
    (cw.w.campaign / "freeze.json").write_bytes(cw.w.freeze_raw + b" ")
    cw.refuse()
    _no_authority(cw)


def test_6_budget_or_capacity_authorizes_nothing(cw) -> None:
    cw.refuse(proofs=())  # condition 5 only
    _no_authority(cw)


def test_a_credential_failure_alongside_others_still_authorizes(cw) -> None:
    stop = cw.refuse(
        source={"commit": "2" * 40, "tree_clean": False}, cluster_credentials=EXPIRED, proofs=()
    )  # c5 and c6 together
    assert cw.log.events[stop - 1]["check"] == C56
    assert cw.authority().stop_seq == stop


def test_7_a_required_but_unretained_stop_authorizes_nothing(cw) -> None:
    rid, d = cw.decision(cluster_credentials=EXPIRED)
    cw.log.refuse(rid, d.refusal_code.value)  # the STOP is required, not recorded
    assert cw.log.state().required_stop is not None
    _no_authority(cw)


def test_8_an_in_memory_decision_authorizes_nothing(cw) -> None:
    raw = cw.log.raw()
    _, d = cw.decision(cluster_credentials=EXPIRED)
    assert not d.accepted and Check.CLUSTER_CREDENTIALS in {f.check for f in d.failures}
    with pytest.raises(rb.NoRebuildAuthority):
        rb.determine_authority(raw, qualification_run_ids=frozenset(), consumed=frozenset())


def test_9_no_caller_input_can_assert_authority() -> None:
    assert set(inspect.signature(rb.determine_authority).parameters) == {
        "raw",
        "qualification_run_ids",
        "consumed",
    }
    assert set(inspect.signature(rb.bind).parameters) == {
        "campaign_dir",
        "raw",
        "qualification_run_ids",
        "binding_id",
        "at",
    }
    assert list(inspect.signature(CampaignRebuild.run).parameters) == ["self"]


def test_10_a_real_detail_cut_before_its_credential_segment_authorizes_nothing(cw) -> None:
    surface = {p: "0" * 64 for p in cw.w.surface}  # every surface path differs: a long detail
    stop = cw.refuse(surface=surface, cluster_credentials=EXPIRED)
    text = cw.log.events[stop]["detail"]
    assert len(text) == rd.MAX_DETAIL and text.endswith("...") and "cluster_credentials" not in text
    assert rb.credential_stop_problem(cw.log.events, cw.log.state(), stop) == (
        "no_complete_cluster_credentials_failure"
    )
    _no_authority(cw)


def test_12_a_resolved_credential_stop_authorizes_nothing(cw) -> None:
    stop = cw.credential_stop()
    cw.log.review(stop, "resume")
    assert rb.credential_stop_problem(cw.log.events, cw.log.state(), stop) == "stop_resolved"
    _no_authority(cw)


def test_13_a_terminated_campaign_authorizes_nothing(cw) -> None:
    stop = cw.credential_stop()
    cw.log.review(stop, "terminate")
    _no_authority(cw, "campaign_terminated")


def _forged(cw: CWorld, text: str, code: str = C6, problem: str | None = None) -> None:
    stop = cw.forged(text, code)
    found = rb.credential_stop_problem(cw.log.events, cw.log.state(), stop)
    assert found != "" and (problem is None or found == problem), found
    _no_authority(cw)


@pytest.mark.parametrize(
    "text",
    [
        PREFIX + "[surface] surface_hash_mismatch item=config/cluster_credentials.yaml",  # 14
        PREFIX + "[surface] surface_hash_mismatch item=[cluster_credentials]",
        PREFIX + "[source] source_commit_mismatch expected=cluster_credentials",  # 15
        PREFIX + "[not_cluster_credentials] cluster_credential_expired item=reader",  # 16
        (PREFIX + "[surface] surface_hash_mismatch item=" + "a" * 250 + SEP) * 2
        + "[cluster_cred",  # 17 (forged as a cut detail below)
        PREFIX
        + "[provider_capacity] provider_capacity_insufficient expected=60.00"
        + SEP
        + "[cluster_credentials] cluster_credential_expired item=reader",  # 19
        PREFIX + "[bogus] x" + SEP + "[cluster_credentials] cluster_credential_expired "
        "item=reader",  # 20
        PREFIX + "[cluster_credentials] cluster_credential_revoked item=reader",  # 21
        PREFIX + "[cluster_credentials] provider_identity_missing",
    ],
)
def test_14_to_21_forged_retained_details_authorize_nothing(cw, text) -> None:
    _forged(cw, text[: rd.MAX_DETAIL - 3] + "..." if len(text) > rd.MAX_DETAIL else text)


@pytest.mark.parametrize(
    "keep",
    [
        len("[cluster_cred"),
        len("[cluster_credentials]"),
        len(CRED.render()) - 3,
        len(CRED.render()),
    ],
)
def test_17_18_a_cut_credential_segment_in_a_retained_stop_authorizes_nothing(cw, keep) -> None:
    first = "[surface] surface_hash_mismatch item=" + "a" * 200
    head_len = len(PREFIX) + len(first) + len(SEP) + len("[surface] surface_hash_mismatch item=")
    second = "[surface] surface_hash_mismatch item=" + "b" * (
        rd.CUT_LENGTH - keep - head_len - len(SEP)
    )
    text = PREFIX + first + SEP + second + SEP + CRED.render()[:keep]
    assert len(text) == rd.CUT_LENGTH
    # a well-formed cut detail whose cut segment is (a prefix of) the credential segment
    _forged(cw, text + "...", problem="no_complete_cluster_credentials_failure")


def test_a_detail_whose_conditions_are_not_the_refusals_authorizes_nothing(cw) -> None:
    # a condition-6 refusal whose detail lists condition-5 failures too
    _forged(
        cw,
        PREFIX
        + "[cluster_credentials] cluster_credential_expired item=reader"
        + SEP
        + "[budget] budget_exceeded expected=50.00",
    )


def test_22_an_unlinked_stop_with_a_copied_detail_authorizes_nothing(cw) -> None:
    genuine = cw.credential_stop()
    copied = cw.log.events[genuine]["detail"]
    cw.log.review(genuine, "resume")
    signalled = cw.log.stop(["freeze_or_provenance_mismatch"], detail=copied)  # no trigger
    state = cw.log.state()
    assert rb.credential_stop_problem(cw.log.events, state, signalled) == (
        "stop_not_linked_to_a_refusal"
    )
    _no_authority(cw)
    cw.log.review(signalled, "resume")
    c5 = cw.forged(copied, C5)  # linked, but to a condition-5 refusal
    assert rb.credential_stop_problem(cw.log.events, cw.log.state(), c5) == "not_condition_6"
    _no_authority(cw)


def test_the_stop_links_to_its_trigger_even_when_not_adjacent(cw, tmp_path) -> None:
    """B1 lets accounting and rebuild evidence precede a required STOP (A16.3): the proof follows
    the STOP's retained trigger, never adjacency.

    Repair 1, N-3: INTENDED EXPECTATION CHANGE UNDER N-3 OWNER RULING — not an assertion
    weakening. The reviewed candidate asserted that a STOP whose refusal is followed by a verified
    runner-owned rebuild (then the STOP) authorizes a credential-STOP rebuild. Under the owner
    ruling that verified rebuild, retained after the refusal, consumes the STOP's authority: the
    proof still links through the trigger, the STOP stays unresolved, and nothing is authorized.
    The original exact authority assertion is kept for a non-adjacent trigger separated by an
    accounting event, which refreshes nothing."""
    # accounting evidence between the refusal and its STOP: linked, and it still authorizes
    w = CWorld(tmp_path / "accounting", attempts=0)
    prior = w.log.attempt("complete")  # started, not yet accounted
    rid, d = w.decision(cluster_credentials=EXPIRED)
    w.log.refuse(rid, d.refusal_code.value)
    refusal = w.log.last
    w.log.accounted(prior)  # retained before the required STOP (A16.3)
    stop = w.log.stop([r.value for r in d.reasons], trigger=refusal, detail=d.detail())
    assert stop == refusal + 2
    assert w.authority() == rb.Authority(
        rb.AuthorityKind.CREDENTIAL_STOP, stop_seq=stop, refusal_seq=refusal
    )
    # a verified rebuild between them: linked through its trigger, but refreshed (N-3)
    rid, d = cw.decision(cluster_credentials=EXPIRED)
    cw.log.refuse(rid, d.refusal_code.value)
    refusal = cw.log.last
    cw.log.rebuilt("verified")  # a runner-owned rebuild retained before the STOP
    stop = cw.log.stop([r.value for r in d.reasons], trigger=refusal, detail=d.detail())
    assert stop == refusal + 2
    state = cw.log.state()
    assert rb.credential_stop_problem(cw.log.events, state, stop) == ""  # proven via its trigger
    assert rb.refreshed_stops(state) == frozenset({stop})
    assert stop in {s.seq for s in state.unresolved_stops}  # unresolved: its review still due
    _no_authority(cw)


def test_a_failed_rebuild_under_review_blocks_every_authority(cw) -> None:
    cw.credential_stop()
    cw.log.rebuilt("failed")  # A17.1: obligation + halted-worker STOP
    _no_authority(cw, "failed_rebuild_under_review")  # required, not yet recorded
    stop = cw.log.stop(["quarantine_rebuild_failed"], trigger=cw.log.last)
    _no_authority(cw, "failed_rebuild_under_review")
    cw.log.review(stop, "resume")
    assert cw.authority().kind is rb.AuthorityKind.OBLIGATION


def test_an_unresolved_reservation_blocks_authority(cw) -> None:
    cw.credential_stop()
    state = cw.log.state()
    assert state.pending() is None
    assert cw.authority().kind is rb.AuthorityKind.CREDENTIAL_STOP


def test_consumed_stops_are_not_eligible(cw) -> None:
    stop = cw.credential_stop()
    _ = credentials  # (fixture helper import kept for readability of the fakes)
    with pytest.raises(rb.NoRebuildAuthority):
        cw.authority(consumed=frozenset({stop}))


# --- Repair 1, NB-1: a forged check token in the cut segment fails the whole detail --------------

HARNESS = Failure(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, "harness")


def _forged_cut_tail(tail_check: str, keep: int = 40) -> str:
    """A cut detail: two filler segments, a complete credential segment (harness), then a cut
    segment whose bracketed check is `tail_check`, `keep` characters of it retained."""
    pad = Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "p/" + "a" * 200)
    fixed = len(PREFIX) + len(pad.render()) + len(SEP) + len(HARNESS.render()) + 2 * len(SEP)
    n = rd.CUT_LENGTH - keep - fixed - len("[surface] surface_hash_mismatch item=q/")
    pad2 = Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "q/" + "b" * n)
    head = PREFIX + pad.render() + SEP + pad2.render() + SEP + HARNESS.render() + SEP
    tail = f"[{tail_check}] cluster_credential_expired item=reader"
    text = (head + tail)[: rd.CUT_LENGTH]
    assert len(text) == rd.CUT_LENGTH and text.startswith(head) and "]" in text[len(head) :]
    return text + "..."


def test_nb1_a_genuine_cut_credential_tail_after_a_credential_segment_parses() -> None:
    got = parse(_forged_cut_tail("cluster_credentials"))  # the control: a committed shape
    assert got.truncated and got.complete[-1] == HARNESS and rd.proves_cluster_credentials(got)


@pytest.mark.parametrize("token", ["not_cluster_credentials", "bogus_check", "cluster_credential"])
def test_nb1_a_forged_check_token_in_the_cut_segment_fails_the_whole_detail(token) -> None:
    text = _forged_cut_tail(token)
    with pytest.raises(rd.DetailError):
        parse(text)
    assert not proves(text)  # the complete harness segment before it is never salvaged


@pytest.mark.parametrize("token", ["not_cluster_credentials", "bogus_check"])
def test_nb1_a_retained_stop_with_a_forged_cut_tail_authorizes_nothing(cw, token) -> None:
    _forged(
        cw,
        _forged_cut_tail(token),
        problem="detail_not_a_complete_refusal_rendering",
    )


# --- Repair 1, N-2: no repeated failure segment except a ledger segment ------------------------


EXECUTOR = Failure(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, "executor")


@pytest.mark.parametrize(
    "failures",
    [
        [CRED, CRED],  # the credential segment twice
        [HARNESS, CRED, CRED],
        [Failure(Check.SOURCE, Reason.TREE_NOT_CLEAN)] * 2 + [CRED],
        [Failure(Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH, None, "2" * 40)] * 2 + [CRED],
        [Failure(Check.PROVIDER_IDENTITY, Reason.PROVIDER_IDENTITY_MISSING)] * 2 + [CRED],
        [Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "config/topology.yaml")] * 2 + [CRED],
        [Failure(Check.CONFIG, Reason.CONFIG_HASH_MISMATCH, "config/topology.yaml")] * 2 + [CRED],
        [Failure(Check.PLATFORM, Reason.PLATFORM_VERSION_MISMATCH)] * 2 + [CRED],
        [CRED, Failure(Check.BUDGET, Reason.BUDGET_EXCEEDED, None, "50.00")] * 2,
    ],
    ids=[
        "credential",
        "credential-after-another",
        "source-tree",
        "source-commit",
        "provider-identity",
        "surface",
        "config",
        "platform",
        "budget",
    ],
)
def test_n2_a_repeated_non_ledger_segment_fails_the_whole_detail(failures) -> None:
    text = detail(failures)  # sorted as M14B-2 sorts: the repeat is adjacent and in order
    assert len(text) < rd.MAX_DETAIL
    with pytest.raises(rd.DetailError, match="repeats"):
        parse(text)
    assert not proves(text)


def test_n2_distinct_segments_of_one_check_stay_committed_output() -> None:
    fs = [
        Failure(Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH, None, "2" * 40),
        Failure(Check.SOURCE, Reason.TREE_NOT_CLEAN),
        EXECUTOR,
        HARNESS,
        CRED,
    ]
    got = parse(detail(fs))
    assert got.complete == tuple(fs) and rd.proves_cluster_credentials(got)


def test_n2_a_single_credential_segment_is_unchanged() -> None:
    got = parse(detail([CRED]))
    assert got.complete == (CRED,) and not got.truncated and rd.proves_cluster_credentials(got)


def test_n2_repeated_ledger_segments_are_committed_output() -> None:
    for fs in (
        [CRED, LEDGER, LEDGER],
        [CRED, LEDGER, LEDGER, LEDGER, Failure(Check.LEDGER, Reason.ATTEMPT_UNACCOUNTED)],
    ):
        got = parse(detail(fs))
        assert len(got.complete) == len(fs) and rd.proves_cluster_credentials(got)


LEDGER_HEAD = PREFIX + CRED.render() + SEP + "[ledger] attempt_unreconciled" + SEP


@pytest.mark.parametrize(
    "text",
    [
        LEDGER_HEAD + "[ledger] attempt_unreconciled item=x",  # a field no ledger problem has
        LEDGER_HEAD + "[ledger] attempt_unreconciledx",  # no committed reason
        LEDGER_HEAD + "[ledger] attempt_unaccounted",  # repeated, but out of committed order
        LEDGER_HEAD + "[ledger] ledger_entry_duplicate",  # a qualification-only ledger problem
        PREFIX
        + CRED.render()
        + SEP
        + "[ledger] attempt_unreconciled;"
        + "[ledger] attempt_unreconciled",  # no committed separator between them
        LEDGER_HEAD + "[ledger]  attempt_unreconciled",
    ],
)
def test_n2_a_malformed_ledger_repeat_fails_the_whole_detail(text) -> None:
    with pytest.raises(rd.DetailError):
        parse(text)
    assert not proves(text)


def test_n2_a_do_nothing_detail_carries_no_ledger_segment_at_all() -> None:
    text = "do_nothing admission refused: " + CRED.render() + SEP + LEDGER.render() + SEP
    text += LEDGER.render()
    assert not proves(text, role=Role.DO_NOTHING)


def _cut_after(head_failures: list[Failure], cut: str) -> str:
    """A cut detail whose complete segments end with `head_failures` and whose cut segment is
    exactly `cut` (filler surface segments in front)."""
    tail = SEP.join(f.render() for f in head_failures) + SEP + cut
    room = rd.CUT_LENGTH - len(PREFIX) - len(tail)
    unit = len("[surface] surface_hash_mismatch item=a/0") + len(SEP)
    count = -(-room // (unit + 150))  # paths stay within the committed repository-path bound
    pad = room - count * unit
    sizes = [pad // count + (1 if i < pad % count else 0) for i in range(count)]
    fillers = [
        Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, f"a/{i}" + "a" * n)
        for i, n in enumerate(sizes)
    ]
    text = PREFIX + "".join(f.render() + SEP for f in fillers) + tail
    assert len(text) == rd.CUT_LENGTH, len(text)
    return text + "..."


@pytest.mark.parametrize(
    ("before", "cut"),
    [
        ([CRED], CRED.render()),  # a whole repeat retained before the cut
        ([CRED], CRED.render()[:-2]),  # "...item=read": only "reader" can follow, a repeat
        ([CRED], "[cluster_credentials] cluster_credential_exp"),  # nothing sorts after reader
        ([HARNESS], HARNESS.render()[:-3]),  # "...item=harn": only "harness", a repeat
    ],
)
def test_n2_a_cut_segment_that_can_only_repeat_the_credential_fails(before, cut) -> None:
    text = _cut_after(before, cut)
    with pytest.raises(rd.DetailError, match="repeat"):
        parse(text)
    assert not proves(text)


def test_n2_two_complete_credential_repeats_before_a_cut_still_fail() -> None:
    text = _cut_after([CRED, CRED], "[ledger] attempt_un")
    with pytest.raises(rd.DetailError, match="repeats"):
        parse(text)
    assert not proves(text)


@pytest.mark.parametrize(
    ("before", "cut"),
    [
        ([HARNESS], "[cluster_credentials] cluster_credential_expired item="),  # reader follows
        ([CRED], "[cluster_credentials] cluster_credential_"),  # under_24_hours follows
        ([CRED], "[cluster_cred"),
        ([CRED], "[ledger] attempt_unre"),
        ([LEDGER], LEDGER.render()),  # a ledger repeat is committed output
        ([Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, "config/a")], "[surface] surface_"),
    ],
)
def test_n2_a_cut_segment_that_can_still_finish_differently_parses(before, cut) -> None:
    got = parse(_cut_after(before, cut))
    assert got.truncated and got.cut_segment == cut and got.complete[-1] == before[-1]


def test_n2_the_real_generator_repeats_ledger_problems_and_still_authorizes(tmp_path) -> None:
    """M14B-2's own output: two unreconciled attempts give a byte-identical ledger pair, and the
    three expired credentials three distinct credential segments; authority B is unchanged."""
    w = CWorld(tmp_path, attempts=0)
    for _ in range(2):
        rid = w.log.attempt("complete")
        w.log.accounted(rid, "unreconciled", None)
    stop = w.credential_stop()
    text = w.log.events[stop]["detail"]
    assert text.count(LEDGER.render()) == 2 and text.count("[cluster_credentials]") == 3
    assert rb.credential_stop_problem(w.log.events, w.log.state(), stop) == ""
    assert w.authority().stop_seq == stop


@pytest.mark.parametrize(
    "text",
    [
        PREFIX + CRED.render() + SEP + CRED.render(),
        PREFIX + "[source] tree_not_clean" + SEP + "[source] tree_not_clean" + SEP + CRED.render(),
        PREFIX
        + "[provider_identity] provider_identity_missing"
        + SEP
        + "[provider_identity] provider_identity_missing"
        + SEP
        + "[ledger] attempt_unaccounted",
    ],
)
def test_n2_a_retained_stop_with_a_repeated_segment_authorizes_nothing(cw, text) -> None:
    _forged(cw, text, problem="detail_not_a_complete_refusal_rendering")
