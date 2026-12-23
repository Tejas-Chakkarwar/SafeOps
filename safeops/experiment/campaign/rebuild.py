"""Campaign rebuild authority, the durable one-shot rebuild binding, and rebuild verification
(decision 0047 §6.4, §6.5 condition 4, §16, A8, A16.2, A16.3, A17.1, A17.2, A19.6; 0022 §3).
M14B-3b-1. Pure campaign-core code: manifest bytes, retained files and supplied observations
only; it never contacts a cluster or runs a rebuild (campaign/execution/rebuild.py does, through
a backend seam). B1's fold stays the only authority on obligations, necessities, STOPs, A17.1 and
A17.2: this module reads `CampaignState`, and records a `cluster_rebuilt` only through
`state.append`, which refuses whatever the fold refuses.

**Rebuild authority (A19.6, a closed list).** Outside the runner's own quarantine lifecycle, a
physical campaign rebuild may begin only from:
- **A, an outstanding rebuild obligation** (A16.2, A17.1): `state.obligation`;
- **B, a retained, unresolved condition-6 STOP whose retained refusal failed
  `cluster_credentials`**: the STOP is a recorded, unresolved `campaign_stopped` naming
  condition 6; its `trigger_seq` names a retained `admission_refused` whose condition-6 refusal
  code requires exactly its reasons; and its retained `detail` (M14B-2's own rendering of that
  refusal's decision) parses completely under refusal_detail.py with at least one complete
  `[cluster_credentials]` segment; and no verified `cluster_rebuilt` is retained after that
  refusal (below).
Nothing else authorizes a rebuild: not another STOP (source, tree, freeze, surface, topology or
configuration, provider identity, budget or capacity, a failed rebuild's), not a required but
unrecorded STOP, not an in-memory admission decision, not a caller's reason, not the
environment. Authority A takes precedence when an obligation is outstanding.

**A verified rebuild consumes stale credential-STOP authority (Repair 1, N-3).** Owner ruling for
B3b-1 Repair 1: A verified campaign rebuild retained after a credential STOP's refusal consumes
that STOP's rebuild authority, because the rebuild refreshes cluster credentials (A8). The STOP
itself stays unresolved until its owner review. (This owner ruling does not amend Decision 0047.)
It is derived from the retained manifest on every reconstruction (`refreshed_stops`): a STOP
whose `trigger_seq` is lower than the seq of a retained verified `cluster_rebuilt` (whichever
lifecycle recorded it: an obligation rebuild, a STOP-derived rebuild, the runner's quarantine
rebuild) has no rebuild authority. A failed rebuild consumes nothing; a rebuild whose outcome is
unknown after a restart consumes only once its repeated verification is retained as verified. A
credential STOP retained after the verified rebuild is new evidence with its own one-shot
authority. No STOP is resolved or rewritten, no review is implied, no necessity is counted and
no binding is recorded by this consumption.

**Precedence (A17.1, A17.2), from B1's own fold.** No authority at all after the first
`terminate`, while a reservation is unresolved, or while a failed rebuild's STOP is required or
unresolved (its retry needs a retained `resume` first, then authority A from the obligation the
failed rebuild left). An unrelated STOP does not block authority A (A16.3) and is never resolved
by a rebuild.

**The one-shot binding (A19.6).** Before any physical mutation, the initiation is durably bound:
one write-once binding document in `<campaign_dir>/rebuilds/`, created exclusively, fsynced with
its directory (and `rebuilds/` durable in its parent) and read back. A credential-STOP binding is
named by the STOP's `campaign_stopped` seq (`stop-<seq>.json`), so a second binding of the same
STOP is impossible, across processes and restarts; that STOP's authority is consumed the moment
the binding is durable: a verified or failed rebuild never restores it, a restart never resets
it, and a later fresh credential refusal is a new STOP with its own seq and its own single
binding. An obligation binding is named by the obligation's seq and the manifest length at binding
(`obligation-<seq>-at-<base>.json`). A binding records the manifest length and the SHA-256 of the
manifest bytes at binding, the freeze anchor and the cluster instance it replaces, so a restart can
reconstruct it from disk alone. At most one binding is unconcluded at a time; a binding is
concluded by the first `cluster_rebuilt` at or after its base length.

**Phase markers.** `<stem>.started.json` is written (exclusively) immediately before the physical
mutation is invoked, and `<stem>.physical.json` (`completed` or `failed`) when the backend returns.
On restart: a binding without `started` has never mutated anything, so its mutation may run (it is
still the same, single initiation); `started` without `physical` means the mutation may or may
not have happened: it is never re-run, and the rebuild is recorded only after its verification
and image-lock check are repeated (A19.6): verified if they pass, failed otherwise; `physical`
`failed` records a failed rebuild; `physical` `completed` is verified again before it is recorded.

**Verification (A19.6, A16.2, 0022 §3 check 1, §16).** A rebuild is recorded `verified` only if
every check passes on the observation gathered after it: a new, well-formed cluster instance; the
bootstrap invariants verified clean; the process's bound topology equal to the frozen one; all
three cluster credentials valid and unexpired; and the campaign image lock present, well formed,
equal to the anchored freeze's images, with every relevant running image at exactly its locked
digest and nothing else. Anything else is a failed rebuild. The lock is read, never written,
regenerated, pulled or tag-substituted.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from safeops.experiment.campaign.admission import record_required_stop
from safeops.experiment.campaign.durable import (
    DurableEvidenceError,
    canonical,
    durable_directory,
    read_regular,
    strict_object,
    write_once,
)
from safeops.experiment.campaign.evidence import (
    CLUSTER_CREDENTIALS,
    EvidenceError,
    parse_cluster_credentials,
    parse_images,
    require_aware,
)
from safeops.experiment.campaign.freeze import (
    IMAGE_LOCK_PATH,
    FreezeError,
    parse_freeze,
    parse_image_lock,
    read_freeze,
    read_regular_file,
)
from safeops.experiment.campaign.manifest import (
    REFUSAL_STOP_REASONS,
    EventKind,
    RebuildResult,
    RefusalCode,
    StopReason,
    make_event,
    parse_manifest,
)
from safeops.experiment.campaign.refusal_detail import (
    DetailError,
    parse_refusal_detail,
    proves_cluster_credentials,
)
from safeops.experiment.campaign.state import CampaignState, Stage, append, reconstruct

REBUILDS_DIR = "rebuilds"
BINDING_FORMAT = "safeops-m14-rebuild-binding"
STARTED_FORMAT = "safeops-m14-rebuild-started"
PHYSICAL_FORMAT = "safeops-m14-rebuild-physical"
FORMAT_VERSION = 1
TOPOLOGY_PATH = "config/topology.yaml"
MAX_LOCK_BYTES = 1 << 20

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_IDENT = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?")  # manifest's cluster_instance
_AT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_STOP_NAME = re.compile(r"stop-(\d{6})")
_OBLIGATION_NAME = re.compile(r"obligation-(\d{6})-at-(\d{6})")
_SUFFIXES = (".json", ".started.json", ".physical.json")


class PhysicalResult(StrEnum):
    """What the physical mutation reported when it returned (the `.physical.json` marker)."""

    COMPLETED = "completed"
    FAILED = "failed"


class AuthorityKind(StrEnum):
    OBLIGATION = "obligation"  # A: an outstanding rebuild obligation
    CREDENTIAL_STOP = "credential_stop"  # B: a retained cluster_credentials condition-6 STOP


class NoRebuildAuthority(Exception):
    """No retained evidence authorizes a rebuild now. `code` says why (stable)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class BindingError(ValueError):
    """Binding evidence that can't be written, or doesn't read back as consistent."""


@dataclass(frozen=True)
class Authority:
    kind: AuthorityKind
    obligation_seq: int | None = None  # A: the obligation's own event seq
    stop_seq: int | None = None  # B: the campaign_stopped seq (its identity)
    refusal_seq: int | None = None  # B: the admission_refused it was triggered by
    trigger_reservation_id: str | None = None  # the cluster_rebuilt trigger B1 expects


# --- authority B: the credential STOP proof ------------------------------------------------------


def credential_stop_problem(events: tuple[dict, ...], state: CampaignState, stop_seq: int) -> str:
    """Why the retained STOP `stop_seq` does not prove a `cluster_credentials` failure, as a
    stable code; "" when it does. Retained evidence only."""
    stop = state.stops_by_seq.get(stop_seq)
    if stop is None:
        return "not_a_retained_stop"
    if stop.resolved_by is not None:
        return "stop_resolved"
    if StopReason.FREEZE_OR_PROVENANCE_MISMATCH not in stop.reasons:
        return "not_condition_6"
    if stop.unit is not None:
        return "not_campaign_global"
    trigger = stop.trigger_seq
    if trigger is None or not 0 <= trigger < stop_seq:
        return "stop_not_linked_to_a_refusal"
    refusal = events[trigger]
    if refusal["kind"] != EventKind.ADMISSION_REFUSED.value:
        return "stop_not_linked_to_a_refusal"
    try:
        code = RefusalCode(refusal["check"])
    except ValueError:
        return "refusal_code_unknown"
    if stop.reasons != REFUSAL_STOP_REASONS[code]:
        return "stop_reasons_not_the_refusals"
    if sum(1 for s in state.stop_history if s.trigger_seq == trigger) != 1:
        return "refusal_has_another_stop"
    reservation = state.reservations.get(refusal["reservation_id"])
    if reservation is None or reservation.stage is not Stage.ADMISSION_REFUSED:
        return "refused_reservation_unknown"
    try:
        parsed = parse_refusal_detail(
            events[stop_seq]["detail"],
            role=reservation.role,
            position=reservation.position,
            anchor=state.freeze_sha256,
        )
    except DetailError:
        return "detail_not_a_complete_refusal_rendering"
    conditions = {f.condition for f in parsed.complete}
    expected = set(REFUSAL_STOP_REASONS[code])
    if not conditions <= expected or (not parsed.truncated and conditions != expected):
        return "detail_not_this_refusals_decision"
    if not proves_cluster_credentials(parsed):
        return "no_complete_cluster_credentials_failure"
    return ""


def refreshed_stops(state: CampaignState) -> frozenset[int]:
    """The unresolved STOPs whose rebuild authority a later verified campaign rebuild has
    consumed (owner ruling for B3b-1 Repair 1, N-3): those whose triggering event is retained
    before the latest retained verified `cluster_rebuilt`, by manifest seq (the manifest's own
    order, never a timestamp). A verified rebuild refreshes the cluster credentials (A8), so a
    credential refusal retained before it is stale. Derived from the retained manifest alone on
    every reconstruction (no marker, no schema change): it takes effect only once the verified
    result is durably appended, never when a rebuild starts, and never for a failed rebuild. It
    resolves nothing: each STOP stays unresolved until its owner review; it counts no necessity
    and writes nothing."""
    verified = [seq for seq, result in state.rebuild_events if result is RebuildResult.VERIFIED]
    if not verified:
        return frozenset()
    latest = max(verified)
    return frozenset(
        s.seq
        for s in state.unresolved_stops
        if s.trigger_seq is not None and s.trigger_seq < latest
    )


def eligible_credential_stops(
    events: tuple[dict, ...], state: CampaignState, consumed: frozenset[int]
) -> tuple[int, ...]:
    """Every retained, unresolved STOP proving a `cluster_credentials` failure whose one-shot
    authority is neither consumed by a binding nor refreshed by a later verified rebuild
    (refreshed_stops), in seq order."""
    refreshed = refreshed_stops(state)
    return tuple(
        s.seq
        for s in state.unresolved_stops
        if s.seq not in consumed
        and s.seq not in refreshed
        and credential_stop_problem(events, state, s.seq) == ""
    )


def determine_authority(
    raw: bytes, *, qualification_run_ids: frozenset, consumed: frozenset[int]
) -> Authority:
    """The rebuild authority the retained manifest `raw` grants now, or NoRebuildAuthority.
    `consumed` is the set of credential-STOP seqs already bound (read_bindings)."""
    events = parse_manifest(raw)
    state = reconstruct(events, qualification_run_ids=qualification_run_ids)
    if not state.anchored:
        raise NoRebuildAuthority("not_a_final_campaign_manifest")
    if state.closed is not None:
        raise NoRebuildAuthority("campaign_closed")
    if state.terminated_by is not None:
        raise NoRebuildAuthority("campaign_terminated")  # A17.2
    if state.pending() is not None:
        raise NoRebuildAuthority("reservation_unresolved")
    if state._failed_rebuild_under_review() is not None:  # B1's own A17.1 derivation
        raise NoRebuildAuthority("failed_rebuild_under_review")
    if state.obligation is not None:
        o = state.obligation
        return Authority(
            AuthorityKind.OBLIGATION, obligation_seq=o.seq, trigger_reservation_id=o.reservation_id
        )
    eligible = eligible_credential_stops(events, state, consumed)
    if eligible:
        stop = state.stops_by_seq[eligible[0]]
        return Authority(
            AuthorityKind.CREDENTIAL_STOP, stop_seq=stop.seq, refusal_seq=stop.trigger_seq
        )
    raise NoRebuildAuthority("no_retained_rebuild_authority")


# --- the durable one-shot binding ----------------------------------------------------------------


@dataclass(frozen=True)
class Binding:
    stem: str
    binding_id: str
    authority: Authority
    base_seq: int  # the manifest's event count when the binding was made
    base_sha256: str  # the SHA-256 of exactly those manifest bytes
    freeze_sha256: str
    prior_instance: str  # the cluster instance the rebuild replaces
    bound_at: str
    started: bool
    physical: PhysicalResult | None  # None: the mutation never returned (or never started)


def _stem(authority: Authority, base_seq: int) -> str:
    if authority.kind is AuthorityKind.CREDENTIAL_STOP:
        return f"stop-{authority.stop_seq:06d}"
    return f"obligation-{authority.obligation_seq:06d}-at-{base_seq:06d}"


def _binding_doc(binding: Binding) -> dict:
    a = binding.authority
    return {
        "format": BINDING_FORMAT,
        "format_version": FORMAT_VERSION,
        "binding_id": binding.binding_id,
        "authority": a.kind.value,
        "obligation_seq": a.obligation_seq,
        "stop_seq": a.stop_seq,
        "refusal_seq": a.refusal_seq,
        "trigger_reservation_id": a.trigger_reservation_id,
        "base_seq": binding.base_seq,
        "base_sha256": binding.base_sha256,
        "freeze_sha256": binding.freeze_sha256,
        "prior_instance": binding.prior_instance,
        "bound_at": binding.bound_at,
    }


def _int_or_none(v: object) -> bool:
    return v is None or (type(v) is int and v >= 0)


def _parse_binding(stem: str, raw: bytes) -> Binding:
    doc = strict_object(raw)
    fields = {
        "format",
        "format_version",
        "binding_id",
        "authority",
        "obligation_seq",
        "stop_seq",
        "refusal_seq",
        "trigger_reservation_id",
        "base_seq",
        "base_sha256",
        "freeze_sha256",
        "prior_instance",
        "bound_at",
    }
    if set(doc) != fields or (doc["format"], doc["format_version"]) != (
        BINDING_FORMAT,
        FORMAT_VERSION,
    ):
        raise BindingError(f"{stem}: not a rebuild binding")
    try:
        kind = AuthorityKind(doc["authority"])
    except (ValueError, TypeError):
        raise BindingError(f"{stem}: unknown authority") from None
    ok = (
        type(doc["binding_id"]) is str
        and _UUID.fullmatch(doc["binding_id"]) is not None
        and all(_int_or_none(doc[k]) for k in ("obligation_seq", "stop_seq", "refusal_seq"))
        and type(doc["base_seq"]) is int
        and doc["base_seq"] >= 1
        and type(doc["base_sha256"]) is str
        and _HEX64.fullmatch(doc["base_sha256"]) is not None
        and type(doc["freeze_sha256"]) is str
        and _HEX64.fullmatch(doc["freeze_sha256"]) is not None
        and type(doc["prior_instance"]) is str
        and _IDENT.fullmatch(doc["prior_instance"]) is not None
        and type(doc["bound_at"]) is str
        and _AT.fullmatch(doc["bound_at"]) is not None
        and (
            doc["trigger_reservation_id"] is None
            or (
                type(doc["trigger_reservation_id"]) is str
                and _UUID.fullmatch(doc["trigger_reservation_id"]) is not None
            )
        )
    )
    if not ok:
        raise BindingError(f"{stem}: a malformed binding field")
    if kind is AuthorityKind.CREDENTIAL_STOP:
        shaped = (
            doc["stop_seq"] is not None
            and doc["refusal_seq"] is not None
            and doc["obligation_seq"] is None
            and doc["trigger_reservation_id"] is None
        )
    else:
        shaped = (
            doc["obligation_seq"] is not None
            and doc["stop_seq"] is None
            and doc["refusal_seq"] is None
        )
    authority = Authority(
        kind,
        obligation_seq=doc["obligation_seq"],
        stop_seq=doc["stop_seq"],
        refusal_seq=doc["refusal_seq"],
        trigger_reservation_id=doc["trigger_reservation_id"],
    )
    if not shaped or _stem(authority, doc["base_seq"]) != stem:
        raise BindingError(f"{stem}: the binding is not the one its name binds")
    return Binding(
        stem,
        doc["binding_id"],
        authority,
        doc["base_seq"],
        doc["base_sha256"],
        doc["freeze_sha256"],
        doc["prior_instance"],
        doc["bound_at"],
        started=False,
        physical=None,
    )


def _marker_doc(fmt: str, binding_id: str, at: str) -> dict:
    """A phase marker: only its binding's id and time (the physical marker adds its result)."""
    return {"format": fmt, "format_version": FORMAT_VERSION, "binding_id": binding_id, "at": at}


def _read_marker(path: Path, fmt: str, binding_id: str, fields: set[str]) -> dict | None:
    try:
        raw = read_regular(path)
    except FileNotFoundError:
        return None
    except (OSError, DurableEvidenceError) as exc:
        raise BindingError(f"{path.name}: unreadable") from exc
    doc = strict_object(raw)
    if set(doc) != {"format", "format_version", "binding_id", "at", *fields}:
        raise BindingError(f"{path.name}: not a rebuild marker")
    if (doc["format"], doc["format_version"], doc["binding_id"]) != (
        fmt,
        FORMAT_VERSION,
        binding_id,
    ):
        raise BindingError(f"{path.name}: a marker of another binding")
    if type(doc["at"]) is not str or _AT.fullmatch(doc["at"]) is None:
        raise BindingError(f"{path.name}: a malformed time")
    return doc


def read_bindings(campaign_dir: Path) -> tuple[Binding, ...]:
    """Every retained binding with its phase markers, from disk alone, in name order. Anything
    in the directory that is not a well-formed binding or marker of one fails closed."""
    directory = Path(campaign_dir) / REBUILDS_DIR
    if not directory.exists() and not directory.is_symlink():
        return ()
    if directory.is_symlink() or not directory.is_dir():
        raise BindingError("the rebuild binding directory is not a directory")
    names = sorted(p.name for p in directory.iterdir())
    stems = {n[: -len(".json")] for n in names if n.endswith(".json") and n.count(".") == 1}
    for name in names:
        stem = next(
            (name[: -len(s)] for s in _SUFFIXES if name.endswith(s) and name[: -len(s)] in stems),
            None,
        )
        if stem is None or not (_STOP_NAME.fullmatch(stem) or _OBLIGATION_NAME.fullmatch(stem)):
            raise BindingError(f"{name}: a foreign file among the rebuild bindings")
    out = []
    for stem in sorted(stems):
        try:
            b = _parse_binding(stem, read_regular(directory / f"{stem}.json"))
        except (OSError, DurableEvidenceError) as exc:
            raise BindingError(f"{stem}: unreadable binding") from exc
        started = _read_marker(
            directory / f"{stem}.started.json", STARTED_FORMAT, b.binding_id, set()
        )
        physical = _read_marker(
            directory / f"{stem}.physical.json", PHYSICAL_FORMAT, b.binding_id, {"result"}
        )
        result = None
        if physical is not None:
            try:
                result = PhysicalResult(physical["result"])
            except (ValueError, TypeError):
                raise BindingError(f"{stem}: a malformed physical result") from None
            if started is None:
                raise BindingError(f"{stem}: a physical result without a started mutation")
        out.append(
            Binding(
                b.stem,
                b.binding_id,
                b.authority,
                b.base_seq,
                b.base_sha256,
                b.freeze_sha256,
                b.prior_instance,
                b.bound_at,
                started=started is not None,
                physical=result,
            )
        )
    return tuple(out)


def consumed_stops(bindings: tuple[Binding, ...]) -> frozenset[int]:
    """The credential-STOP seqs whose one-shot authority a durable binding has consumed."""
    return frozenset(
        b.authority.stop_seq for b in bindings if b.authority.kind is AuthorityKind.CREDENTIAL_STOP
    )


def _prefix_sha256(raw: bytes, count: int) -> str | None:
    lines = raw.split(b"\n")[:-1]
    if count > len(lines):
        return None
    return hashlib.sha256(b"".join(line + b"\n" for line in lines[:count])).hexdigest()


def conclusion(binding: Binding, events: tuple[dict, ...]) -> tuple[int, RebuildResult] | None:
    """The `cluster_rebuilt` that concluded `binding` (the first at or after its base), or None."""
    for e in events[binding.base_seq :]:
        if e["kind"] == EventKind.CLUSTER_REBUILT.value:
            return e["seq"], RebuildResult(e["result"])
    return None


def check_bindings(bindings: tuple[Binding, ...], raw: bytes) -> Binding | None:
    """Every binding consistent with the retained manifest `raw` (its base bytes are still the
    manifest's prefix, its anchor the manifest's), and at most one unconcluded. Returns the
    unconcluded binding, or None. Fails closed with BindingError."""
    events = parse_manifest(raw)
    anchor = events[0].get("freeze_sha256")
    unconcluded = []
    for b in bindings:
        if _prefix_sha256(raw, b.base_seq) != b.base_sha256:
            raise BindingError(f"{b.stem}: the manifest it was bound against is not this one")
        if b.freeze_sha256 != anchor:
            raise BindingError(f"{b.stem}: bound under another freeze anchor")
        if conclusion(b, events) is None:
            unconcluded.append(b)
    if len(unconcluded) > 1:
        raise BindingError("more than one bound rebuild is unconcluded")
    return unconcluded[0] if unconcluded else None


def bind(
    campaign_dir: Path,
    raw: bytes,
    *,
    qualification_run_ids: frozenset,
    binding_id: str,
    at: str,
) -> Binding:
    """Durably bind one rebuild initiation to the authority the retained manifest `raw` grants
    now (determine_authority). The binding is written exclusively, fsynced and read back before
    anything else may happen; a credential STOP's authority is consumed at that moment. Refused
    (NoRebuildAuthority or BindingError) without writing anything when there is no authority, or
    a bound rebuild is still unconcluded (resume it instead)."""
    if type(binding_id) is not str or _UUID.fullmatch(binding_id) is None:
        raise BindingError("a binding id is a canonical UUID")
    if type(at) is not str or _AT.fullmatch(at) is None:
        raise BindingError("a binding time is a UTC timestamp")
    bindings = read_bindings(campaign_dir)
    if check_bindings(bindings, raw) is not None:
        raise BindingError("a bound rebuild is unconcluded: resume it, never bind another")
    authority = determine_authority(
        raw, qualification_run_ids=qualification_run_ids, consumed=consumed_stops(bindings)
    )
    events = parse_manifest(raw)
    state = reconstruct(events, qualification_run_ids=qualification_run_ids)
    binding = Binding(
        _stem(authority, len(events)),
        binding_id,
        authority,
        len(events),
        hashlib.sha256(raw).hexdigest(),
        state.freeze_sha256,
        state.cluster_instance,
        at,
        started=False,
        physical=None,
    )
    directory = Path(campaign_dir) / REBUILDS_DIR
    durable_directory(directory, exist_ok=True)
    path = directory / f"{binding.stem}.json"
    data = canonical(_binding_doc(binding))
    try:
        write_once(path, data)  # O_EXCL: a STOP seq is bound at most once, ever
    except FileExistsError:
        raise BindingError(f"{binding.stem} is already bound (one-shot)") from None
    if read_regular(path) != data:
        raise BindingError(f"{binding.stem}: the binding does not read back as written")
    return binding


def mark_started(campaign_dir: Path, binding: Binding, *, at: str) -> bool:
    """Durably record, immediately before the physical mutation is invoked, that it is being
    invoked. Returns False, writing nothing, if it was already recorded (a restart or a second
    process): the mutation is then never invoked again."""
    path = Path(campaign_dir) / REBUILDS_DIR / f"{binding.stem}.started.json"
    try:
        write_once(path, canonical(_marker_doc(STARTED_FORMAT, binding.binding_id, at)))
    except FileExistsError:
        return False
    return True


def mark_physical(campaign_dir: Path, binding: Binding, result: PhysicalResult, *, at: str) -> None:
    """Durably record what the physical mutation reported when it returned."""
    doc = {**_marker_doc(PHYSICAL_FORMAT, binding.binding_id, at), "result": result.value}
    path = Path(campaign_dir) / REBUILDS_DIR / f"{binding.stem}.physical.json"
    write_once(path, canonical(doc))


# --- verification --------------------------------------------------------------------------------


@dataclass(frozen=True)
class RebuildObservation:
    """What the rebuilt cluster reports, gathered after the physical rebuild (or again at a
    restart). Non-secret: credential names and lifetimes only, never their contents."""

    cluster_instance: object  # the new instance identifier
    bootstrap_clean: object  # the bootstrap invariants (desired state, inventory, residue) hold
    topology_sha256: object  # the SHA-256 of the topology the rebuilt cluster was built from
    images: object  # {normalized reference: "sha256:<digest>"} of the relevant running images
    cluster_credentials: object  # [{"name", "issued_at", "expires_at"}] (A8, A18.3)


def read_campaign_lock(repo_root: Path) -> dict[str, str]:
    """The version-controlled campaign image lock (0022 §3, §16), read from the checkout and
    parsed strictly. Raises FreezeError if missing, unreadable or malformed. Never written."""
    path = Path(repo_root) / IMAGE_LOCK_PATH
    raw = read_regular_file(path.parent, path.name, limit=MAX_LOCK_BYTES)
    return parse_image_lock(raw)


def verify_rebuild(
    observation: RebuildObservation,
    *,
    state: CampaignState,
    campaign_dir: Path,
    repo_root: Path,
    topology_sha256: str,
    now: datetime,
) -> tuple[str, ...]:
    """Why the rebuilt cluster is not a verified campaign rebuild, as stable codes; () when every
    check passes (A19.6; A16.2; 0022 §3 check 1; §16): a new, well-formed instance, then every
    campaign bootstrap check (verify_bootstrap) under the campaign's own retained anchor. No code
    quotes an observed value."""
    if not isinstance(observation, RebuildObservation):
        return ("observation_malformed",)
    problems: list[str] = []
    o = observation
    if type(o.cluster_instance) is not str or _IDENT.fullmatch(o.cluster_instance) is None:
        problems.append("cluster_instance_malformed")
    elif o.cluster_instance == state.cluster_instance:
        problems.append("cluster_instance_unchanged")  # a rebuild is always a new instance
    problems += verify_bootstrap(
        observation,
        freeze_sha256=state.freeze_sha256,
        campaign_dir=campaign_dir,
        repo_root=repo_root,
        topology_sha256=topology_sha256,
        now=now,
    )
    return tuple(problems)


def verify_bootstrap(
    observation: RebuildObservation,
    *,
    freeze_sha256: str,
    campaign_dir: Path,
    repo_root: Path,
    topology_sha256: str,
    now: datetime,
) -> tuple[str, ...]:
    """Why a cluster bootstrapped in frozen campaign mode does not match the frozen campaign
    surface, as stable codes; () when it does (0022 §3 check 1, §16, A8): the bootstrap invariants
    clean, the freeze actually present equal to `freeze_sha256`, the bound topology the frozen one,
    the campaign image lock present, well formed and equal to the freeze's images, every relevant
    running image at exactly its locked digest and nothing else, and every cluster credential valid
    and unexpired. Every campaign rebuild runs it (verify_rebuild); the later live wiring runs it
    after the pre-qualification credential refresh too. Reads only; writes nothing."""
    problems: list[str] = []
    now = require_aware(now)
    o = observation
    if not isinstance(o, RebuildObservation):
        return ("observation_malformed",)
    if o.bootstrap_clean is not True:
        problems.append("bootstrap_invariants_not_clean")
    freeze = None
    try:
        read = read_freeze(Path(campaign_dir))
        if read.sha256 != freeze_sha256:
            problems.append("freeze_not_the_anchored_freeze")
        else:
            freeze = parse_freeze(read.raw)
    except FreezeError:
        problems.append("freeze_unavailable")
    if freeze is not None:
        frozen_topology = freeze.surface.get(TOPOLOGY_PATH)
        if topology_sha256 != frozen_topology or o.topology_sha256 != frozen_topology:
            problems.append("topology_not_the_frozen_topology")
    try:
        lock = read_campaign_lock(repo_root)
    except FreezeError:
        lock = None
        problems.append("image_lock_missing_or_malformed")
    if lock is not None and freeze is not None and lock != dict(freeze.images):
        problems.append("image_lock_not_the_frozen_images")
    try:
        running = parse_images(o.images, "images")  # a digest per reference, never a tag alone
    except EvidenceError:
        running = None
        problems.append("running_images_unsupported_identity")
    if running is not None and lock is not None:
        if set(running) != set(lock):
            problems.append("running_images_not_the_locked_set")
        if any(running.get(ref) not in (None, digest) for ref, digest in lock.items()):
            problems.append("running_image_digest_mismatch")
    try:
        creds = parse_cluster_credentials(o.cluster_credentials)
    except EvidenceError:
        creds = None
        problems.append("cluster_credentials_malformed")
    if creds is not None and any(
        not (creds[n].issued_at <= now < creds[n].expires_at) for n in CLUSTER_CREDENTIALS
    ):
        problems.append("cluster_credentials_not_valid")
    return tuple(problems)


# --- recording -----------------------------------------------------------------------------------


def record_rebuild(
    manifest_path: Path,
    raw: bytes,
    binding: Binding,
    *,
    result: RebuildResult,
    cluster_instance: str | None,
    at: str,
    qualification_run_ids: frozenset,
) -> bytes:
    """Append the bound rebuild's `cluster_rebuilt` (B1 validates it: A16.2, A16.3, A17.1,
    A17.2), then every STOP that now requires recording and needs no admission decision (a
    failed rebuild's halted-worker STOP, a condition-4 STOP), retained immediately. Returns the
    new manifest bytes. Refused unless `binding` is the manifest's one unconcluded binding."""
    events = parse_manifest(raw)
    if conclusion(binding, events) is not None:
        raise BindingError(f"{binding.stem} is already concluded")
    if _prefix_sha256(raw, binding.base_seq) != binding.base_sha256:
        raise BindingError(f"{binding.stem}: the manifest it was bound against is not this one")
    event = make_event(
        EventKind.CLUSTER_REBUILT,
        len(events),
        at,
        result=result.value,
        cluster_instance=cluster_instance if result is RebuildResult.VERIFIED else None,
        trigger_reservation_id=binding.authority.trigger_reservation_id,
    )
    raw = append(Path(manifest_path), raw, event, qualification_run_ids=qualification_run_ids)
    return record_stops(manifest_path, raw, at=at, qualification_run_ids=qualification_run_ids)


def record_stops(
    manifest_path: Path, raw: bytes, *, at: str, qualification_run_ids: frozenset
) -> bytes:
    """Retain every required STOP whose detail needs no admission decision (B2's
    record_required_stop builds it); stop at one that would need a decision."""
    while True:
        state = reconstruct(parse_manifest(raw), qualification_run_ids=qualification_run_ids)
        req = state.required_stop
        if req is None:
            return raw
        trigger = parse_manifest(raw)[req.trigger_seq]
        if trigger["kind"] == EventKind.ADMISSION_REFUSED.value:
            return raw  # only its own admission decision may record it (A19.5)
        raw = record_required_stop(
            Path(manifest_path), raw, at=at, qualification_run_ids=qualification_run_ids
        )
