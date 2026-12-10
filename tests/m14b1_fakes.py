"""Fabricated campaign manifests for the M14B-1 tests. Offline; no provider, no cluster."""

from __future__ import annotations

import uuid

from safeops.experiment.campaign import manifest as mf
from safeops.experiment.campaign import state as st
from safeops.experiment.campaign.manifest import EventKind
from safeops.experiment.campaign.schedule import Role, schedule_sha256

COMMIT = "1" * 40
MODEL = "claude-sonnet-5-5"
INSTANCE = "a" * 64  # a fabricated control-plane container id (0031's 2026-12-01 amendment §3)


def run_id(n: int) -> str:
    return str(uuid.UUID(int=n, version=4))


class Log:
    """Builds a canonical manifest event by event, as a later orchestrator would."""

    def __init__(self, *, commit: str = COMMIT, model: str = MODEL, qualification=frozenset()):
        self.events: list[dict] = []
        self.n = 0
        self.qualification = frozenset(qualification)
        self.instance = INSTANCE  # the instance the fake orchestrator observes before a launch
        self.add(
            EventKind.CAMPAIGN_OPENED,
            campaign_commit=commit,
            model_id=model,
            phase_a_schedule_sha256=schedule_sha256(Role.PHASE_A),
            do_nothing_schedule_sha256=schedule_sha256(Role.DO_NOTHING),
            cluster_instance=INSTANCE,
        )

    @property
    def last(self) -> int:
        """The seq of the latest event."""
        return len(self.events) - 1

    def _at(self) -> str:
        s = len(self.events)
        return (
            f"2027-01-0{1 + s // 86400 % 9}T{s // 3600 % 24:02d}:{s // 60 % 60:02d}:{s % 60:02d}Z"
        )

    def add(self, kind: EventKind, **fields) -> dict:
        e = mf.make_event(kind, len(self.events), self._at(), **fields)
        self.events.append(e)
        return e

    # --- reservations -------------------------------------------------------------------------

    def state(self, qualification=None) -> st.CampaignState:
        q = self.qualification if qualification is None else frozenset(qualification)
        return st.reconstruct(tuple(self.events), qualification_run_ids=q)

    def reserve(self, *, run=None, unit=None, position=None, attempt=None, role=None) -> str:
        s = self.state()
        nxt = s.next()
        p = nxt.position
        role = role or (p.role if p is not None else Role.PHASE_A)
        if p is None or p.role is not role:
            p = s.next_position(role) or s.plan[role][0]
        self.n += 1
        rid = str(uuid.UUID(int=10**6 + self.n, version=4))
        fid, seed, trial = unit or p.unit
        self.add(
            EventKind.ATTEMPT_RESERVED,
            reservation_id=rid,
            role=role.value,
            position=p.position if position is None else position,
            fault_id=fid,
            fault_seed=seed,
            trial_index=trial,
            attempt_number=(s.started[(role, p.position)] + 1) if attempt is None else attempt,
            run_id=run or run_id(self.n),
            campaign_commit=self.events[0]["campaign_commit"],
            model_id=self.events[0]["model_id"],
            cluster_instance=self.instance,
        )
        return rid

    def admit(self, rid: str) -> None:
        self.add(EventKind.ADMISSION_ACCEPTED, reservation_id=rid)

    def refuse(self, rid: str, check: str = "budget") -> None:
        self.add(EventKind.ADMISSION_REFUSED, reservation_id=rid, check=check)

    def abandon(self, rid: str) -> None:
        self.add(EventKind.RESERVATION_ABANDONED, reservation_id=rid)

    def start(self, rid: str) -> None:
        self.add(EventKind.ATTEMPT_STARTED, reservation_id=rid)

    def _run(self, rid: str) -> str:
        return next(e["run_id"] for e in self.events if e.get("reservation_id") == rid)

    def _path(self, rid: str) -> str:
        role = next(e["role"] for e in self.events if e.get("reservation_id") == rid)
        prefix = "runs" if role == "phase_a" else "do-nothing"
        return f"{prefix}/{self._run(rid)}.json"

    def complete(self, rid: str, *, sha: str = "a" * 64, reset: bool = True, recovered=False):
        self.add(
            EventKind.ATTEMPT_OUTCOME,
            reservation_id=rid,
            status="completed",
            record_path=self._path(rid),
            record_sha256=sha,
            discard=None,
            no_record=None,
            reset_verified=reset,
            recovered=recovered,
        )

    def discard(self, rid: str, phase="pre_agent", cause="no_steady_state", reset="auto") -> None:
        if reset == "auto":  # the record taxonomy: only a post-agent discard is cleaned up
            reset = True if phase == "post_agent" else None
        self.add(
            EventKind.ATTEMPT_OUTCOME,
            reservation_id=rid,
            status="discarded",
            record_path=self._path(rid),
            record_sha256="b" * 64,
            discard={"phase": phase, "cause": cause},
            no_record=None,
            reset_verified=reset,
            recovered=False,
        )

    def no_record(self, rid: str, reason="preflight_failure", entered=False) -> None:
        self.add(
            EventKind.ATTEMPT_OUTCOME,
            reservation_id=rid,
            status="no_record",
            record_path=None,
            record_sha256=None,
            discard=None,
            no_record={"reason": reason, "agent_stage_entered": entered},
            reset_verified=None,
            recovered=False,
        )

    def attempt(self, outcome: str = "complete", **kw) -> str:
        rid = self.reserve()
        self.admit(rid)
        self.start(rid)
        getattr(self, outcome)(rid, **kw)
        return rid

    def stop(
        self, reasons, *, trigger=None, role=None, position=None, detail: str = "owner review"
    ) -> int:
        """A campaign_stopped event with exactly these fields (reasons: a name or a list)."""
        reasons = [reasons] if isinstance(reasons, str) else list(reasons)
        self.add(
            EventKind.CAMPAIGN_STOPPED,
            reasons=reasons,
            trigger_seq=trigger,
            role=None if role is None else Role(role).value,
            position=position,
            detail=detail,
        )
        return self.last

    def review(self, stop_seq, disposition="resume", unit_disposition=None, note=None) -> int:
        self.add(
            EventKind.OWNER_REVIEW,
            stop_seq=stop_seq,
            disposition=disposition,
            unit_disposition=unit_disposition,
            note=note,
        )
        return self.last

    def rebuilt(self, result: str = "verified", trigger=None, instance="new") -> None:
        if instance == "new":
            instance = f"kind-{len(self.events)}" if result == "verified" else None
        self.add(
            EventKind.CLUSTER_REBUILT,
            result=result,
            cluster_instance=instance,
            trigger_reservation_id=trigger,
        )
        if result == "verified" and instance is not None:
            self.instance = instance

    def close(self, basis="normal_completion", termination=None, **override) -> None:
        """A close stating the log's own counts; `override` replaces any field."""
        s = self.state()
        fields = {"basis": basis, "termination_review_seq": termination}
        for role, name in ((Role.PHASE_A, "phase_a"), (Role.DO_NOTHING, "do_nothing")):
            fields[f"{name}_canonical"] = s.counts[role].canonical
            fields[f"{name}_terminally_missing"] = s.terminally_missing_positions(role)
            fields[f"{name}_unresolved"] = s.unresolved(role)
        fields.update(override)
        self.add(EventKind.CAMPAIGN_CLOSED, **fields)

    def terminate_and_close(self, reason="admission_or_budget") -> tuple[int, int]:
        """The owner-termination path (A15.6, A15.7): a signalled campaign-global STOP, a retained
        terminate review of exactly that STOP, then the close."""
        stop = self.stop(reason)
        review = self.review(stop, "terminate")
        self.close(basis="owner_termination", termination=review)
        return stop, review

    def raw(self) -> bytes:
        return b"".join(mf.serialize_event(e) for e in self.events)
