"""The Q6 retained-detail parser (decision 0047 A19.6; M14B-3b-1 owner ruling: no schema change).

**Why it exists, and its only use.** Committed M14B-2 retains no per-check classification: an
`admission_refused` event's `check` holds only the refusal's condition code. A19.6 lets a retained,
unresolved condition-6 STOP authorize a physical rebuild only when its retained admission failure
includes the cluster-credential check, and that authority must be provable from retained evidence
after a restart. The owner ruling for M14B-3b-1 therefore proves it from the one retained place
that names individual failed checks: the STOP's `detail`, which M14B-2's `admit` built from the
refusal's own decision, `AdmissionDecision.detail()`. This module proves what M14B-2 retained; it
is not an admission engine, re-runs no admission, reads no environment and is used for nothing
else (rebuild.py's credential-STOP authority).

**The committed grammar parsed, exactly** (admission.py):
- `detail()` = `"<role> admission refused: "` + `"; ".join(f.render() for f in failures)`, where
  the failures are sorted by `(CHECK_ORDER.index(check), render())`, bounded by `_bounded`: a text
  longer than MAX_DETAIL (500) is cut to its first 497 characters plus `"..."`;
- `Failure.render()` = `"[<check>] <reason>"`, then `" item=<item>"` if an item is set, then
  `" expected=<expected>"` if an expected value is set.

**Fields.** Every (check, reason) pair M14B-2 can emit for a campaign role (Phase A, do-nothing),
with exactly the item and expected value it emits there, is the table `_specs` (a test pins it to
admission.py's own `fail` calls). An item or expected value must match the committed value domain
it comes from: a frozen repository path (freeze.check_repo_path), a normalized image reference
(freeze.normalize_reference), a fixed frozen name (credential, platform field, configuration path,
schedule key), the campaign's own retained freeze anchor, a 40-hex commit, or a fixed literal
(`24h`, `60.00`, the Phase-A cap). Every one of these domains excludes the space character.
Consequently the only spaces in a valid segment are its own structural ones, and a segment boundary
exists exactly where a token is followed by `" ["` (which must be preceded by `";"`, the first half
of the join separator `"; "`). No field can contain the separator, and no text inside a field
can create a boundary: a value that would need one is not a value of any committed domain, and
the segment it sits in fails to parse.

**Validation, all fail-closed (`DetailError`).** The whole detail parses from its beginning to its
end: the role prefix (the refused reservation's own role), then complete segments joined by
`"; "`. Each complete segment must be a (check, reason) pair valid for that check and role, carry
exactly the fields its spec requires, in order, with values from their domains, and re-render
byte for byte through the committed `Failure.render()`. The segments must be in the committed
sort order. No complete segment may repeat, except a ledger segment (Repair 1, N-2): M14B-2
emits one failure per frozen key, credential or problem, so a byte-identical repeat is committed
output only for `Check.LEDGER`, whose problems are one per started attempt
(`admission._ledger`). Distinct segments of one check (one per expired credential, say) are
committed output and stay valid. Nothing is salvaged from a detail that fails anywhere.

**Truncation.** A detail of exactly MAX_DETAIL characters ending in `"..."` is treated as cut (an
uncut text of that length ending so cannot be told apart, so it is read as cut: fail-closed). In a
cut detail, a segment is complete only when the full join separator `"; "` that ends it was
retained before the cut. The final segment, from after the last retained separator to the cut, is
the cut segment: it must be a structurally valid prefix of some segment, and it never counts,
even if its whole check token, or every field, survived. A cut segment that copies the start of
the complete segment before it must still be able to finish as a committed segment sorting
strictly after that one (`_cut_may_follow`): one that could only finish as a repeat of it is no
M14B-2 rendering. In an uncut detail the final segment is complete when it parses fully.
"""

from __future__ import annotations

from dataclasses import dataclass

from safeops.experiment.campaign.admission import (
    CHECK_ORDER,
    Check,
    Failure,
    Reason,
)
from safeops.experiment.campaign.evidence import CLUSTER_CREDENTIALS
from safeops.experiment.campaign.freeze import (
    FROZEN_CONFIG_PATHS,
    HEX40,
    PLATFORM_FIELDS,
    FreezeError,
    check_repo_path,
    normalize_reference,
)
from safeops.experiment.campaign.manifest import MAX_DETAIL
from safeops.experiment.campaign.money import PHASE_A_CAP_USD
from safeops.experiment.campaign.schedule import Role

SEPARATOR = "; "  # admission.AdmissionDecision.detail's join
TRUNCATION = "..."  # admission._bounded's cut marker
CUT_LENGTH = MAX_DETAIL - len(TRUNCATION)  # the characters a cut keeps before the marker
ITEM = "item="
EXPECTED = "expected="
_SCHEDULE_KEYS = ("phase_a_schedule_sha256", "do_nothing_schedule_sha256")
_PRINTABLE = frozenset(chr(c) for c in range(0x21, 0x7F))


class DetailError(ValueError):
    """Not a complete, well-formed M14B-2 refusal detail for this refusal: no proof."""


# --- value domains -------------------------------------------------------------------------------


class _Domain:
    def full(self, v: str) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError

    def prefix(self, v: str) -> bool:  # pragma: no cover - abstract
        raise NotImplementedError


@dataclass(frozen=True)
class _Fixed(_Domain):
    values: frozenset[str]

    def full(self, v: str) -> bool:
        return v in self.values

    def prefix(self, v: str) -> bool:
        return any(x.startswith(v) for x in self.values)


class _Commit(_Domain):
    def full(self, v: str) -> bool:
        return HEX40.fullmatch(v) is not None

    def prefix(self, v: str) -> bool:
        return len(v) <= 40 and all(c in "0123456789abcdef" for c in v)


class _RepoPath(_Domain):
    """A frozen surface path: freeze.check_repo_path."""

    def full(self, v: str) -> bool:
        try:
            check_repo_path(v)
        except FreezeError:
            return False
        return True

    def prefix(self, v: str) -> bool:
        printable = all(c in _PRINTABLE and c != "\\" for c in v)
        return len(v) <= 256 and not v.startswith("/") and printable


class _ImageRef(_Domain):
    """A frozen image-lock key: a normalized reference without a digest (check_image_map)."""

    def full(self, v: str) -> bool:
        if not v or "@" in v:
            return False
        try:
            return normalize_reference(v) == v
        except FreezeError:
            return False

    def prefix(self, v: str) -> bool:
        return "@" not in v and not any(ch.isspace() for ch in v)


def _fixed(*values: str) -> _Fixed:
    return _Fixed(frozenset(values))


@dataclass(frozen=True)
class _Slot:
    domain: _Domain
    required: bool = True


@dataclass(frozen=True)
class _Spec:
    item: _Slot | None
    expected: _Slot | None


_NONE = _Spec(None, None)


def _specs(role: Role, position: int, anchor: str) -> dict[tuple[Check, Reason], _Spec]:
    """Every (check, reason) M14B-2's campaign evaluator can emit for a reservation of `role` at
    `position` under the freeze `anchor`, with the fields it emits (admission._evaluate and its
    helpers). Anything absent here is not M14B-2 output for this refusal."""
    path, image = _Slot(_RepoPath()), _Slot(_ImageRef())
    credential = _Slot(_fixed(*CLUSTER_CREDENTIALS))
    out: dict[tuple[Check, Reason], _Spec] = {
        (Check.EVIDENCE, Reason.INVALID_EVIDENCE_FORMAT): _NONE,
        (Check.FREEZE, Reason.FREEZE_UNAVAILABLE): _NONE,
        (Check.FREEZE, Reason.FREEZE_HASH_MISMATCH): _Spec(None, _Slot(_fixed(anchor))),
        (Check.FREEZE, Reason.FREEZE_INVALID): _NONE,
        (Check.SOURCE, Reason.SOURCE_COMMIT_MISMATCH): _Spec(None, _Slot(_Commit())),
        (Check.SOURCE, Reason.TREE_NOT_CLEAN): _NONE,
        (Check.SURFACE, Reason.SURFACE_HASH_MISMATCH): _Spec(path, None),
        (Check.SURFACE, Reason.SURFACE_EVIDENCE_MISSING): _Spec(path, None),
        (Check.SURFACE, Reason.SURFACE_PATH_NOT_FROZEN): _NONE,
        (Check.SCHEDULE_UNIT, Reason.SCHEDULE_HASH_MISMATCH): _Spec(
            _Slot(_fixed(*_SCHEDULE_KEYS)), None
        ),
        (Check.SCHEDULE_UNIT, Reason.OPENING_SCHEDULE_MISMATCH): _Spec(
            _Slot(_fixed(*_SCHEDULE_KEYS)), None
        ),
        (Check.SCHEDULE_UNIT, Reason.OPENING_COMMIT_MISMATCH): _NONE,
        (Check.SCHEDULE_UNIT, Reason.OPENING_MODEL_MISMATCH): _NONE,
        (Check.SCHEDULE_UNIT, Reason.UNIT_NOT_SCHEDULED): _Spec(
            _Slot(_fixed(f"{role.value}:{position}")), None
        ),
        (Check.PLATFORM, Reason.PLATFORM_VERSION_MISMATCH): _Spec(
            _Slot(_fixed(*PLATFORM_FIELDS), required=False), None
        ),
        (Check.CONFIG, Reason.CONFIG_HASH_MISMATCH): _Spec(
            _Slot(_fixed(*FROZEN_CONFIG_PATHS)), None
        ),
        (Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_NOT_YET_ISSUED): _Spec(credential, None),
        (Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_EXPIRED): _Spec(credential, None),
    }
    for check in (Check.IMAGE_LOCK, Check.IMAGES):
        out[(check, Reason.IMAGE_DIGEST_MISMATCH)] = _Spec(image, None)
        out[(check, Reason.IMAGE_EVIDENCE_MISSING)] = _Spec(image, None)
        out[(check, Reason.IMAGE_NOT_IN_FREEZE)] = _NONE
    for check in (
        Check.SOURCE,
        Check.SURFACE,
        Check.IMAGE_LOCK,
        Check.IMAGES,
        Check.PLATFORM,
        Check.CONFIG,
        Check.CLUSTER_CREDENTIALS,
    ):
        out[(check, Reason.INVALID_EVIDENCE)] = _NONE  # admission._section
    if role is Role.PHASE_A:
        out[(Check.CLUSTER_CREDENTIALS, Reason.CREDENTIAL_UNDER_24_HOURS)] = _Spec(
            credential, _Slot(_fixed("24h"))
        )
        out[(Check.PROVIDER_IDENTITY, Reason.INVALID_EVIDENCE)] = _NONE
        out[(Check.PROVIDER_IDENTITY, Reason.PROVIDER_IDENTITY_MISSING)] = _NONE
        out[(Check.PROVIDER_IDENTITY, Reason.PROVIDER_IDENTITY_MISMATCH)] = _NONE
        for reason in (
            Reason.CAPACITY_PROOF_MISSING,
            Reason.CAPACITY_PROOF_DUPLICATE,
            Reason.CAPACITY_PROOF_CONFLICTING,
            Reason.CAPACITY_PROOF_INVALID,
            Reason.CAPACITY_PROOF_FUTURE_DATED,
            Reason.CAPACITY_PROOF_OTHER_IDENTITY,
        ):
            out[(Check.PROVIDER_CAPACITY, reason)] = _NONE
        out[(Check.PROVIDER_CAPACITY, Reason.CAPACITY_INSUFFICIENT)] = _Spec(
            None, _Slot(_fixed("60.00"))
        )
        for reason in (
            Reason.ATTEMPT_UNACCOUNTED,
            Reason.ATTEMPT_UNRECONCILED,
            Reason.ATTEMPT_UNRESOLVED,
        ):  # admission.phase_a_ledger's problems
            out[(Check.LEDGER, reason)] = _NONE
        out[(Check.BUDGET, Reason.BUDGET_EXCEEDED)] = _Spec(
            None, _Slot(_fixed(f"{PHASE_A_CAP_USD}"))
        )
    return out


# --- the parse -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsedDetail:
    role: Role
    complete: tuple[Failure, ...]  # every complete segment, in retained order
    truncated: bool
    cut_segment: str | None  # the cut fragment (truncated only); never evidence of anything


def _check_token(token: str, specs) -> Check:
    try:
        check = Check(token)
    except ValueError:
        raise DetailError("a segment's check is not a committed admission check") from None
    if not any(c is check for c, _ in specs):
        raise DetailError("a segment's check is not one this refusal's role can carry")
    return check


def _complete_segment(text: str, specs) -> Failure:
    """One complete segment: the full committed Failure.render() grammar, or DetailError."""
    if not text.startswith("[") or "]" not in text:
        raise DetailError("a segment does not begin with a bracketed check")
    close = text.index("]")
    check = _check_token(text[1:close], specs)
    rest = text[close + 1 :]
    if not rest.startswith(" "):
        raise DetailError("a segment's check is not followed by its reason")
    tokens = rest[1:].split(" ")
    if any(t == "" for t in tokens):
        raise DetailError("a segment has an empty token")
    try:
        reason = Reason(tokens[0])
    except ValueError:
        raise DetailError("a segment's reason is not a committed reason code") from None
    spec = specs.get((check, reason))
    if spec is None:
        raise DetailError("a segment's reason is not one its check emits for this role")
    fields = {ITEM: None, EXPECTED: None}
    order = [ITEM, EXPECTED]
    for token in tokens[1:]:
        key = next((k for k in order if token.startswith(k)), None)
        if key is None:
            raise DetailError("a segment has a token that is no committed field")
        order = order[order.index(key) + 1 :]  # each field at most once, item before expected
        fields[key] = token[len(key) :]
    for key, slot in ((ITEM, spec.item), (EXPECTED, spec.expected)):
        value = fields[key]
        if slot is None:
            if value is not None:
                raise DetailError("a segment carries a field its reason never has")
        elif value is None:
            if slot.required:
                raise DetailError("a segment lacks a field its reason always has")
        elif not slot.domain.full(value):
            raise DetailError("a segment's field value is outside its committed domain")
    failure = Failure(check, reason, fields[ITEM], fields[EXPECTED])
    if failure.render() != text:  # byte for byte what M14B-2 would have rendered
        raise DetailError("a segment does not re-render as M14B-2 renders it")
    return failure


def _field_prefix(token: str, keys: list[str], specs_slots: dict[str, _Slot | None]) -> bool:
    """Whether `token` (the last, cut token of a segment) can begin one of the fields `keys`."""
    for key in keys:
        slot = specs_slots[key]
        if slot is None:
            continue
        if key.startswith(token):  # the field's name itself was cut
            return True
        if token.startswith(key):
            value = token[len(key) :]
            if slot.domain.prefix(value):
                return True
            if value.endswith(";") and slot.domain.full(value[:-1]):
                return True  # a complete value and the separator's first character
    return False


def _cut_prefix_ok(text: str, specs) -> bool:
    """Whether the cut segment is a structurally valid prefix of some segment of this refusal.
    It is never evidence of anything; this only refuses a malformed tail."""
    if text == "":
        return True
    if not text.startswith("["):
        return False
    if "]" not in text:
        return any(c.value.startswith(text[1:]) for c, _ in specs)
    close = text.index("]")
    try:
        check = _check_token(text[1:close], specs)
    except DetailError:
        return False
    rest = text[close + 1 :]
    if rest == "":
        return True
    if not rest.startswith(" "):
        return False
    tokens = rest[1:].split(" ")
    reasons = [r for c, r in specs if c is check]
    head, last = tokens[:-1], tokens[-1]
    if not head:  # the reason itself is the cut token
        return any(r.value.startswith(last) for r in reasons) or (
            last.endswith(";") and any(r.value == last[:-1] for r in reasons)
        )
    try:
        reason = Reason(head[0])
    except ValueError:
        return False
    spec = specs.get((check, reason))
    if spec is None:
        return False
    slots = {ITEM: spec.item, EXPECTED: spec.expected}
    keys = [ITEM, EXPECTED]
    for token in head[1:]:  # complete fields before the cut token
        key = next((k for k in keys if token.startswith(k)), None)
        if key is None or slots[key] is None or not slots[key].domain.full(token[len(key) :]):
            return False
        keys = keys[keys.index(key) + 1 :]
    if last == "":  # a retained structural space: another field must be possible
        return any(slots[k] is not None for k in keys)
    return _field_prefix(last, keys, slots)


_OPEN = object()  # a slot whose committed domain is not a finite set of values


def _slot_values(slot: _Slot | None) -> tuple:
    if slot is None:
        return (None,)
    values: tuple = (
        tuple(sorted(slot.domain.values)) if isinstance(slot.domain, _Fixed) else (_OPEN,)
    )
    return values if slot.required else (None, *values)


def _cut_may_follow(cut: str, last: Failure | None, specs) -> bool:
    """Repair 1, N-2: whether a cut segment that is a copy-prefix of the complete segment before
    it can still complete into a committed segment that sorts strictly after it. M14B-2 repeats a
    segment only for ledger problems, so a cut fragment that could only finish as a repeat of
    `last` is no M14B-2 rendering. A slot with an open domain (a path, an image, a commit) can't
    be enumerated, so a candidate needing one is assumed possible; every credential slot is a
    finite set, so this decides every credential case exactly."""
    if last is None or last.check is Check.LEDGER or cut == "":
        return True
    floor = (CHECK_ORDER.index(last.check), last.render())
    if cut == floor[1] + SEPARATOR[0]:
        # B3b-2a N-R1: a complete copy plus the separator's first character, cut between the
        # ';' and ' ' that would follow a repeat of it, can only finish as that repeat.
        return False
    if not floor[1].startswith(cut):
        return True  # no copy of the segment before it
    for (check, reason), spec in specs.items():
        index = CHECK_ORDER.index(check)
        if index < floor[0]:
            continue
        for item in _slot_values(spec.item):
            for expected in _slot_values(spec.expected):
                if item is _OPEN or expected is _OPEN:
                    known = Failure(check, reason, None if item is _OPEN else item).render()
                    known += f" {ITEM}" if item is _OPEN else f" {EXPECTED}"
                    if known.startswith(cut) or cut.startswith(known):
                        return True
                    continue
                text = Failure(check, reason, item, expected).render()
                if text.startswith(cut) and (index, text) > floor:
                    return True
    return False


def parse_refusal_detail(detail: object, *, role: Role, position: int, anchor: str) -> ParsedDetail:
    """Parse the retained `detail` of a campaign admission refusal's STOP, for a refusal of a
    reservation of `role` at `position` in a campaign anchored at `anchor`, exactly against the
    committed M14B-2 grammar. Raises DetailError unless the whole detail is well formed."""
    if type(role) is not Role or type(position) is not int or type(anchor) is not str:
        raise DetailError("the refusal's role, position and anchor are required")
    if type(detail) is not str or not detail or len(detail) > MAX_DETAIL:
        raise DetailError("a retained detail is a non-empty string of at most MAX_DETAIL")
    prefix = f"{role.value} admission refused: "
    if not detail.startswith(prefix):
        raise DetailError("the detail is not this role's admission refusal")
    truncated = len(detail) == MAX_DETAIL and detail.endswith(TRUNCATION)
    body = detail[len(prefix) : CUT_LENGTH if truncated else len(detail)]
    specs = _specs(role, position, anchor)
    complete: list[Failure] = []
    start, i, n = 0, 0, len(body)
    while True:
        space = body.find(" ", i)
        if space == -1:  # the body ends inside this segment
            segment = body[start:]
            break
        if body.startswith("[", space + 1) and space > start:
            # A token followed by " [": a segment boundary, so the token must end with ";" (the
            # separator "; " in full). Anything else is no M14B-2 rendering.
            if body[space - 1] != ";":
                raise DetailError("a segment boundary without the committed separator")
            complete.append(_complete_segment(body[start : space - 1], specs))
            start = i = space + 1
            continue
        if space == n - 1 and truncated and body[space - 1] == ";":
            # The cut fell right after a full separator: the segment before it is complete and
            # the cut segment is empty.
            complete.append(_complete_segment(body[start : space - 1], specs))
            start, segment = n, ""
            break
        i = space + 1
    if truncated:
        if not _cut_prefix_ok(segment, specs):
            raise DetailError("the cut segment is not a prefix of any committed segment")
        cut = segment
    else:
        complete.append(_complete_segment(segment, specs))
        cut = None
    keys = [(CHECK_ORDER.index(f.check), f.render()) for f in complete]
    if keys != sorted(keys):
        raise DetailError("the segments are not in M14B-2's committed order")
    repeatable = [f.render() for f in complete if f.check is not Check.LEDGER]
    if len(set(repeatable)) != len(repeatable):
        raise DetailError("a failure segment repeats; only ledger problems repeat in M14B-2")
    if truncated and not _cut_may_follow(cut, complete[-1] if complete else None, specs):
        raise DetailError("the cut segment can only repeat the segment before it")
    return ParsedDetail(role, tuple(complete), truncated, cut)


def proves_cluster_credentials(parsed: ParsedDetail) -> bool:
    """A19.6's closed list: only a complete, fully parsed `[cluster_credentials]` segment."""
    return any(f.check is Check.CLUSTER_CREDENTIALS for f in parsed.complete)
