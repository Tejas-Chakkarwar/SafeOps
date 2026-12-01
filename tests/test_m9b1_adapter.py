"""Milestone 9B-1: the Anthropic adapter, offline (decisions 0026 §4, 0027 §6-§8, the 0027
Milestone 9B-1 amendment, 0029).

The real SDK (2.14.0) is driven end to end over an in-process `httpx2.MockTransport`: real
request serialization, real server-sent-event parsing, real error classes and the real
`max_retries` behaviour. No network, no credential: the environment holds a placeholder that
is not a key, and the transport never forwards anything. Every clock and sleep is a fake.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import anthropic
import httpx2
import pytest

from safeops.experiment.schema import ModelCallUsage
from safeops.models import adapter as A
from safeops.models.adapter import (
    BACKOFF_S,
    AnthropicAdapter,
    AttemptRecord,
    HarnessLimitReached,
    ModelCallRecorder,
    ProviderAttemptError,
    ProviderCallFailed,
    ProviderExhausted,
    Stop,
    UnexpectedStopReason,
    call_with_retries,
    describe,
    is_transient,
    make_client,
    stop_disposition,
)
from safeops.models.request import MODEL_ID, REQUEST_TIMEOUT_S, build_request

ROOT = Path(__file__).resolve().parent.parent
PLACEHOLDER = "offline-placeholder-not-a-credential"
INCIDENT = [{"role": "user", "content": [{"type": "text", "text": "{}"}]}]
USAGE = {
    "input_tokens": 4,
    "output_tokens": 70,
    "cache_creation_input_tokens": 132,
    "cache_read_input_tokens": 2157,
}


@pytest.fixture(autouse=True)
def placeholder_key(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", PLACEHOLDER)


# --- a server-sent-event provider, in process --------------------------------------------------


def sse(events: list[dict]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


THINKING = {"type": "thinking", "thinking": "", "signature": "SYNTHETIC-SIGNATURE-0001"}


def stream_events(
    blocks: list[dict],
    stop_reason: str | None,
    *,
    usage: dict | None = None,
    stop_details: dict | None = None,
    model: str = MODEL_ID,
    end: bool = True,
) -> list[dict]:
    """The event sequence of one streamed message: start, each block, then the stop."""
    u = dict(USAGE if usage is None else usage)
    start = {k: v for k, v in u.items() if k != "output_tokens"} | {"output_tokens": 1}
    events: list[dict] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_offline",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": start,
            },
        }
    ]
    for i, block in enumerate(blocks):
        if block["type"] == "thinking":
            events += [
                {"type": "content_block_start", "index": i, "content_block": dict(THINKING)},
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "signature_delta", "signature": block["signature"]},
                },
            ]
        elif block["type"] == "text":
            events += [
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "text", "text": ""},
                },
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "text_delta", "text": block["text"]},
                },
            ]
        else:  # tool_use
            events += [
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {
                        "type": "tool_use",
                        "id": block["id"],
                        "name": block["name"],
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(block["input"]),
                    },
                },
            ]
        events.append({"type": "content_block_stop", "index": i})
    if end:
        events += [
            {
                "type": "message_delta",
                "delta": {
                    "stop_reason": stop_reason,
                    "stop_sequence": None,
                    "stop_details": stop_details,
                },
                "usage": {"output_tokens": u["output_tokens"]},
            },
            {"type": "message_stop"},
        ]
    return events


def ok(events: list[dict]) -> httpx2.Response:
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=sse(events))


def status(code: int, error_type: str = "api_error") -> httpx2.Response:
    body = {"type": "error", "error": {"type": error_type, "message": "offline test error"}}
    return httpx2.Response(code, json=body, headers={"request-id": "req_offline"})


class Server:
    """Serves queued responses, one per HTTP request, and keeps every request body."""

    def __init__(self, *responses, clock=None, request_s: float = 0.0) -> None:
        self.responses = list(responses)
        self.bodies: list[dict] = []
        self.clock, self.request_s = clock, request_s

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        if self.clock is not None:
            self.clock.advance(self.request_s)
        out = self.responses.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out() if callable(out) else out

    def client(self):
        return make_client(http_client=httpx2.Client(transport=httpx2.MockTransport(self)))


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t, self.readings = t, 0

    def __call__(self) -> float:
        self.readings += 1
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


class SlowBody(httpx2.SyncByteStream):
    """A response body that takes `seconds` of fake time to read, then optionally fails."""

    def __init__(self, body: bytes, clock: Clock, seconds: float, fail: Exception | None = None):
        self.body, self.clock, self.seconds, self.fail = body, clock, seconds, fail

    def __iter__(self):
        half = len(self.body) // 2
        yield self.body[:half]
        self.clock.advance(self.seconds)
        if self.fail is not None:
            raise self.fail
        yield self.body[half:]


def adapter(server: Server, clock: Clock | None = None, sleeps: list | None = None):
    clock = clock or Clock()
    sleeps = [] if sleeps is None else sleeps

    def sleep(s: float) -> None:
        sleeps.append(s)
        clock.advance(s)

    return AnthropicAdapter(server.client(), monotonic=clock, sleep=sleep)


def tool_turn(**kw) -> httpx2.Response:
    blocks = [
        {"type": "thinking", "signature": "SYNTHETIC-SIGNATURE-0001"},
        {
            "type": "tool_use",
            "id": "toolu_offline_1",
            "name": "get_pods",
            "input": {"namespace": "testbed"},
        },
    ]
    return ok(stream_events(blocks, "tool_use", **kw))


def answer(text: str = '{"a": 1}', **kw) -> httpx2.Response:
    return ok(stream_events([{"type": "text", "text": text}], "end_turn", **kw))


def run(server: Server, **kw):
    recorder = ModelCallRecorder()
    result = adapter(server, **kw).attempt(build_request(INCIDENT), recorder)
    return result, recorder.entries


# --- the client: SafeOps' configuration, never the SDK's defaults (0029) ------------------------


def test_the_client_never_retries_and_has_the_recorded_timeout() -> None:
    client = make_client()
    assert client.max_retries == 0
    assert client.timeout == REQUEST_TIMEOUT_S == 600.0


def test_one_attempt_is_exactly_one_http_request() -> None:
    """With SDK retries on (its default is 2), a 529 would be retried inside one attempt."""
    server = Server(status(529, "overloaded_error"))
    with pytest.raises(ProviderAttemptError):
        run(server)
    assert len(server.bodies) == 1
    assert anthropic.Anthropic().max_retries == 2  # the default the adapter must not inherit


def test_the_client_takes_its_key_only_from_the_environment() -> None:
    """0029 rule 2: no call in the provider package passes a key or a token explicitly."""
    import ast
    import inspect

    for path in (ROOT / "safeops" / "models").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                names = {k.arg for k in node.keywords}
                assert not names & {"api_key", "auth_token", "credentials"}, path.name
    assert "api_key" not in inspect.signature(make_client).parameters


def test_importing_the_adapter_loads_no_provider_client() -> None:
    """0029 rule 3: the SDK and its transport are imported inside functions only."""
    code = (
        "import sys, safeops.models.adapter, safeops.models.request;"
        "print(sorted(m for m in ('anthropic', 'httpx2') if m in sys.modules))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == "[]"


# --- what is sent ---------------------------------------------------------------------------------


def test_the_request_is_streamed_with_exactly_the_frozen_fields() -> None:
    server = Server(answer())
    run(server)
    (body,) = server.bodies
    assert body["stream"] is True  # messages.stream: required at max_tokens 128000
    assert set(body) == {
        "model",
        "max_tokens",
        "system",
        "cache_control",
        "tools",
        "tool_choice",
        "thinking",
        "output_config",
        "messages",
        "stream",
    }
    assert body["model"] == MODEL_ID and body["max_tokens"] == 128_000
    assert body["thinking"] == {"type": "adaptive", "display": "omitted"}
    assert body["output_config"] == {"effort": "high"}
    assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    for absent in ("temperature", "top_p", "top_k", "fallbacks", "stop_sequences", "metadata"):
        assert absent not in body
    assert len(body["tools"]) == 8 and all("strict" not in t for t in body["tools"])


def test_the_assistant_turn_is_replayed_block_for_block() -> None:
    """0027 §6, §13 test 4: the received content, thinking signature included, goes back
    unmodified; nothing is rebuilt from text."""
    server = Server(tool_turn(), answer())
    a, recorder = adapter(server), ModelCallRecorder()
    first = a.attempt(build_request(INCIDENT), recorder)
    turn = first.assistant_message()
    assert turn["role"] == "assistant"
    assert all(x is y for x, y in zip(turn["content"], first.content, strict=True))
    result = {"type": "tool_result", "tool_use_id": "toolu_offline_1", "content": "{}"}
    a.attempt(build_request([*INCIDENT, turn, {"role": "user", "content": [result]}]), recorder)
    sent = server.bodies[1]["messages"][1]["content"]
    assert [b["type"] for b in sent] == ["thinking", "tool_use"]
    assert sent[0]["signature"] == "SYNTHETIC-SIGNATURE-0001" and sent[0]["thinking"] == ""
    assert sent[1]["input"] == {"namespace": "testbed"} and sent[1]["id"] == "toolu_offline_1"
    assert server.bodies[1]["messages"][0] == server.bodies[0]["messages"][0]  # append-only


# --- what comes back ------------------------------------------------------------------------------


def test_a_tool_use_response_is_normalized() -> None:
    result, rows = run(Server(tool_turn()))
    assert result.stop_reason == "tool_use" and result.model == MODEL_ID
    (use,) = result.tool_uses
    assert (use.id, use.name, use.input) == (
        "toolu_offline_1",
        "get_pods",
        {"namespace": "testbed"},
    )
    assert result.text == ""  # thinking is never answer text
    assert stop_disposition(result.stop_reason) is Stop.TOOL_USE
    assert rows == [
        {
            "call_index": 0,
            "outcome": "response",
            "stop_reason": "tool_use",
            "refusal_category": None,
            "tokens_in": 4 + 132 + 2157,  # 0026 §4.1: never usage.input_tokens alone
            "tokens_out": 70,
            "cache_read_input_tokens": 2157,
            "cache_creation_input_tokens": 132,
            "latency_ms": 0.0,
        }
    ]


def test_an_end_turn_answer_is_its_text_blocks_in_order() -> None:
    blocks = [
        {"type": "thinking", "signature": "SYNTHETIC-SIGNATURE-0002"},
        {"type": "text", "text": '{"diagnosis": '},
        {"type": "text", "text": '"x"}'},
    ]
    result, _ = run(Server(ok(stream_events(blocks, "end_turn"))))
    assert result.text == '{"diagnosis": "x"}' and stop_disposition("end_turn") is Stop.ANSWER


@pytest.mark.parametrize(
    "details,category",
    [
        ({"type": "refusal", "category": "cyber", "explanation": None}, "cyber"),
        ({"type": "refusal", "category": None, "explanation": None}, None),  # legal: 0026 §4.4
        (None, None),
    ],
)
def test_a_refusal_records_its_optional_category(details, category) -> None:
    server = Server(
        ok(stream_events([{"type": "text", "text": ""}], "refusal", stop_details=details))
    )
    result, (row,) = run(server)
    assert result.stop_reason == "refusal" and result.refusal_category == category
    assert row["stop_reason"] == "refusal" and row["refusal_category"] == category
    assert stop_disposition("refusal") is Stop.REFUSAL
    ModelCallUsage.model_validate(row)


def test_only_a_refusal_carries_a_category() -> None:
    details = {"type": "refusal", "category": "cyber", "explanation": None}
    _, (row,) = run(Server(answer(stop_details=details)))
    assert row["stop_reason"] == "end_turn" and row["refusal_category"] is None


def test_unknown_cache_usage_stays_null_and_zero_stays_zero() -> None:
    unknown = {"input_tokens": 9, "output_tokens": 5}  # the SDK types both cache fields Optional
    _, (row,) = run(Server(answer(usage=unknown)))
    assert row["cache_read_input_tokens"] is None and row["cache_creation_input_tokens"] is None
    assert row["tokens_in"] is None and row["tokens_out"] == 5  # never a partial sum
    zeros = {**unknown, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    _, (row,) = run(Server(answer(usage=zeros)))
    assert (row["tokens_in"], row["cache_read_input_tokens"]) == (9, 0)
    ModelCallUsage.model_validate(row)


@pytest.mark.parametrize("stop", ["max_tokens", "model_context_window_exceeded"])
def test_a_harness_limit_is_a_recorded_response_then_a_harness_failure(stop) -> None:
    """0027 §7: never invalid_output, never provider_failure."""
    result, (row,) = run(Server(ok(stream_events([{"type": "text", "text": '{"diag'}], stop))))
    assert row["outcome"] == "response" and row["stop_reason"] == stop
    with pytest.raises(HarnessLimitReached):
        stop_disposition(result.stop_reason)


@pytest.mark.parametrize("stop", ["pause_turn", "stop_sequence", "a_stop_reason_from_the_future"])
def test_an_impossible_or_unmapped_stop_reason_fails_loudly_after_its_row(stop) -> None:
    result, (row,) = run(Server(ok(stream_events([{"type": "text", "text": ""}], stop))))
    assert row["stop_reason"] == stop  # stored verbatim: an open set (0026 §4.4)
    with pytest.raises(UnexpectedStopReason):
        stop_disposition(result.stop_reason)
    ModelCallUsage.model_validate(row)


def test_a_response_from_another_model_is_recorded_then_never_used() -> None:
    """0027 §8: no fallback; a different model is a harness and provenance failure."""
    server = Server(answer(model="claude-sonnet-5"))
    a, recorder = adapter(server), ModelCallRecorder()
    with pytest.raises(ProviderCallFailed, match="claude-sonnet-5"):
        a.call(build_request(INCIDENT), recorder)
    assert len(server.bodies) == 1  # not retried, and no other model asked
    (row,) = recorder.entries
    assert row["outcome"] == "response" and row["tokens_out"] == 70


def test_thinking_never_reaches_the_ledger_or_a_repr() -> None:
    result, rows = run(Server(tool_turn()))
    assert "SYNTHETIC-SIGNATURE" not in repr(result) and "thinking" not in repr(result)
    assert "SYNTHETIC-SIGNATURE" not in json.dumps(rows) and "thinking" not in json.dumps(rows)
    assert set(rows[0]) == set(ModelCallUsage.model_fields)


# --- CF4: which failures are transient --------------------------------------------------------


@pytest.mark.parametrize("code", [408, 409, 429, 500, 502, 503, 504, 529])
def test_transient_statuses(code) -> None:
    with pytest.raises(ProviderAttemptError) as exc:
        run(Server(status(code)))
    assert exc.value.transient is True


@pytest.mark.parametrize("code", [400, 401, 402, 403, 404, 413, 422])
def test_non_transient_statuses(code) -> None:
    with pytest.raises(ProviderAttemptError) as exc:
        run(Server(status(code, "invalid_request_error")))
    assert exc.value.transient is False


@pytest.mark.parametrize(
    "error_type,transient",
    [
        ("overloaded_error", True),
        ("api_error", True),
        ("rate_limit_error", True),
        ("timeout_error", True),
        ("conflict_error", True),
        ("invalid_request_error", False),
        ("authentication_error", False),
        ("permission_error", False),
        ("billing_error", False),
    ],
)
def test_an_error_event_inside_a_200_stream_is_classified_by_its_type(error_type, transient):
    """The SDK raises a mid-stream error event as a plain APIStatusError carrying the
    stream's 200: its status says nothing, its error.type does (reference review, 9B)."""
    events = stream_events([{"type": "text", "text": "partial"}], None, end=False)
    events.append({"type": "error", "error": {"type": error_type, "message": "mid-stream"}})
    with pytest.raises(ProviderAttemptError) as exc:
        run(Server(ok(events)))
    cause = exc.value.__cause__
    assert type(cause) is anthropic.APIStatusError and cause.status_code == 200
    assert exc.value.transient is transient


@pytest.mark.parametrize(
    "error",
    [
        httpx2.ConnectError("refused"),
        httpx2.ReadTimeout("slow"),
        httpx2.RemoteProtocolError("peer closed"),
    ],
)
def test_a_connection_failure_before_the_response_is_transient(error) -> None:
    with pytest.raises(ProviderAttemptError) as exc:
        run(Server(error))
    assert exc.value.transient is True
    assert isinstance(exc.value.__cause__, anthropic.APIConnectionError)


@pytest.mark.parametrize("error", [httpx2.ReadError("reset"), httpx2.ReadTimeout("stalled")])
def test_a_network_failure_while_reading_the_stream_is_transient(error) -> None:
    """The SDK does not wrap failures while iterating a stream: they arrive as httpx2
    errors, which a classifier keyed on SDK classes alone would call non-transient."""
    clock = Clock()
    body = sse(stream_events([{"type": "text", "text": "x" * 64}], "end_turn"))
    response = httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=SlowBody(body, clock, 1.0, fail=error),
    )
    with pytest.raises(ProviderAttemptError) as exc:
        run(Server(response), clock=clock)
    assert exc.value.transient is True and isinstance(exc.value.__cause__, type(error))


def test_a_stream_that_ends_without_a_stop_reason_is_a_transient_failure() -> None:
    """The SDK returns such a message instead of raising (probed on 2.14.0)."""
    events = stream_events([{"type": "text", "text": "cut"}], None, end=False)
    with pytest.raises(ProviderAttemptError) as exc:
        _, rows = run(Server(ok(events)))
    assert exc.value.transient is True and isinstance(exc.value.__cause__, A.IncompleteStream)


def test_a_missing_credential_is_non_transient(monkeypatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    server = Server(answer())
    a, recorder = adapter(server), ModelCallRecorder()
    with pytest.raises(ProviderCallFailed):
        a.call(build_request(INCIDENT), recorder)
    assert server.bodies == [] and len(recorder.entries) == 1  # failed before sending: 1 row


@pytest.mark.parametrize(
    "exc",
    [
        anthropic.CredentialsError("no credentials"),
        TypeError("a bug"),
        ValueError("a bug"),
        httpx2.LocalProtocolError("bad request line"),
        httpx2.UnsupportedProtocol("ftp://"),
    ],
)
def test_everything_else_is_non_transient(exc) -> None:
    assert is_transient(exc) is False


def test_an_invalid_response_body_is_non_transient() -> None:
    req = httpx2.Request("POST", "https://offline.invalid/v1/messages")
    bad = anthropic.APIResponseValidationError(httpx2.Response(200, request=req), body=None)
    assert is_transient(bad) is False


def test_a_failure_is_described_without_its_payload() -> None:
    with pytest.raises(ProviderAttemptError) as exc:
        run(Server(status(529, "overloaded_error")))
    text = str(exc.value)
    assert "OverloadedError" in text and "status_code=529" in text and "req_offline" in text
    assert "offline test error" not in text and PLACEHOLDER not in text
    assert PLACEHOLDER not in describe(exc.value.__cause__)


# --- the ledger -------------------------------------------------------------------------------


def test_a_failed_attempt_records_null_usage_never_zero() -> None:
    server = Server(status(529, "overloaded_error"))
    recorder = ModelCallRecorder()
    with pytest.raises(ProviderAttemptError):
        adapter(server).attempt(build_request(INCIDENT), recorder)
    (row,) = recorder.entries
    assert row["outcome"] == "provider_error"
    for key in ("stop_reason", "refusal_category", "tokens_in", "tokens_out"):
        assert row[key] is None
    assert row["cache_read_input_tokens"] is None and row["cache_creation_input_tokens"] is None
    ModelCallUsage.model_validate(row)


def test_the_recorder_writes_into_the_runners_own_list() -> None:
    """0026 §4.5: the runner hands in its ledger list, so rows land there as each attempt
    ends, and survive however the caller exits."""
    ledger: list[dict] = []
    recorder = ModelCallRecorder(ledger)
    server = Server(status(503), status(400, "invalid_request_error"))
    with pytest.raises(ProviderCallFailed):
        adapter(server).call(build_request(INCIDENT), recorder)
    assert recorder.entries is ledger
    assert [r["call_index"] for r in ledger] == [0, 1]
    assert [r["outcome"] for r in ledger] == ["provider_error", "provider_error"]


def test_every_attempt_reaches_the_recorder_in_order() -> None:
    server = Server(status(529, "overloaded_error"), status(429, "rate_limit_error"), tool_turn())
    sleeps: list[float] = []
    recorder = ModelCallRecorder()
    result = adapter(server, sleeps=sleeps).call(build_request(INCIDENT), recorder)
    assert result.stop_reason == "tool_use" and len(server.bodies) == 3
    assert [r["outcome"] for r in recorder.entries] == ["provider_error"] * 2 + ["response"]
    assert [r["call_index"] for r in recorder.entries] == [0, 1, 2]
    assert sleeps == [2.0, 4.0]
    for row in recorder.entries:
        ModelCallUsage.model_validate(row)


def test_four_transient_failures_exhaust_the_call() -> None:
    server = Server(*(status(529, "overloaded_error") for _ in range(4)), answer())
    sleeps: list[float] = []
    recorder = ModelCallRecorder()
    with pytest.raises(ProviderExhausted):
        adapter(server, sleeps=sleeps).call(build_request(INCIDENT), recorder)
    assert len(server.bodies) == 4 and len(server.responses) == 1  # no fifth attempt
    assert sleeps == [2.0, 4.0, 8.0]
    assert [r["outcome"] for r in recorder.entries] == ["provider_error"] * 4


def test_a_non_transient_failure_is_never_retried() -> None:
    server = Server(status(401, "authentication_error"), answer())
    sleeps: list[float] = []
    recorder = ModelCallRecorder()
    with pytest.raises(ProviderCallFailed):
        adapter(server, sleeps=sleeps).call(build_request(INCIDENT), recorder)
    assert len(server.bodies) == 1 and sleeps == [] and len(recorder.entries) == 1


def test_an_interrupt_records_nothing_and_propagates() -> None:
    """CF5 (0026, 9B-1 amendment): an operator abort before R2 writes no record, so the
    attempt it cut short is not converted into a row or a provider error."""
    recorder = ModelCallRecorder()
    with pytest.raises(KeyboardInterrupt):
        adapter(Server(KeyboardInterrupt())).attempt(build_request(INCIDENT), recorder)
    assert recorder.entries == []


# --- the retry wrapper, alone -----------------------------------------------------------------


class Attempts:
    def __init__(self, *outcomes) -> None:
        self.outcomes, self.calls = list(outcomes), 0

    def __call__(self):
        self.calls += 1
        out = self.outcomes.pop(0)
        if isinstance(out, BaseException):
            raise out
        return out


def transient() -> ProviderAttemptError:
    return ProviderAttemptError(True, "503")


def fatal() -> ProviderAttemptError:
    return ProviderAttemptError(False, "400")


@pytest.mark.parametrize(
    "outcomes,attempts,sleeps",
    [
        (["ok"], 1, []),
        ([transient(), "ok"], 2, [2.0]),
        ([transient(), transient(), transient(), "ok"], 4, [2.0, 4.0, 8.0]),
    ],
    ids=["first", "second", "fourth"],
)
def test_success_on_attempt_n(outcomes, attempts, sleeps) -> None:
    got, slept = Attempts(*outcomes), []
    assert call_with_retries(got, sleep=slept.append) == "ok"
    assert got.calls == attempts and slept == sleeps


def test_the_retry_policy_is_four_attempts_with_the_recorded_backoff() -> None:
    assert BACKOFF_S == (2.0, 4.0, 8.0)
    got, slept = Attempts(*(transient() for _ in range(5))), []
    with pytest.raises(ProviderExhausted):
        call_with_retries(got, sleep=slept.append)
    assert got.calls == 4 and slept == [2.0, 4.0, 8.0]


@pytest.mark.parametrize("before", [0, 1, 3])
def test_a_non_transient_failure_stops_at_once(before) -> None:
    got, slept = Attempts(*(transient() for _ in range(before)), fatal(), "ok"), []
    with pytest.raises(ProviderCallFailed):
        call_with_retries(got, sleep=slept.append)
    assert got.calls == before + 1 and len(slept) == before


def test_only_attempt_errors_are_retried() -> None:
    """A bug in the caller's attempt is not a provider failure: it propagates untouched."""
    got = Attempts(RuntimeError("bug"), "ok")
    with pytest.raises(RuntimeError, match="bug"):
        call_with_retries(got, sleep=lambda s: None)
    assert got.calls == 1


# --- CF1: what latency_ms spans -----------------------------------------------------------------


def test_latency_spans_the_request_and_the_whole_stream() -> None:
    """From just before the stream opens to its final message: 2 s until the response
    headers, 3 s reading the body. Building the request and the clock reading itself are
    not provider time."""
    clock = Clock()
    body = sse(stream_events([{"type": "text", "text": "x" * 64}], "end_turn"))
    response = httpx2.Response(
        200, headers={"content-type": "text/event-stream"}, stream=SlowBody(body, clock, 3.0)
    )
    server = Server(response, clock=clock, request_s=2.0)
    result, (row,) = run(server, clock=clock)
    assert row["latency_ms"] == result.latency_ms == 5000.0
    assert clock.readings == 2  # one reading on each side of the attempt


def test_a_failed_attempts_latency_runs_to_its_raise() -> None:
    clock = Clock()
    body = sse(stream_events([{"type": "text", "text": "x" * 64}], "end_turn"))
    response = httpx2.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=SlowBody(body, clock, 4.0, fail=httpx2.ReadError("reset")),
    )
    recorder = ModelCallRecorder()
    with pytest.raises(ProviderAttemptError):
        adapter(Server(response, clock=clock, request_s=1.0), clock).attempt(
            build_request(INCIDENT), recorder
        )
    assert recorder.entries[0]["latency_ms"] == 5000.0


def test_backoff_is_outside_every_attempt_so_latencies_fit_the_investigation() -> None:
    """CF1: attempts are sequential and inside investigate, so the sum of their latencies is
    at most the elapsed time around them, the shape of agent_seconds."""
    clock = Clock()
    server = Server(
        status(529, "overloaded_error"), status(503), answer(), clock=clock, request_s=1.5
    )
    sleeps: list[float] = []
    recorder = ModelCallRecorder()
    started = clock.t
    adapter(server, clock, sleeps).call(build_request(INCIDENT), recorder)
    elapsed = clock.t - started
    latencies = [r["latency_ms"] for r in recorder.entries]
    assert latencies == [1500.0, 1500.0, 1500.0]
    assert sum(latencies) / 1000 <= elapsed == 4.5 + sum(sleeps)


def test_the_attempt_record_shape_is_the_ledgers() -> None:
    assert set(AttemptRecord.failed(1.0).to_record(0)) == set(ModelCallUsage.model_fields)


def test_tool_arguments_are_copies_so_replay_can_never_change() -> None:
    """0027 §6: the loop validates, records and dispatches the arguments; none of that may
    reach the content replayed to the provider, which must stay exactly as received."""
    result, _ = run(Server(tool_turn()))
    (use,) = result.tool_uses
    use.input["namespace"] = "kube-system"
    use.input["injected"] = True
    (block,) = [b for b in result.assistant_message()["content"] if b.type == "tool_use"]
    assert block.input == {"namespace": "testbed"}
    assert result.tool_uses[0].input == {"namespace": "testbed"}


def test_what_is_sent_is_exactly_what_is_hashed_and_recorded() -> None:
    """The 0027 §14.2 guard at the wire: the SDK sends the request's tools, system block and
    cache markers unchanged, so tool_schema_hash and the cache policy describe the bytes."""
    from safeops.models.request import request_provenance, tool_schema_hash

    server = Server(answer())
    request = build_request(INCIDENT)
    adapter(server).attempt(request, ModelCallRecorder())
    (body,) = server.bodies
    assert body["tools"] == request["tools"] and body["system"] == request["system"]
    assert body["cache_control"] == request["cache_control"]
    assert tool_schema_hash(body["tools"]) == request_provenance(request)["tool_schema_hash"]
