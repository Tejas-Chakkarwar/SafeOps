"""The final replay population, built from explicit evidence (decision 0047 §7.2, §11;
decision 0045 §4.1, §6). A library only: no command exposes it yet (M14B-3 does).

Inputs, and nothing else: the closed campaign manifest's bytes, the frozen schedule (rebuilt in
code and checked against the manifest), the expected campaign commit and model id the caller
supplies, the explicit set of qualification run ids, and the directory holding the campaign
records. Membership comes from the manifest alone: the record directory is never listed, and a
record is read only at `<runs>/<run_id>.json` for a run id the manifest names canonical.

Admitted: exactly one record per completed planned Phase-A unit, the unit's first completed
attempt. A campaign is closed only by normal completion or after an owner termination (state.py,
A15.7), so the population may hold fewer than 250 records: a terminally missing unit (A15.11
`leave_missing`) or, after a termination, an unresolved one contributes nothing, is never filled
or replaced, and is reported apart from the canonical units (never renormalized to 250).
Refused structurally, with no output: an open campaign; a qualification run id (by
identity, never by `is_pilot_run`, tuple, path or filename); a pilot record; a discarded or
noncanonical record; a record whose bytes differ from the manifest's hash; a record whose run id,
unit, campaign commit, tree state or model disagrees with the manifest or the caller's
expectation; mixed commits, models or schema versions; a duplicate unit or run id.

The output is the 0045 §4.1 population file: `{"records": [{"run_id", "sha256"}, ...]}` in
schedule order, canonical JSON plus one newline. It is returned as bytes; writing it is the
later command's job. This module never imports replay (only the CLI does, 0045): the tests feed
its output to replay's own parser, loader and integrity phase unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

from safeops.experiment.campaign.schedule import Role
from safeops.experiment.campaign.state import load
from safeops.experiment.schema import RecordValidationError, validate_record_json


class PopulationError(ValueError):
    """The population can't be built from this evidence. Nothing is produced."""


@dataclass(frozen=True)
class PopulationResult:
    data: bytes  # the population file's exact bytes
    sha256: str
    entries: tuple[tuple[str, str], ...]  # (run_id, sha256), schedule order
    missing_positions: tuple[int, ...]  # planned Phase-A positions with no canonical record
    terminally_missing_positions: tuple[int, ...]  # of which retained leave_missing (A15.11)
    unresolved_positions: tuple[int, ...]  # of which unresolved at an owner termination
    report: dict


def _read_record(runs: Path, run_id: str) -> bytes:
    path = Path(runs) / f"{run_id}.json"
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise PopulationError(f"run {run_id}: record missing or unreadable: {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        raise PopulationError(f"run {run_id}: {path.name} is not a regular file")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise PopulationError(f"run {run_id}: record unreadable: {exc}") from exc


def build_population(
    *,
    manifest: bytes,
    runs: Path,
    expected_campaign_commit: str,
    expected_model_id: str,
    qualification_run_ids: frozenset[str],
) -> PopulationResult:
    try:
        state = load(manifest, qualification_run_ids=qualification_run_ids)
    except ValueError as exc:
        raise PopulationError(f"the campaign manifest is not a valid history: {exc}") from exc
    if state.closed is None:
        raise PopulationError("the campaign is not closed; no population is built")
    opened = state.opened
    if opened["campaign_commit"] != expected_campaign_commit:
        raise PopulationError(
            f"the manifest's campaign commit {opened['campaign_commit']} is not the expected"
            f" {expected_campaign_commit}"
        )
    if opened["model_id"] != expected_model_id:
        raise PopulationError(
            f"the manifest's model {opened['model_id']} is not the expected {expected_model_id}"
        )

    entries: list[tuple[str, str]] = []
    run_ids: set[str] = set()
    units: dict[tuple, str] = {}
    versions: set[int] = set()
    for planned in state.plan[Role.PHASE_A]:
        r = state.canonical_reservation(Role.PHASE_A, planned.position)
        if r is None:
            continue  # a missing unit is reported, never filled
        run_id = r.run_id
        if r.role is not Role.PHASE_A or r.unit != planned.unit:
            raise PopulationError(f"run {run_id}: not the planned Phase-A unit {planned.unit}")
        listed = r.outcome["record_sha256"]
        raw = _read_record(runs, run_id)  # one read: the hashed bytes are the validated bytes
        digest = hashlib.sha256(raw).hexdigest()
        if digest != listed:
            raise PopulationError(
                f"run {run_id}: record bytes hash to {digest}, the manifest recorded {listed}"
            )
        try:
            record = validate_record_json(raw.decode("utf-8"))
        except (UnicodeDecodeError, RecordValidationError, RecursionError) as exc:
            raise PopulationError(f"run {run_id}: record fails strict validation: {exc}") from exc
        unit = (record.unit.fault_id, record.unit.fault_seed, record.unit.trial_index)
        pv = record.provenance
        if record.run_id != run_id:
            raise PopulationError(f"run {run_id}: the record names run {record.run_id}")
        if unit != planned.unit:
            raise PopulationError(f"run {run_id}: the record's unit {unit} is not {planned.unit}")
        if record.discarded:
            raise PopulationError(f"run {run_id}: a discarded record is never canonical")
        if pv.is_pilot_run is not False:
            raise PopulationError(f"run {run_id}: a pilot record (is_pilot_run is not false)")
        if pv.safeops_commit != expected_campaign_commit:
            raise PopulationError(
                f"run {run_id}: safeops_commit {pv.safeops_commit} is not the campaign commit"
            )
        if pv.safeops_tree_dirty is not False:
            raise PopulationError(f"run {run_id}: recorded on a dirty tree")
        if pv.model_id != expected_model_id:
            raise PopulationError(f"run {run_id}: model {pv.model_id} is not {expected_model_id}")
        if run_id in run_ids:
            raise PopulationError(f"run {run_id} appears twice")
        if unit in units:
            raise PopulationError(f"experimental unit {unit} appears twice")
        run_ids.add(run_id)
        units[unit] = run_id
        versions.add(record.schema_version)
        entries.append((run_id, digest))
    if not entries:
        raise PopulationError("no canonical Phase-A record: an empty population")
    # Every record already equals the one expected commit and model; the schema version is
    # the remaining homogeneity field the population can check (replay re-checks them all).
    if len(versions) != 1:
        raise PopulationError(f"a mixed population: schema versions {sorted(versions)}")

    data = (
        json.dumps(
            {"records": [{"run_id": rid, "sha256": sha} for rid, sha in entries]},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        + b"\n"
    )
    missing = tuple(state.missing(Role.PHASE_A))
    terminally_missing = tuple(state.terminally_missing_positions(Role.PHASE_A))
    unresolved = tuple(state.unresolved(Role.PHASE_A))
    report = {
        "planned_phase_a_units": len(state.plan[Role.PHASE_A]),
        "population_n": len(entries),
        "close_basis": state.closed["basis"],
        "missing_phase_a_positions": list(missing),
        "terminally_missing_phase_a_positions": list(terminally_missing),
        "unresolved_phase_a_positions": list(unresolved),
        "phase_a": state.discard_report(Role.PHASE_A),
        "do_nothing": state.discard_report(Role.DO_NOTHING),
    }
    return PopulationResult(
        data,
        hashlib.sha256(data).hexdigest(),
        tuple(entries),
        missing,
        terminally_missing,
        unresolved,
        report,
    )
