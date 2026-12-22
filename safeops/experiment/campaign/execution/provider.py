"""The guarded provider request seam of one provider-backed M14 attempt (decision 0047 A19.3,
A19.4; after decision 0040's smoke journal).

**Structural order.** The runner calls the attempt's agent factory once, at stage AGENT. That
factory (`guarded_agent_factory`) first persists the durable agent-stage marker; only if that
succeeds does it build the provider client and the production agent. The client the production
adapter receives is a `GuardedClient`: every request (`messages.stream`, the one call the adapter
makes per provider attempt, retries included) first passes `RequestGate.check`, which refuses
unless
- the marker is durable: persisted by this process and read back from disk as this attempt's;
- the call journal has not failed; and
- every earlier request's row is already durable in the journal (journal.count == requests let
  through so far), so a response or provider error is journaled before another request.
Building the client, the adapter or the agent makes no request. There is no other path to the
provider: the production adapter only ever calls `messages.stream` on the client it was given.

**Journaling.** `JournalingRecorder` is the production `ModelCallRecorder` over the runner's own
`model_calls` list, plus the durable journal: each row is durable before the adapter sees
`record` return. Once the journal fails it records nothing more (a refused request never becomes
a row) and the gate refuses every later request.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from safeops.experiment.campaign.durable import AgentStageMarker, CallJournal, JournalWriteError
from safeops.models.adapter import ModelCallRecorder


class ProviderRequestRefused(Exception):
    """The gate refused a request before it reached the provider."""


class RequestGate:
    def __init__(self, marker: AgentStageMarker, journal: CallJournal) -> None:
        self.marker = marker
        self.journal = journal
        self.let_through = 0

    def check(self) -> None:
        reason = None
        if not self.marker.durable():
            reason = "the agent-stage marker is not durable"
        elif self.journal.failed is not None:
            reason = f"the call journal failed: {self.journal.failed}"
        elif self.journal.count != self.let_through:
            reason = "an earlier provider call is not yet durable in the journal"
        if reason is not None:
            self.journal.fail(f"a provider request was refused: {reason}")
            raise ProviderRequestRefused(reason)
        self.let_through += 1


class _GuardedMessages:
    def __init__(self, client: GuardedClient) -> None:
        self._client = client

    def stream(self, **kwargs):
        self._client.gate.check()
        return self._client.inner.messages.stream(**kwargs)


class GuardedClient:
    """The provider client of one attempt: the real client behind the request gate."""

    def __init__(self, gate: RequestGate, inner) -> None:
        self.gate = gate
        self.inner = inner

    @property
    def messages(self) -> _GuardedMessages:
        return _GuardedMessages(self)


class JournalingRecorder(ModelCallRecorder):
    def __init__(self, entries: list[dict], journal: CallJournal) -> None:
        super().__init__(entries)
        self.journal = journal

    def record(self, attempt) -> None:
        if self.journal.failed is not None:
            raise JournalWriteError(f"the call journal failed: {self.journal.failed}")
        super().record(attempt)
        self.journal.append(self.entries[-1])


def guarded_agent_factory(
    marker: AgentStageMarker,
    journal: CallJournal,
    *,
    client=None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
):
    """The runner's per-run agent factory for one attempt: the production factory, given the
    guarded client and the journaling recorder, built only after the marker is durable.
    Building this factory, or a runner holding it, builds no client and persists nothing."""

    def build(recorder: ModelCallRecorder, tool_context):
        marker.persist()  # A19.3: durable BEFORE any client, adapter or agent exists
        from safeops.agent.loop import agent_factory
        from safeops.models.adapter import make_client

        inner = make_client() if client is None else client
        gate = RequestGate(marker, journal)
        build.gate = gate
        production = agent_factory(
            client=GuardedClient(gate, inner), monotonic=monotonic, sleep=sleep
        )
        return production(JournalingRecorder(recorder.entries, journal), tool_context)

    build.marker = marker
    build.journal = journal
    build.gate = None
    return build
