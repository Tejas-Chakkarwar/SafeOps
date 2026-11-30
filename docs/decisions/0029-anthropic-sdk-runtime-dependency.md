# 0029 — The Anthropic Python SDK as a runtime dependency

**Status:** Accepted (2026-11-30), Milestone 9 Phase 0. The dependency is declared and locked now; the adapter that imports it is Milestone 9B.
**Design refs:** §13 (stack), §9 (retry policy), §10.8 (freeze discipline); CLAUDE.md "Do not add a dependency"; decisions 0004, 0005, 0026, 0027

## Why Milestone 9 needs a provider client

Milestone 9 puts a language model in the loop for the first time. Decision 0027 freezes the provider (Anthropic Claude API), the model (`claude-sonnet-5-5`) and a request contract with several nested parts: adaptive thinking, `output_config.effort`, `tool_choice` with `disable_parallel_tool_use`, streaming (§14.1 amendment), prompt-caching markers, and replay of signed thinking blocks unmodified (0027 §6). The standard library has no client for that API, and none of the existing dependencies (PyYAML, Typer, Pydantic) is one.

## Why the official SDK rather than hand-written HTTP

A stdlib client (`urllib.request` plus `json`) was considered. It would be small for one request shape, but it has to get four things right that the SDK already does and tests upstream:

- **Server-sent events.** A `max_tokens` of 128,000 requires streaming (0027 amendment below; the SDK refuses non-streaming requests that may exceed ten minutes). Hand-parsing the event stream, including the content-block deltas for `thinking` signatures and `tool_use` input JSON, is exactly the kind of code whose bugs corrupt evidence silently.
- **Content-block fidelity.** 0027 §6 requires the assistant content to be echoed back block for block, signatures intact. The SDK's typed blocks round-trip as request parameters; a hand-rolled parser would have to reproduce that for every block type the API may add.
- **Typed errors.** The retry policy (§9) must distinguish transient failures (connection errors, 408, 409, 429, 5xx) from non-transient ones (400, 401, 403, 404). The SDK exposes these as distinct exception classes with status codes and request ids.
- **Usage fields.** 0026 §4.1 depends on `input_tokens`, `cache_creation_input_tokens` and `cache_read_input_tokens` being read exactly. The SDK models them, including the per-TTL `cache_creation` breakdown.

The SDK is a transport and type layer. It is **not** an agent framework, and it is not used as one: SafeOps writes its own loop (§11.4, 0027 §4 and §11), its own step accounting, its own stop-reason mapping (0027 §7) and its own retry policy. The SDK's beta tool runner, structured-output parsing helpers and any refusal-fallback middleware are not used. In particular, the SDK's helpers that strip unsupported JSON-Schema constraints are never used, because they would change the model-visible tool schemas behind `tool_schema_hash` (0027 §14.2 amendment).

## The dependency

| Item | Value |
|---|---|
| Package | `anthropic` (PyPI), the official Anthropic Python SDK |
| `pyproject.toml` constraint | `anthropic>=2.14.0,<3`: the lowest tested version, below the next major, following the `pydantic>=2.14.3,<3` convention |
| Resolved and tested version (`uv.lock`) | **2.14.0** |
| Python | 3.12 (decision 0005; `requires-python = ">=3.12,<3.13"`), tested on 3.12.11 |

`uv.lock` pins the exact version and hashes, so every run uses 2.14.0 until the lock is deliberately refreshed. A refresh changes the provider transport and is reviewed like any other dependency change.

## Transitive runtime packages

Read from the actual `uv.lock` diff (`uv tree --package anthropic`), not assumed. Packages already locked before this change (`pydantic`, `pydantic-core`, `annotated-types`, `typing-extensions`, `typing-inspection`) are not repeated.

| Package (locked) | Brought in by | Role | Why acceptable |
|---|---|---|---|
| `anyio` 4.16.0 | `anthropic`, `httpx2` | async/sync I/O abstraction under the HTTP client | standard, widely used; no network side effect at import |
| `idna` 3.20 | `anyio`, `httpx2` | internationalised host names | pure data/codec library |
| `sniffio` 1.3.1 | `anthropic` | detects the running async library | tiny, pure Python |
| `httpx2` 2.17.0 | `anthropic` | the SDK's HTTP client (SDK 2.x is built on `httpx2`, not `httpx`) | the transport itself; added to the dry-run client denylist with this decision |
| `httpcore2` 2.17.0 | `httpx2` | HTTP/1.1 connection layer | part of the transport |
| `h11` 0.16.0 | `httpcore2` | HTTP/1.1 protocol state machine | pure Python, no I/O of its own |
| `truststore` 0.10.5 | `httpx2`, `httpcore2` | uses the operating system's certificate store for TLS | improves, not weakens, TLS verification |
| `jiter` 0.19.0 | `anthropic` | fast JSON parsing of streamed partial tool input | parsing only |
| `docstring-parser` 0.18.0 | `anthropic` | parses docstrings for the SDK's tool helpers | unused by SafeOps; imported by the SDK, no side effects |
| `opentelemetry-api` 1.45.2 | `anthropic` | the SDK's optional tracing hooks (API package only, no SDK/exporter) | no exporter is installed or configured, so nothing is emitted |
| `httpx2-jsfetch` 1.0 | `httpx2`, **only** `sys_platform == 'emscripten'` | browser fetch transport | locked but never installed on macOS/Linux |

None of these is an agent framework, and none opens a connection at import time. The dry-run guard (decision 0004, `tests/test_cli.py`) already lists `anthropic` and `httpx`; this decision adds `httpx2`, so a dry run that loads the provider transport fails that test.

## Rules that bind the Milestone 9B adapter

1. **SDK-owned retries are disabled.** The client is constructed with `max_retries=0` (the SDK default is 2: connection errors, 408, 409, 429 and 5xx, with exponential backoff). SafeOps owns the §9 policy (one initial attempt plus at most three retries) and the per-attempt ledger (0026 §4.4). If the SDK retried internally, one SafeOps "attempt" could hide several provider requests, and `call_index` and the latency record would be wrong. With retries off, **one SDK call is exactly one provider attempt**. Verified in the Phase 0 spike: `Anthropic(max_retries=0).max_retries == 0`, and every spike request was one attempt.
2. **Credentials come only from the environment.** The adapter constructs the client without an `api_key` argument, so the SDK reads `ANTHROPIC_API_KEY` from the environment (CLAUDE.md). No key, `Authorization` or `x-api-key` header, or request header dump is ever written to a file, log, exception note, record, fixture or commit.
3. **Imported lazily.** `anthropic` is imported inside the adapter, never at the top of a module reachable from `RUN_SEQUENCE` (decision 0004), so `safeops run --dry-run` loads no provider client.
4. **The SDK does not define experimental semantics.** Model id, parameters, `tool_choice`, thinking, effort, streaming, cache markers, timeouts and retry policy are SafeOps values from 0026 and 0027, passed explicitly. A new SDK default, helper or automatic behaviour does not change them silently. The SDK's own defaults are not relied on for anything 0027 freezes. Where 0027 already asks for the provider default (thinking `display: "omitted"`), it is still sent explicitly.
5. **No server tools, no fallbacks.** The SDK's server-tool types and `fallbacks` parameter are not used (0026 §3, 0027 §8).
6. **Timeouts are explicit.** The SDK's default ten-minute timeout and its non-streaming size check are not relied on. M9B sets the request timeout from a recorded value. A timeout is a `provider_error` attempt like any other transport failure.

## Phase 0 evidence

Seven provider requests, all with `max_retries=0`, recorded in the Milestone 9 reconstruction and summarised in the amendments to 0026 and 0027 dated 2026-11-30. The spike script lives outside the repository and is not part of SafeOps.
