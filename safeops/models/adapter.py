"""The Anthropic model adapter: one SafeOps provider attempt is one streamed SDK request
(design §9, §11.4; decisions 0026 §4, 0027 §6-§8, the 0027 freeze and Milestone 9B-1
amendments, 0029).

    attempt:  start clock -> client.messages.stream(**request) -> get_final_message()
              -> stop clock -> one ledger row to the recorder -> a ProviderResponse
              (or the row, then a ProviderAttemptError saying transient or not)
    retries:  call_with_retries runs attempts until one succeeds, a non-transient failure
              (ProviderCallFailed) or MAX_PROVIDER_ATTEMPTS transient ones in a row
              (ProviderExhausted)

This is the provider boundary, not the investigation: it never dispatches a tool, numbers a
step or decides how an investigation ends. `stop_disposition` states 0027 §7's mapping for
the loop to apply.

- **The SDK never retries** (0029 rule 1): the client has `max_retries=0`, so one attempt is
  one HTTP request and one ledger row. SafeOps owns the policy: up to four attempts with a
  fixed backoff, classified here, never by the SDK's own retry rules or the `x-should-retry`
  header.
- **Every attempt is recorded the moment it ends**, success or failure, into a
  `ModelCallRecorder` the caller owns (0026 §4.5): the runner keeps its reference, so a raise
  anywhere later leaves the rows in place. A failed attempt's usage is unknown: all four
  counters null, never zero (0026 §4.4). An interrupt (a BaseException) records nothing and
  propagates: a pre-R2 operator abort writes no run record (0026, 9B-1 amendment).
- **Latency** (CF1): monotonic, from just before the stream is opened until its final message
  is read or the attempt raises. Request building, normalization and backoff are outside it.
- **Replay** (0027 §6): the response's content blocks are kept exactly as the SDK returned
  them, thinking blocks and signatures included, for the next request's assistant turn. They
  are held for the provider only: not in repr, not in the ledger, never in the record.
- **No secrets**: the client reads the API key from the environment (0029 rule 2), and
  failure messages carry only exception class, status, error type and request id.

The SDK is imported only inside functions (0029 rule 3), so importing this module loads no
provider client.
"""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from safeops.agent.output import MAX_PROVIDER_ATTEMPTS
from safeops.models.request import MODEL_ID, REQUEST_TIMEOUT_S, SDK_MAX_RETRIES

# --- failures ------------------------------------------------------------------------------------


class ProviderError(Exception):
    """A provider-boundary failure."""


class ProviderAttemptError(ProviderError):
    """One attempt failed; its row is already recorded. `transient` decides whether another
    attempt follows."""

    def __init__(self, transient: bool, detail: str) -> None:
        self.transient = transient
        kind = "transient" if transient else "non-transient"
        super().__init__(f"{kind} provider failure: {detail}")


class ProviderExhausted(ProviderError):
    """MAX_PROVIDER_ATTEMPTS transient failures in a row (§9): the loop ends
    PROVIDER_FAILURE, which the runner discards at route_proposal. Not an agent outcome."""


class ProviderCallFailed(ProviderError):
    """A non-transient failure: never retried. It ends the agent stage as an infrastructure
    failure, with the ledger kept (0026, Milestone 9A review amendment)."""


class HarnessLimitReached(ProviderError):
    """`max_tokens` or `model_context_window_exceeded` (0027 §7): SafeOps asked for too little
    room. An infrastructure failure, never invalid_output and never provider_failure."""


class ProviderResponseBudgetExceeded(ProviderError):
    """The investigation used all MAX_PROVIDER_RESPONSES successful responses and the last
    one neither ended it nor reached STEP_LIMIT (0027, M9B-1 review closure). The provider
    works; SafeOps' response budget is spent. An agent-stage infrastructure failure through the
    runner's ordinary fallback, never provider_failure and never STEP_LIMIT. Distinct from
    HarnessLimitReached on purpose: the class name is how a stored record is counted."""


# The stored identity of a response-budget discard. The runner writes a discard's error as
# "<exception class>: <message>", so a record of this failure begins with exactly this prefix.
# Derived from the class, never retyped: Milestone 10's count imports this constant.
PROVIDER_RESPONSE_BUDGET_ERROR_PREFIX = f"{ProviderResponseBudgetExceeded.__name__}: "


class UnexpectedStopReason(ProviderError):
    """`pause_turn` or `stop_sequence` (impossible in SafeOps' configuration), or a stop
    reason 0027 §7 does not map. Fails loudly; the response's row is already recorded."""


class ProviderProtocolError(ProviderError):
    """A successful response whose shape breaks the frozen protocol: a `tool_use` stop
    without exactly one tool request (0027 §3, Milestone 9B-1 review), a final answer that
    still asks for a tool, or tool arguments that are not an object. An agent-stage
    infrastructure failure: never truncated to a first request, never skipped, never
    invalid_output. Its row is already recorded."""


class IncompleteStream(Exception):
    """The stream ended without a final stop reason: the SDK then returns a message with
    `stop_reason` None instead of raising. Treated like a dropped connection."""


# --- 0027 §7: what each stop reason means --------------------------------------------------------


class Stop(StrEnum):
    TOOL_USE = "tool_use"  # dispatch one tool if the step budget remains, else STEP_LIMIT
    ANSWER = "answer"  # end_turn: Termination.ANSWER
    REFUSAL = "refusal"  # Termination.REFUSAL, never retried, never inferred from prose


HARNESS_LIMIT_STOPS = frozenset({"max_tokens", "model_context_window_exceeded"})
IMPOSSIBLE_STOPS = frozenset({"pause_turn", "stop_sequence"})  # no server tools, no stops


def stop_disposition(stop_reason: str) -> Stop:
    """0027 §7's mapping, for a response that arrived. Raises for the rows that are not an
    agent outcome."""
    if stop_reason == "tool_use":
        return Stop.TOOL_USE
    if stop_reason == "end_turn":
        return Stop.ANSWER
    if stop_reason == "refusal":
        return Stop.REFUSAL
    if stop_reason in HARNESS_LIMIT_STOPS:
        raise HarnessLimitReached(f"the response stopped at {stop_reason}")
    if stop_reason in IMPOSSIBLE_STOPS:
        raise UnexpectedStopReason(f"{stop_reason} is impossible in SafeOps' configuration")
    raise UnexpectedStopReason(f"stop reason {stop_reason!r} is not mapped (0027 §7)")


# --- CF4: transient or not -----------------------------------------------------------------------

# The statuses SafeOps retries (0029): request timeout, conflict, rate limit, and every 5xx.
TRANSIENT_STATUS = frozenset({408, 409, 429})
# An `error` event inside a streamed 200 response is raised as a plain APIStatusError carrying
# that 200, so its status says nothing; the body's error.type does. These are the types of the
# transient statuses (409, 429, 500, 504, 529).
TRANSIENT_ERROR_TYPES = frozenset(
    {"conflict_error", "rate_limit_error", "api_error", "timeout_error", "overloaded_error"}
)


def is_transient(exc: BaseException) -> bool:
    """Whether a failed attempt may be retried (decision 0027, Milestone 9B-1 amendment).

    Transient: a connection failure or timeout before the response (APIConnectionError,
    APITimeoutError); a network failure, timeout or server protocol error while reading the
    stream (raised by the HTTP client unwrapped); HTTP 408, 409, 429 and 5xx; a mid-stream
    error event of a transient type; a stream that ended without a stop reason. Everything
    else is not: the other 4xx (400, 401, 402, 403, 404, 413, 422, ...), an invalid response,
    missing credentials, a local protocol or configuration error, and anything unknown."""
    import anthropic
    import httpx2

    if isinstance(exc, IncompleteStream | anthropic.APIConnectionError):
        return True
    if isinstance(exc, httpx2.TimeoutException | httpx2.NetworkError | httpx2.RemoteProtocolError):
        return True
    if isinstance(exc, anthropic.APIStatusError):
        if exc.status_code >= 400:
            return exc.status_code in TRANSIENT_STATUS or exc.status_code >= 500
        return exc.type in TRANSIENT_ERROR_TYPES
    return False


def describe(exc: BaseException) -> str:
    """A failure's identity without its payload: class, status, error type, request id."""
    parts = [type(exc).__name__]
    for name in ("status_code", "type", "request_id"):
        value = getattr(exc, name, None)
        if isinstance(value, int | str) and not isinstance(value, bool):
            parts.append(f"{name}={value}")
    return " ".join(parts)


# --- the ledger ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class AttemptRecord:
    """One provider attempt, in the run record's `model_calls` shape (0026 §4.4) minus its
    index, which the recorder assigns."""

    outcome: str  # "response" | "provider_error"
    stop_reason: str | None
    refusal_category: str | None
    tokens_in: int | None
    tokens_out: int | None
    cache_read_input_tokens: int | None
    cache_creation_input_tokens: int | None
    latency_ms: float

    @classmethod
    def failed(cls, latency_ms: float) -> AttemptRecord:
        """No response: nothing about it is known but how long it took."""
        return cls("provider_error", None, None, None, None, None, None, latency_ms)

    def to_record(self, call_index: int) -> dict:
        return {
            "call_index": call_index,
            "outcome": self.outcome,
            "stop_reason": self.stop_reason,
            "refusal_category": self.refusal_category,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "latency_ms": self.latency_ms,
        }


class ModelCallRecorder:
    """The runner-owned attempt ledger (0026 §4.5). `entries` is the list the run record's
    `model_calls` is written from: pass the runner's own list, so rows survive however the
    agent stage ends."""

    def __init__(self, entries: list[dict] | None = None) -> None:
        self.entries: list[dict] = [] if entries is None else entries

    def record(self, attempt: AttemptRecord) -> None:
        self.entries.append(attempt.to_record(len(self.entries)))


def usage_record(message, latency_ms: float) -> AttemptRecord:
    """A response's row. tokens_in is input + cache creation + cache read (0026 §4.1),
    unknown (null) when either cache counter is: never a partial sum."""
    u = message.usage
    read, created = u.cache_read_input_tokens, u.cache_creation_input_tokens
    tokens_in = None if read is None or created is None else u.input_tokens + created + read
    category = None
    if message.stop_reason == "refusal" and message.stop_details is not None:
        category = message.stop_details.category  # may itself be null (0026 §4.4)
    return AttemptRecord(
        outcome="response",
        stop_reason=message.stop_reason,
        refusal_category=category,
        tokens_in=tokens_in,
        tokens_out=u.output_tokens,
        cache_read_input_tokens=read,
        cache_creation_input_tokens=created,
        latency_ms=latency_ms,
    )


# --- one attempt ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolUse:
    id: str
    name: str
    input: object


@dataclass(frozen=True)
class ProviderResponse:
    """One successful attempt, normalized. `content` is the provider's block list unmodified,
    for replay only (0027 §6)."""

    model: str
    stop_reason: str
    refusal_category: str | None
    latency_ms: float
    content: tuple = field(repr=False)

    @property
    def text(self) -> str:
        """The answer text: the text blocks in order. Thinking is never part of it."""
        return "".join(block.text for block in self.content if block.type == "text")

    @property
    def tool_uses(self) -> tuple[ToolUse, ...]:
        """The tool requests, with their inputs copied: whatever the loop does with the
        arguments can never alter the content replayed to the provider (0027 §6)."""
        return tuple(
            ToolUse(block.id, block.name, copy.deepcopy(block.input))
            for block in self.content
            if block.type == "tool_use"
        )

    def assistant_message(self) -> dict:
        """The assistant turn to append before this response's tool result: the received
        content, block for block, in order, nothing rebuilt, filtered or dropped."""
        return {"role": "assistant", "content": list(self.content)}


def make_client(*, http_client=None):
    """The official client, SafeOps-configured: no SDK retries, an explicit timeout, the key
    from the environment (no api_key argument)."""
    import anthropic

    kwargs: dict = {"max_retries": SDK_MAX_RETRIES, "timeout": REQUEST_TIMEOUT_S}
    if http_client is not None:
        kwargs["http_client"] = http_client
    return anthropic.Anthropic(**kwargs)


# 0027, Milestone 9B-1 amendment: the waits before retries 1, 2 and 3. Fixed (one worker, no
# jitter needed) and recorded; `retry-after` is not consulted.
BACKOFF_S = (2.0, 4.0, 8.0)


class AnthropicAdapter:
    def __init__(
        self,
        client=None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._client = make_client() if client is None else client
        self._monotonic = monotonic
        self._sleep = sleep

    def attempt(self, request: dict, recorder: ModelCallRecorder) -> ProviderResponse:
        """One provider attempt: one streamed request, one ledger row."""
        start = self._monotonic()
        try:
            with self._client.messages.stream(**request) as stream:
                message = stream.get_final_message()
            latency_ms = (self._monotonic() - start) * 1000.0
            if message.stop_reason is None:
                raise IncompleteStream("the stream ended without a stop reason")
            row = usage_record(message, latency_ms)
        except Exception as exc:
            recorder.record(AttemptRecord.failed((self._monotonic() - start) * 1000.0))
            raise ProviderAttemptError(is_transient(exc), describe(exc)) from exc
        recorder.record(row)
        if message.model != MODEL_ID:  # 0027 §8: a harness and provenance failure
            raise ProviderAttemptError(
                False, f"the response came from {message.model!r}, not {MODEL_ID!r}"
            )
        return ProviderResponse(
            model=message.model,
            stop_reason=message.stop_reason,
            refusal_category=row.refusal_category,
            latency_ms=latency_ms,
            content=tuple(message.content),
        )

    def call(self, request: dict, recorder: ModelCallRecorder) -> ProviderResponse:
        """One logical provider call: attempts under SafeOps' retry policy."""
        return call_with_retries(lambda: self.attempt(request, recorder), sleep=self._sleep)


def call_with_retries(
    attempt: Callable[[], ProviderResponse], *, sleep: Callable[[float], None]
) -> ProviderResponse:
    """§9: one initial attempt and at most three retries, each after its BACKOFF_S wait, for
    transient failures only. Each attempt records its own row before this sees the result."""
    for n in range(MAX_PROVIDER_ATTEMPTS):
        try:
            return attempt()
        except ProviderAttemptError as exc:
            if not exc.transient:
                raise ProviderCallFailed(str(exc)) from exc
            if n == MAX_PROVIDER_ATTEMPTS - 1:
                raise ProviderExhausted(
                    f"{MAX_PROVIDER_ATTEMPTS} transient failures in a row; the last: {exc}"
                ) from exc
            sleep(BACKOFF_S[n])
    raise AssertionError("unreachable: every attempt returns or raises")
