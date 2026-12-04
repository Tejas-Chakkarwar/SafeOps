"""The durable call journal and the guarded provider boundary of one smoke attempt (0040 A).

The runner's in-memory `model_calls` list is not enough for §A6: a process can die after a
provider charge and before the RunRecordV4 exists. So every row the production recorder
records is also written, reloaded and validated under the attempt's calls/ before control
returns to the adapter, and so before any further provider request.

If a row can't be made durable, the journal fails for good: the recorder raises (an ordinary
Exception, not the adapter's ProviderAttemptError, so nothing retries it), and the guarded
client refuses every later request before it reaches the provider. The attempt path ends with
no close, so the attempt stays opened and reconstructs as UNRECONCILED.

The production loop is unchanged: the same `agent_factory`, `AnthropicAdapter` and
`ModelCallRecorder` row shape; only the recorder and the client the factory receives are the
smoke's. The provider client is built at the agent stage, as production builds it: building or
scanning a smoke resolves no credential.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from safeops.experiment.qualification.bundle import MAX_TEXT, BundleWriteError, persist
from safeops.experiment.smoke import evidence as E
from safeops.experiment.smoke import protocol as S
from safeops.models.adapter import ModelCallRecorder


class JournalWriteError(Exception):
    """A call-journal row couldn't be written, reloaded and validated, or a request was refused
    after the journal failed. No further provider request is made in this attempt."""


class ProviderRequestRefused(Exception):
    """The guarded client refused a request: the attempt isn't open, is sealed, or its journal
    has failed. The request never reached the provider."""


class AttemptJournal:
    def __init__(
        self, root: Path, attempt_id: str, clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    ) -> None:
        self.attempt_id = attempt_id
        self.directory = S.attempt_dir(root, attempt_id) / S.CALLS
        self._clock = clock
        self.failed: str | None = None
        self.permitted = False  # set once the attempt-opened record is durable
        self.sealed = False  # set once the attempt's path has ended, before its close
        self.count = 0

    def permit(self) -> None:
        self.permitted = True

    def seal(self) -> None:
        self.sealed = True

    def fail(self, reason: str) -> None:
        if self.failed is None:
            self.failed = reason[:MAX_TEXT]

    def refusal(self) -> str | None:
        if self.failed is not None:
            return f"the call journal failed: {self.failed}"
        if not self.permitted:
            return "the attempt-opened record isn't durable yet"
        if self.sealed:
            return "the attempt's path has ended"
        return None

    def append(self, row: dict) -> None:
        """Write, reload and validate one row; on any failure the journal fails for good."""
        if self.failed is not None:
            raise JournalWriteError(f"the call journal already failed: {self.failed}")
        try:
            if row.get("call_index") != self.count:
                raise ValueError(f"row {row.get('call_index')} out of order (next {self.count})")
            record = E.CallJournalRow(
                kind="m11d_smoke_call",
                format_version=E.FORMAT_VERSION,
                attempt_id=self.attempt_id,
                journaled_at=self._clock(),
                call=row,
            )
            persist(record, self.directory / f"{self.count:06d}.json", E.CallJournalRow)
        except (BundleWriteError, ValueError, TypeError, OSError) as exc:
            self.fail(f"row {row.get('call_index')}: {type(exc).__name__}: {exc}")
            raise JournalWriteError(f"call-journal row not durable: {self.failed}") from exc
        self.count += 1


class JournalingRecorder(ModelCallRecorder):
    """The production recorder over the runner's own `model_calls` list, plus the journal: each
    row is durable before the adapter sees `record` return."""

    def __init__(self, entries: list[dict], journal: AttemptJournal) -> None:
        super().__init__(entries)
        self.journal = journal

    def record(self, attempt) -> None:
        if self.journal.failed is not None:
            # A refused request recorded as failed would be a row for a request that never
            # happened; a failed journal accepts nothing more.
            raise JournalWriteError(f"the call journal failed: {self.journal.failed}")
        super().record(attempt)
        self.journal.append(self.entries[-1])


class _GuardedMessages:
    def __init__(self, client: GuardedClient) -> None:
        self._client = client

    def stream(self, **kwargs):
        reason = self._client.journal.refusal()
        if reason is not None:
            self._client.journal.fail(f"a provider request was refused: {reason}")
            raise ProviderRequestRefused(reason)
        return self._client.inner.messages.stream(**kwargs)


class GuardedClient:
    """The provider client of one smoke attempt: every request is checked against the journal
    first, and refused before it reaches the provider unless the attempt is open and its
    journal intact."""

    def __init__(self, journal: AttemptJournal, inner) -> None:
        self.journal = journal
        self.inner = inner

    @property
    def messages(self) -> _GuardedMessages:
        return _GuardedMessages(self)


def smoke_agent_factory(
    journal: AttemptJournal,
    *,
    client=None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
):
    """The runner's per-run agent factory for one smoke attempt: the production factory, given
    the guarded client and the journaling recorder over the runner's own list. As in
    production, the provider client (and its credential) is built when the run's agent is
    built, at the agent stage, which is after the attempt-opened record is durable. Building
    this factory, or the runner that holds it, builds no client."""
    from safeops.agent.loop import agent_factory
    from safeops.models.adapter import make_client

    def build(recorder: ModelCallRecorder, tool_context):
        inner = make_client() if client is None else client
        production = agent_factory(
            client=GuardedClient(journal, inner), monotonic=monotonic, sleep=sleep
        )
        return production(JournalingRecorder(recorder.entries, journal), tool_context)

    build.smoke_journal = journal  # the coordinator checks the runner holds this attempt's
    return build
