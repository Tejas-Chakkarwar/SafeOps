"""Campaign close and the replay population file (decision 0047 A15.6, A15.7, A15.11, A17.2,
A19.4, A19.9, §7.2; decision 0045 §4.1, §6; the B3b-2b handovers' frozen close and population
semantics). M14B-3b-2b-2.

**Close goes through B1's fold, unchanged.** `CampaignClose.close` states the log's own close
fields (exactly the values B1's `_close` derives: the basis is `owner_termination` iff the log
retains an owner `terminate` review, and each role's canonical count, terminally missing and
unresolved positions) and appends `campaign_closed` through `state.append`, which validates the
extended log with B1's fold before anything is written. B1 alone decides eligibility: a normal
completion needs every planned position of every role canonical or terminally missing, no STOP,
no outstanding obligation and no pending re-attempt; an owner termination needs every retained STOP
resolved by its own review (A17.2). This module adds no eligibility rule, no phase, no flag and no
milestone check: a normal close is refused now only because B1's fold finds the do-nothing
positions unresolved, and the same code closes once they are resolved. Close runs under the
campaign lock (N-8), writes only the one `campaign_closed` event, and never opens a record. A
repeat after a close is reported, with nothing written. Before the fold, the retained
reconciliation evidence is cross-checked against the log (A19.4: "cross-checked at status, close
and population"); a contradiction fails closed.

**The population is B1's, written verbatim.** `write_population` reads the closed manifest once
(read-only: no campaign lock; the manifest is replaced atomically, so no torn read), takes the
trusted qualification run ids from the retained qualification under the manifest's own anchor,
reads the expected campaign commit and model from `freeze.json`, whose bytes must hash to that
anchor (A18.2), cross-checks the reconciliation evidence (A19.4), and calls B1's
`population.build_population` unchanged: membership comes from the manifest alone (the first
completed record of each planned Phase-A unit), qualification run ids are refused by identity,
pilot, smoke, discarded, noncanonical, do-nothing and foreign records never enter, and each digest
is of the record's exact stored bytes (one read; never deserialized and reserialized). B1's bytes
(the 0045 §4.1 file, canonical JSON plus one newline, schedule order) are then published at the
operator's explicit `--out` (A19.9): the complete bytes are written and fsynced under a temporary
name in the same directory, then hard-linked to `--out` (atomic, and refused if `--out` exists),
so `--out` is either absent or the complete file, never partial; the directory is synced and the
file read back. `--out` is never overwritten, never under a `data/runs/` directory, never inside
the campaign directory (its evidence: manifest, records, attempts, reconciliations, bindings, the
lock) or the qualification root; containment is decided by directory identity, so a symlink or a
case alias can't route around it. Records and the manifest are never written. A termination close
yields the population of its canonical records (B1; 0047 A15.6 "the eventual population",
A15.11); a closed campaign without any canonical Phase-A record has no population (B1: empty).

Results (commands.Code): `OK` (0) closed, or already closed with nothing written; `REFUSED` (12)
refused with nothing written (no campaign, a held lock, no qualification authority, or B1's fold
refusing the close, named with B1's own reason and next action); `OPERATOR` (14) the close was
published but its directory sync failed, so its durability is uncertain: run close again, which
reports the retained close (population: the complete file is at `--out`, its directory sync
failed); `INTEGRITY` (16) retained evidence is contradictory or malformed (population: any B1
refusal of a closed campaign's evidence, a freeze that is not the anchor, a read-back mismatch).
A population is `REFUSED` (12) with nothing written for an existing or forbidden `--out`, a missing
directory, no campaign, an open campaign, no qualification authority, no readable freeze or no
canonical Phase-A record.
"""

from __future__ import annotations

import json
import os
import stat
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.experiment.campaign import population as pop
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign import reconciliation as rc
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.durable import read_regular, sync_directory, write_once
from safeops.experiment.campaign.execution.commands import Code, Outcome, classify
from safeops.experiment.campaign.execution.phase_a import MANIFEST_NAME, RECORDS_DIR, PhaseARefused
from safeops.experiment.campaign.freeze import parse_freeze, read_freeze
from safeops.experiment.campaign.manifest import (
    FREEZE_ANCHOR_FIELD,
    CloseBasis,
    EventKind,
    ManifestDurabilityUncertain,
    ManifestError,
    make_event,
    parse_manifest,
)
from safeops.experiment.campaign.oplock import campaign_operation
from safeops.experiment.campaign.schedule import Role


class CloseRefused(PhaseARefused):
    """B1's fold refuses the close. Nothing was written."""

    def __init__(self, message: str, *, next_action: str) -> None:
        super().__init__(message)
        self.lines = (f"B1 next: {next_action}",)


class PopulationRefused(PhaseARefused):
    """No population file is written now. Nothing was written."""


class EvidenceIntegrityError(Exception):
    """Retained campaign evidence contradicts the log. Nothing was written (fail-closed)."""


class DurabilityUncertain(Exception):
    """A write was published but could not be made durable: rerun the command to confirm."""


def _at(clock: Callable[[], datetime]) -> str:
    return clock().strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _now() -> datetime:
    return datetime.now(UTC)


# --- shared reads ---------------------------------------------------------------------------


def read_manifest(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise PhaseARefused("no regular campaign manifest: open the campaign first")
    return path.read_bytes()


def trusted_run_ids(raw: bytes, qualification_root: Path) -> frozenset[str]:
    """The qualification's trusted run ids, from its retained manifest under the campaign's own
    freeze anchor (A19.1), exactly as the Phase-A service reads them; never a caller's list."""
    events = parse_manifest(raw)
    if not events:
        raise EvidenceIntegrityError("the campaign manifest holds no event")
    anchor = events[0].get(FREEZE_ANCHOR_FIELD)
    if anchor is None:
        raise PhaseARefused("not a final-campaign manifest: no freeze anchor")
    try:
        return q.require_qualification_success(qualification_root, anchor)
    except (q.QualificationRefused, q.QualificationError) as exc:
        raise PhaseARefused(f"no qualification authority: {exc}") from None


def reconciliation_problems(raw: bytes, campaign_dir: Path) -> tuple[str, ...]:
    """A19.4's decision-boundary cross-check, B3a's `verify_retained` unchanged."""
    return rc.verify_retained(
        rc.campaign_reconciliations(raw),
        Path(campaign_dir) / rc.CAMPAIGN_RECONCILIATIONS,
        role=rc.ReconciliationRole.PHASE_A,
    )


def _consistent(raw: bytes, campaign_dir: Path) -> None:
    problems = reconciliation_problems(raw, campaign_dir)
    if problems:
        raise EvidenceIntegrityError(
            "the retained reconciliation evidence contradicts the campaign manifest (A19.4): "
            + ", ".join(problems)
        )


# --- close ----------------------------------------------------------------------------------


def close_fields(state: st.CampaignState) -> dict:
    """The log's own close fields: what B1's `_close` derives and requires the event to state."""
    terminated = state.terminated_by is not None
    basis = CloseBasis.OWNER_TERMINATION if terminated else CloseBasis.NORMAL_COMPLETION
    fields: dict = {"basis": basis.value, "termination_review_seq": state.terminated_by}
    for role in Role:
        fields[f"{role.value}_canonical"] = state.counts[role].canonical
        fields[f"{role.value}_terminally_missing"] = state.terminally_missing_positions(role)
        fields[f"{role.value}_unresolved"] = state.unresolved(role)
    return fields


@dataclass(frozen=True)
class Closed:
    created: bool  # False: the campaign was already closed and nothing was written
    event: dict  # the retained campaign_closed event
    state: st.CampaignState


class CampaignClose:
    """Close the campaign through B1's fold, unchanged (see the module docstring)."""

    def __init__(
        self,
        *,
        campaign_dir: Path,
        qualification_root: Path,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.campaign_dir = Path(campaign_dir)
        self.qualification_root = Path(qualification_root)
        self._clock = clock

    @property
    def manifest_path(self) -> Path:
        return self.campaign_dir / MANIFEST_NAME

    def close(self) -> Closed:
        read_manifest(self.manifest_path)  # no campaign: refused before the lock creates anything
        return self._close()

    @campaign_operation
    def _close(self) -> Closed:
        raw = read_manifest(self.manifest_path)  # the authoritative read, under the lock
        trusted = trusted_run_ids(raw, self.qualification_root)
        events = parse_manifest(raw)
        state = st.reconstruct(events, qualification_run_ids=trusted)
        _consistent(raw, self.campaign_dir)
        if state.closed is not None:
            return Closed(False, state.closed, state)
        event = make_event(
            EventKind.CAMPAIGN_CLOSED, len(events), _at(self._clock), **close_fields(state)
        )
        try:
            new = st.append(self.manifest_path, raw, event, qualification_run_ids=trusted)
        except ManifestDurabilityUncertain as exc:
            raise DurabilityUncertain(
                f"campaign_closed was published but its durability is uncertain ({exc}); run"
                " `safeops campaign close` again: it reports the retained close"
            ) from None
        except ManifestError as exc:
            raise CloseRefused(
                f"B1's fold refuses the close (nothing written): {exc}",
                next_action=state.next().action.value,
            ) from None
        done = st.load(new, qualification_run_ids=trusted)
        return Closed(True, done.closed, done)


def close(where) -> Outcome:
    """`safeops campaign close` (A19.9: no options)."""
    done = CampaignClose(
        campaign_dir=where.campaign_dir, qualification_root=where.qualification_root
    ).close()
    e = done.event
    verb = "closed" if done.created else "already closed (nothing written)"
    lines = [
        f"campaign {verb} at event {e['seq']}: basis {e['basis']}, termination review"
        f" {e['termination_review_seq']}"
    ]
    for role in Role:
        lines.append(
            f"{role.value}: canonical {e[f'{role.value}_canonical']}, terminally missing"
            f" {e[f'{role.value}_terminally_missing']}, unresolved"
            f" {len(e[f'{role.value}_unresolved'])}"
        )
    return Outcome(Code.OK, tuple(lines))


# --- the population ---------------------------------------------------------------------------

DATA, RUNS = "data", "runs"


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        st_ = os.stat(path)
    except OSError:
        return None
    return (st_.st_dev, st_.st_ino) if stat.S_ISDIR(st_.st_mode) else None


def check_out(out: Path, where) -> Path:
    """`--out` must be new, in an existing directory, never under a `data/runs/` directory and
    never inside the campaign directory or the qualification root. Containment is decided by
    directory identity over the output directory and every ancestor (symlinks resolved first)."""
    out = Path(out)
    if os.path.lexists(out):
        raise PopulationRefused(
            f"--out {out} already exists; a population file is never overwritten"
        )
    parent = Path(os.path.abspath(out)).parent
    if _identity(parent) is None:
        raise PopulationRefused(f"--out {out}: its directory does not exist")
    chain = [parent.resolve(), *parent.resolve().parents]
    ids = {_identity(d) for d in chain} - {None}
    forbidden = (
        (Path(where.repo_root) / DATA / RUNS, "the repository's data/runs/"),
        (Path(where.campaign_dir), "the campaign directory"),
        (Path(where.qualification_root), "the qualification root"),
    )
    for directory, name in forbidden:
        ident = _identity(directory)
        if ident is not None and ident in ids:
            raise PopulationRefused(f"--out {out} is inside {name}")
    for d in chain:
        if d.name == RUNS and d.parent.name == DATA:
            raise PopulationRefused(f"--out {out} is under a data/runs/ directory")
    return out


def _publish(out: Path, data: bytes) -> None:
    """Complete bytes under a temporary name (exclusive, fsynced), then an atomic hard link to
    `out` (refused if `out` exists): `out` is absent or complete, never partial."""
    tmp = out.parent / f".{out.name}.{uuid.uuid4().hex}.partial"
    try:
        write_once(tmp, data)
        try:
            os.link(tmp, out, follow_symlinks=False)
        finally:
            tmp.unlink(missing_ok=True)
    except FileExistsError:
        raise PopulationRefused(
            f"--out {out} appeared meanwhile; a population file is never overwritten"
        ) from None
    except OSError as exc:
        if os.path.lexists(out):
            raise
        raise PopulationRefused(f"the population file could not be written: {exc}") from None
    try:
        sync_directory(out.parent)
    except OSError as exc:
        raise DurabilityUncertain(
            f"{out} holds the complete population, but its directory sync failed ({exc})"
        ) from None


@dataclass(frozen=True)
class Written:
    path: Path
    result: pop.PopulationResult


def write_population(where, out: Path) -> Written:
    """The 0045 §6 population file of the closed campaign (see the module docstring)."""
    out = check_out(out, where)
    campaign_dir = Path(where.campaign_dir)
    raw = read_manifest(campaign_dir / MANIFEST_NAME)  # one read: the bytes B1 is given
    trusted = trusted_run_ids(raw, Path(where.qualification_root))
    state = st.load(raw, qualification_run_ids=trusted)
    if state.closed is None:
        raise PopulationRefused("the campaign is not closed; no population is built (0047 §7.2)")
    freeze = read_freeze(campaign_dir)
    if freeze.sha256 != state.freeze_sha256:
        raise EvidenceIntegrityError(
            f"freeze.json hashes to {freeze.sha256}, not the campaign's freeze anchor"
            f" {state.freeze_sha256}"
        )
    frozen = parse_freeze(freeze.raw)
    _consistent(raw, campaign_dir)
    if not state.counts[Role.PHASE_A].canonical:
        raise PopulationRefused("no canonical Phase-A record: an empty population (B1)")
    try:
        result = pop.build_population(
            manifest=raw,
            runs=campaign_dir / RECORDS_DIR,
            expected_campaign_commit=frozen.campaign_commit,
            expected_model_id=frozen.model_id,
            qualification_run_ids=trusted,
        )
    except pop.PopulationError as exc:
        raise EvidenceIntegrityError(f"B1 refuses the population: {exc}") from None
    _publish(out, result.data)
    if read_regular(out, limit=len(result.data) + 1) != result.data:
        raise EvidenceIntegrityError(f"{out} does not read back as the population written")
    return Written(out, result)


def population(where, out: Path) -> Outcome:
    """`safeops campaign population --out <file>` (A19.9: the output path is the only input)."""
    done = write_population(where, out)
    r = done.result
    return Outcome(
        Code.OK,
        (
            f"population written: {done.path}",
            f"sha256 {r.sha256}",
            f"records {len(r.entries)} of {r.report['planned_phase_a_units']} planned Phase-A"
            f" units; close basis {r.report['close_basis']}",
            f"terminally missing Phase-A positions {list(r.terminally_missing_positions)};"
            f" unresolved Phase-A positions {list(r.unresolved_positions)}",
            "accounting: " + json.dumps(r.report, sort_keys=True),
        ),
    )


# --- results --------------------------------------------------------------------------------


def _classify(exc: BaseException) -> Code | None:
    if isinstance(exc, DurabilityUncertain):
        return Code.OPERATOR
    if isinstance(exc, EvidenceIntegrityError):
        return Code.INTEGRITY
    return classify(exc)


def guarded(flow: Callable[[], Outcome]) -> Outcome:
    """Run a close or population flow; a campaign refusal becomes its Outcome."""
    try:
        return flow()
    except Exception as exc:
        code = _classify(exc)
        if code is None:
            raise
        return Outcome(code, (f"{type(exc).__name__}: {exc}", *getattr(exc, "lines", ())))
