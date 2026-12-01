"""The frozen provider request (decisions 0026 §1-§3, 0027 §2-§3, §5, §8-§10, the 0027
freeze amendment, 0029), built in one place.

Every value here is a SafeOps experimental condition, sent explicitly, never inherited from an
SDK default (0029 rule 4). One investigation sends the same values on every request (0027
§10); only `messages` grows, append-only (0027 §11).

    model                  claude-sonnet-5-5, a pinned snapshot
    max_tokens             128000, the model's maximum (0027 §14.1 amendment): needs streaming
    thinking               adaptive, display "omitted"
    output_config          effort "high"
    tool_choice            auto, one tool per response
    tools                  the eight definitions, no `strict` (0027 §14.2 amendment)
    system                 SYSTEM_PROMPT, one text block ending in the explicit breakpoint
    cache_control          top-level automatic caching (0026 §2)
    omitted                temperature, top_p, top_k, fallbacks, stop_sequences, server tools

Hashes (0026 §1), recorded in provenance:

    prompt_hash       "sha256:" + SHA-256 of SYSTEM_PROMPT, UTF-8. The incident, the
                      conversation, tool results, thinking and cache metadata are outside it.
    tool_schema_hash  "sha256:" + SHA-256 of canonical JSON (UTF-8, keys sorted, compact
                      separators, array order kept) of the request's own `tools` array, with
                      `cache_control` removed and nothing else.

Neutral: standard library, safeops.agent.prompt and safeops.tools.definitions. The SDK is not
imported here (decision 0029 rule 3).
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Sequence

from safeops.agent.prompt import SYSTEM_PROMPT
from safeops.tools.definitions import tool_definitions

PROVIDER = "anthropic"
MODEL_ID = "claude-sonnet-5-5"  # pinned snapshot, never a floating alias (0027 §9)
MAX_TOKENS = 128_000
THINKING = {"type": "adaptive", "display": "omitted"}
OUTPUT_CONFIG = {"effort": "high"}
TOOL_CHOICE = {"type": "auto", "disable_parallel_tool_use": True}

# 0026 §3: one TTL for the campaign, sent explicitly on both breakpoints and recorded as the
# cache policy. The strategy names 0026 §2's two-breakpoint layout.
CACHE_TTL = "5m"
CACHE_CONTROL = {"type": "ephemeral", "ttl": CACHE_TTL}
CACHE_POLICY = {"enabled": True, "strategy": "system-explicit-plus-automatic-v1", "ttl": CACHE_TTL}

# 0029 rules 1 and 6: the SDK never retries (SafeOps owns retries), and the timeout is a
# recorded SafeOps value. For a stream it bounds each wait for the server, not the whole
# response; a timeout is a transient provider_error attempt like any transport failure.
SDK_MAX_RETRIES = 0
REQUEST_TIMEOUT_S = 600.0


def model_parameters() -> dict:
    """The parameters sent with every request, as recorded in provenance.model_parameters:
    exactly what is sent, and the sampling parameters 0027 §2 forbids are absent."""
    return copy.deepcopy(
        {
            "max_tokens": MAX_TOKENS,
            "thinking": THINKING,
            "output_config": OUTPUT_CONFIG,
            "tool_choice": TOOL_CHOICE,
        }
    )


def build_request(messages: Sequence[dict], *, tools: list[dict] | None = None) -> dict:
    """The keyword arguments of one `client.messages.stream(...)` call. `messages` is the
    append-only conversation; its assistant turns are the provider's content, unmodified
    (0027 §6). `tools` defaults to the eight frozen definitions; a test that passes another
    array must also hash that array, since the hash is always of what is sent."""
    if not messages:
        raise ValueError("a request needs at least the incident message")
    return {
        "model": MODEL_ID,
        **model_parameters(),
        "system": [{"type": "text", "text": SYSTEM_PROMPT, "cache_control": dict(CACHE_CONTROL)}],
        "cache_control": dict(CACHE_CONTROL),
        "tools": tool_definitions() if tools is None else copy.deepcopy(tools),
        "messages": list(messages),
    }


def canonical_json_utf8(value) -> bytes:
    """0026 §1's canonical JSON: UTF-8, keys sorted, compact separators, array order kept."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def prompt_hash(system_prompt: str = SYSTEM_PROMPT) -> str:
    return "sha256:" + hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()


def tool_schema_hash(tools: list[dict]) -> str:
    """The hash of a request's `tools` exactly as sent, `cache_control` removed (0026 §1)."""
    stripped = [{k: v for k, v in tool.items() if k != "cache_control"} for tool in tools]
    return "sha256:" + hashlib.sha256(canonical_json_utf8(stripped)).hexdigest()


def request_provenance(request: dict) -> dict:
    """The adapter's provenance fields (record version 3), read off a built request, so they
    describe what is sent rather than a separate copy of it."""
    system = request["system"]
    if len(system) != 1 or system[0]["type"] != "text":
        raise ValueError("the frozen request has exactly one system text block")
    # The recorded policy must be the one the request carries (0026 §3): both breakpoints.
    if request.get("cache_control") != CACHE_CONTROL or system[0].get("cache_control") != (
        CACHE_CONTROL
    ):
        raise ValueError("the request's cache breakpoints are not the recorded cache policy")
    return {
        "provider": PROVIDER,
        "model_id": request["model"],
        "model_parameters": {key: copy.deepcopy(request[key]) for key in model_parameters()},
        "prompt_hash": prompt_hash(system[0]["text"]),
        "tool_schema_hash": tool_schema_hash(request["tools"]),
        "cache_policy": copy.deepcopy(CACHE_POLICY),
    }


def surface_provenance() -> dict:
    """The adapter provenance every investigation records (build_runner, into ProvenanceSource),
    read off a request `build_request` builds, as `request_provenance` reads any request. Only
    `messages` differs between an investigation's requests (0027 §10), and nothing recorded
    depends on it, so a placeholder conversation gives the values each real request carries."""
    return request_provenance(build_request([{"role": "user", "content": "provenance"}]))
