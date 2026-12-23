"""M14B-3b-2a mandatory entry work (the B3b-1 focused Repair 1 re-review's N-R1 and N-R2).

N-R1: a cut segment `X;` (X the complete non-ledger segment before it, plus the separator's first
character) can only finish as a repeat of X, so it is no M14B-2 rendering and fails the detail; the
ledger variant (ledger problems repeat in M14B-2) still parses.

N-R2: the open-domain branch of `_cut_may_follow` (`cut.startswith(known)`) is pinned by genuine
B2 renderings whose cut copies a prefix of the previous open-domain value beyond `item=`.

Offline: the real M14B-2 renderer over fabricated failures. No provider, cluster or Docker."""

from __future__ import annotations

import itertools

import pytest
from m14b2_fakes import IMAGES

from safeops.experiment.campaign import freeze as fz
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
from safeops.experiment.campaign.schedule import Role

ANCHOR = "f" * 64
POS = 7
PREFIX = "phase_a admission refused: "
SEP = rd.SEPARATOR
CRED = Failure(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, "reader")
HARNESS = Failure(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, "harness")
EXECUTOR = Failure(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED, "executor")
LEDGER = Failure(Check.LEDGER, Reason.ATTEMPT_UNRECONCILED)


def parse(text: str) -> rd.ParsedDetail:
    return rd.parse_refusal_detail(text, role=Role.PHASE_A, position=POS, anchor=ANCHOR)


def proves(text: str) -> bool:
    try:
        return rd.proves_cluster_credentials(parse(text))
    except rd.DetailError:
        return False


def cut_after(head: list[Failure], cut: str) -> str:
    """A cut detail whose complete segments end with `head` and whose cut segment is exactly
    `cut` (surface filler segments in front, within the committed repository-path bound)."""
    tail = SEP.join(f.render() for f in head) + SEP + cut
    room = rd.CUT_LENGTH - len(PREFIX) - len(tail)
    unit = len("[surface] surface_hash_mismatch item=a/0") + len(SEP)
    count = -(-room // (unit + 150))
    pad = room - count * unit
    sizes = [pad // count + (1 if i < pad % count else 0) for i in range(count)]
    fillers = [
        Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, f"a/{i}" + "a" * n)
        for i, n in enumerate(sizes)
    ]
    text = PREFIX + "".join(f.render() + SEP for f in fillers) + tail
    assert len(text) == rd.CUT_LENGTH, len(text)
    return text + rd.TRUNCATION


# --- N-R1 ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("x", [CRED, HARNESS, EXECUTOR])
def test_nr1_a_cut_complete_copy_plus_the_separators_first_character_fails(x) -> None:
    """`…; X; X;...`: the cut falls between the ';' and ' ' after a repeat of X."""
    text = cut_after([x], x.render() + SEP[0])
    assert text.endswith(x.render() + SEP + x.render() + ";" + rd.TRUNCATION)
    with pytest.raises(rd.DetailError, match="repeat"):
        parse(text)
    assert not proves(text)


def test_nr1_the_ledger_variant_still_parses() -> None:
    """Ledger problems repeat in M14B-2 (one per started attempt): `…; L; L;...` is genuine."""
    got = parse(cut_after([CRED, LEDGER], LEDGER.render() + SEP[0]))
    assert got.truncated and got.complete[-1] == LEDGER
    assert got.cut_segment == LEDGER.render() + ";"
    assert rd.proves_cluster_credentials(got)  # the complete credential segment before it


def test_nr1_a_non_repeat_cut_after_a_credential_still_parses() -> None:
    """The narrow rule touches only an exact copy plus ';': every other genuine cut is unchanged."""
    for cut in (
        "[cluster_credentials] cluster_credential_expired item=",
        "[ledger] attempt_unreconciled;",  # a complete ledger segment plus ';' after a credential
    ):
        got = parse(cut_after([HARNESS], cut))
        assert got.truncated and got.cut_segment == cut


def test_nr1_a_retained_d1_stop_detail_authorizes_nothing() -> None:
    """The focused review's exact probe D1 (now refused)."""
    text = cut_after([CRED], CRED.render() + ";")
    with pytest.raises(rd.DetailError):
        parse(text)


# --- N-R2 ----------------------------------------------------------------------------------------


def _detail(failures: list[Failure]) -> str:
    fs = tuple(sorted(failures, key=lambda f: (CHECK_ORDER.index(f.check), f.render())))
    return AdmissionDecision(
        AdmissionRole.PHASE_A, "s", ANCHOR, None, CredentialRule.VALID_UNEXPIRED, None, fs
    ).detail()


def test_nr2_the_reviews_genuine_image_lock_cut_parses() -> None:
    """The focused review's named case: a complete image_lock segment, then a cut copying its
    open-domain value beyond `item=`. Genuine B2 output; it must parse."""
    full = Failure(
        Check.IMAGE_LOCK, Reason.IMAGE_DIGEST_MISMATCH, "docker.io/library/postgres:16-alpine"
    )
    cut = "[image_lock] image_digest_mismatch item=docker.io/librar"
    got = parse(cut_after([full], cut))
    assert got.truncated and got.cut_segment == cut and got.complete[-1] == full
    assert not rd.proves_cluster_credentials(got)  # no complete credential segment


def test_nr2_genuine_open_domain_prefix_cuts_over_the_frozen_surface_parse() -> None:
    """Every genuine rendering over the frozen surface paths and image references whose cut
    copies a prefix of the previous open-domain value parses (the focused review's 36 cases)."""
    paths = sorted(fz.REQUIRED_SURFACE_PATHS)
    images = sorted(IMAGES)
    creds = [CRED, HARNESS, EXECUTOR]
    hits = set()
    for k in range(len(paths) + 1):
        for sub in itertools.combinations(paths, k):
            for check in (Check.IMAGE_LOCK, Check.IMAGES):
                fs = [Failure(Check.SURFACE, Reason.SURFACE_HASH_MISMATCH, p) for p in sub]
                fs += [Failure(check, Reason.IMAGE_DIGEST_MISMATCH, i) for i in images] + creds
                got = parse(_detail(fs))  # genuine output: never refused
                if got.truncated and got.complete and got.cut_segment:
                    last = got.complete[-1]
                    known = Failure(last.check, last.reason).render() + " item="
                    if last.render().startswith(got.cut_segment) and len(got.cut_segment) > len(
                        known
                    ):
                        hits.add(got.cut_segment)
    assert len(hits) >= 1  # the open-domain branch is exercised by real renderings
