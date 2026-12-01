"""The provider-visible definitions of the eight tools, and the registry that dispatches them
(design §11.3; decisions 0026 §1, 0027 §14.2 amendment, Milestone 9B-1).

One source for three consumers. The model adapter sends `TOOL_DEFINITIONS` as the request's
`tools`; `tool_schema_hash` is taken over exactly that array (0026 §1); and the argument
schema in each definition is the argument model's own `model_json_schema()`, the same model
`contracts.invoke` validates the model's arguments against before any read. A definition
can't drift from the validation it advertises, and the hash can't describe a different
array from the one sent.

- **No `strict` key.** Strict tool input is not adopted (0027 §14.2 amendment): three of the
  eight schemas carry integer bounds strict mode refuses, and the schemas are never weakened
  to fit it. SafeOps validation stays authoritative.
- **Descriptions say what a read returns and its bounds**, nothing about any fault, oracle,
  remediation or evaluation. They are part of the frozen tool surface: changing one changes
  `tool_schema_hash` (design §10.8).
- **What the model supplies is only the arguments.** The namespace it may read, the
  topology, the reader credential and the evidence floor are the `ToolContext`'s, owned by
  SafeOps; `invoke` accepts exactly the argument model's keys, so none of them can be passed
  or overridden from a tool call.

The agent's senses, so protected like the agent itself (tests/test_information_wall.py).
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from types import MappingProxyType

from safeops.tools import contracts
from safeops.tools.kube import (
    get_configmap,
    get_deployment,
    get_events,
    get_logs,
    get_pods,
    get_rollout_history,
    get_service,
)
from safeops.tools.metrics import get_metrics

_LAST_MINUTES = (
    "Only evidence from the current incident is returned, however far back `last_minutes`"
    f" (1-{contracts.MAX_MINUTES}) reaches."
)

# Name -> what the read returns. Accurate to safeops.tools.kube and .metrics and their result
# models in safeops.tools.contracts; bounds are the contracts' constants.
TOOL_DESCRIPTIONS: MappingProxyType[str, str] = MappingProxyType(
    {
        "get_pods": (
            "Read-only. Status of the pods in a namespace: for each pod its phase, readiness,"
            " whether it is terminating, restart count, start time, and each container's"
            " readiness, state (running, waiting or terminated), reason, exit code and last"
            f" termination. At most {contracts.MAX_PODS} pods. Status only: no logs, spec or"
            " events."
        ),
        "get_events": (
            "Read-only. Kubernetes events in a namespace from the last `last_minutes`"
            f" minutes, oldest first, at most the {contracts.MAX_EVENTS} most recent. Each"
            " event has its type, reason, message, the object it concerns (kind and name),"
            " a count, and when it was first and last seen; an event that began before the"
            f" window is marked. {_LAST_MINUTES}"
        ),
        "get_logs": (
            "Read-only. Log lines from a service's pods over the last `last_minutes` minutes,"
            " at or above `severity` (debug < info < warn < error), oldest first: the newest"
            f" `max_lines` matching lines (1-{contracts.MAX_LOG_LINES}; more is rejected, not"
            " reduced). Lines that declare no level are kept at every severity. Each line"
            " names its pod, container and container instance (the latest, or the one before"
            " a restart). The result says whether lines were cut or a stream could not be"
            f" read. {_LAST_MINUTES}"
        ),
        "get_metrics": (
            "Read-only. One Prometheus metric for a service over the last `window` minutes"
            f" (1-{contracts.MAX_MINUTES}), at most {contracts.MAX_METRIC_POINTS} points,"
            " oldest first: request_rate (requests per second), error_rate (ratio),"
            " latency_p95_seconds, cpu_usage_cores or memory_working_set_bytes. A value that"
            ' is not a finite number is shown as {"non_finite": "NaN" | "+Inf" | "-Inf"}.'
            " Only the current incident's samples are returned."
        ),
        "get_deployment": (
            "Read-only. A Deployment's spec and current revision: its current revision"
            " number, desired replica count, and for each container its image, environment"
            " variables and their sources (a value whose name suggests a secret is"
            " withheld), resource requests and limits, and readiness and liveness probes. At"
            f" most {contracts.MAX_CONTAINERS} containers. Says found: false if there is no"
            " such Deployment."
        ),
        "get_rollout_history": (
            f"Read-only. The last {contracts.MAX_REVISIONS} revisions of a Deployment, oldest"
            " first, read from its ReplicaSets: each revision's number, ReplicaSet, creation"
            " time, replica and ready-replica counts, and its containers' images,"
            " environment, resources and probes."
        ),
        "get_configmap": (
            "Read-only. A ConfigMap's keys and values, at most"
            f" {contracts.MAX_CONFIGMAP_KEYS} keys. A value whose key suggests a secret is"
            f" withheld, its length too; values longer than {contracts.MAX_VALUE} characters"
            " are cut and flagged; binary keys are named only. Says found: false if there is"
            " no such ConfigMap."
        ),
        "get_service": (
            "Read-only. A Service's label selector, and how many endpoints it has and how"
            " many of them are ready, counted from its EndpointSlices. Says found: false if"
            " there is no such Service."
        ),
    }
)

# Name -> the tool function. The closed set: a name outside it is rejected before dispatch.
TOOL_FUNCTIONS: MappingProxyType[str, Callable[..., dict]] = MappingProxyType(
    {
        "get_pods": get_pods,
        "get_events": get_events,
        "get_logs": get_logs,
        "get_metrics": get_metrics,
        "get_deployment": get_deployment,
        "get_rollout_history": get_rollout_history,
        "get_configmap": get_configmap,
        "get_service": get_service,
    }
)


def _definition(name: str) -> dict:
    args_model, _ = contracts.CONTRACTS[name]
    return {
        "name": name,
        "description": TOOL_DESCRIPTIONS[name],
        "input_schema": args_model.model_json_schema(),
    }


# The provider-visible tool array, in §11.3's order. Built once; `tool_definitions()` hands
# out copies so no caller can change what the next request sends.
_DEFINITIONS: tuple[dict, ...] = tuple(_definition(name) for name in contracts.CONTRACTS)


def tool_definitions() -> list[dict]:
    """The eight definitions sent as the request's `tools`, as fresh copies."""
    return copy.deepcopy(list(_DEFINITIONS))


def dispatch(name: str, ctx, args: object) -> dict:
    """Run one of the eight tools with model-supplied arguments, through `contracts.invoke`:
    the trajectory envelope, ok or a typed error. Every SafeOps-owned value (namespace scope,
    topology, credential, evidence floor, clock) comes from `ctx`; the model supplies only
    `args`. An unknown name is the caller's to reject before dispatch (0027 §4: no step), so
    reaching here with one is a bug."""
    if name not in TOOL_FUNCTIONS:
        raise KeyError(f"{name!r} is not one of the eight tools; reject it before dispatch")
    return contracts.invoke(TOOL_FUNCTIONS[name], ctx, args)  # type: ignore[arg-type]
