"""Agent loop: observe, diagnose, propose (design §11.4; decisions 0025 D§3.1, 0026 §4, 0027
§3-§7, §10-§11 and the Milestone 9B-1 review closure).

One investigation is a direct loop over the frozen provider surface, nothing more general:

    messages = [incident]                                 (0027 §11: append-only)
    repeat:
        request  = build_request(messages)                (the same §9 values every time)
        response = adapter.call(request, recorder)        (SafeOps retries; one row per attempt)
        end_turn  -> ANSWER, refusal -> REFUSAL           (the text goes to the parser as is)
        tool_use  -> exactly one tool request, then
            15 steps already       -> STEP_LIMIT, the request not dispatched (§4)
            response budget spent  -> ProviderResponseBudgetExceeded, not dispatched
            a name outside the 8   -> rejected_tool_text, no step
            one of the eight       -> dispatch(...), one TrajectoryStep, tool_result_text
            append the assistant turn as received, then the tool result; ask again

- **The step** (0027 §4) is one dispatched read-only tool invocation, ok or typed error.
  Provider requests, retries and rejected names are not steps.
- **The response budget** (MAX_PROVIDER_RESPONSES) counts successful responses only; failed
  attempts are bounded per call by the adapter. A request 17 is never made, and a tool the
  last response asks for is never dispatched, because no response is left to read it.
- **Ending**: a returned investigation is (AgentOutput, trajectory). Retry exhaustion returns
  PROVIDER_FAILURE with the trajectory so far, never None. Everything that is not an agent
  outcome (a non-transient provider failure, a harness limit, an exhausted budget, a broken
  response shape) raises, so the runner records a discard with the ledger and no trajectory.
- **Replay** (0027 §6): each assistant turn is the response's own content, unmodified. Its
  thinking blocks go back to the provider and nowhere else: not the trajectory, not the
  output, not an exception message.

**Information wall (§6).** `investigate` receives the IncidentRuntimeContext only. Its other
dependencies, all operational, come through the constructor for one run: the provider
adapter, the runner's attempt recorder and the run's ToolContext (namespace scope, bound
topology, reader client, evidence floor). The model controls only a tool's name and its
arguments.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from safeops.agent.output import MAX_PROVIDER_RESPONSES, MAX_STEPS, AgentOutput, Termination
from safeops.agent.prompt import incident_message, rejected_tool_text, tool_result_text
from safeops.domain import TrajectoryStep
from safeops.models.adapter import (
    AnthropicAdapter,
    ProviderExhausted,
    ProviderProtocolError,
    ProviderResponseBudgetExceeded,
    Stop,
    stop_disposition,
)
from safeops.models.request import build_request
from safeops.tools.canonical import result_digest
from safeops.tools.definitions import TOOL_FUNCTIONS, dispatch

if TYPE_CHECKING:
    from safeops.models.adapter import ModelCallRecorder
    from safeops.tools.reader import ToolContext


class Agent:
    """One investigation's agent, built per run (the runner's agent factory) with the run's own
    recorder and ToolContext. Never rebound to another run."""

    def __init__(
        self,
        *,
        adapter,
        recorder: ModelCallRecorder,
        tool_context: ToolContext,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._adapter = adapter
        self._recorder = recorder
        self._tool_context = tool_context
        self._monotonic = monotonic

    def investigate(self, context):
        """Investigate with read-only tools; return (raw_model_output, trajectory).

        Receives IncidentRuntimeContext only (§6). Step cap 15.
        """
        messages: list[dict] = [incident_message(context)]
        trajectory: list[TrajectoryStep] = []
        responses = 0
        while True:
            request = build_request(messages)
            try:
                response = self._adapter.call(request, self._recorder)
            except ProviderExhausted:
                # §9: not an agent outcome; the parser maps it to provider_failure and the
                # runner discards at route_proposal. The trajectory so far is returned.
                return AgentOutput(Termination.PROVIDER_FAILURE, None, len(trajectory)), trajectory
            responses += 1
            stop = stop_disposition(response.stop_reason)  # raises for a harness limit
            uses = response.tool_uses
            if stop is Stop.REFUSAL:
                return AgentOutput(Termination.REFUSAL, response.text, len(trajectory)), trajectory
            if stop is Stop.ANSWER:
                if uses:
                    raise ProviderProtocolError(
                        f"an end_turn response carries {len(uses)} tool requests"
                    )
                return AgentOutput(Termination.ANSWER, response.text, len(trajectory)), trajectory
            if len(uses) != 1:  # 0027 §3: never the first of several, never none
                raise ProviderProtocolError(
                    f"a tool_use response carries {len(uses)} tool requests, not exactly 1"
                )
            if len(trajectory) == MAX_STEPS:  # §4: the 16th request is not dispatched
                return AgentOutput(Termination.STEP_LIMIT, None, MAX_STEPS), trajectory
            if responses >= MAX_PROVIDER_RESPONSES:  # no response left to read a result
                raise ProviderResponseBudgetExceeded(
                    f"successful response {responses} of {MAX_PROVIDER_RESPONSES} asked for a"
                    f" tool after {len(trajectory)} of {MAX_STEPS} steps"
                )
            (use,) = uses
            messages.append(response.assistant_message())
            messages.append(self._tool_turn(use, trajectory))

    def _tool_turn(self, use, trajectory: list[TrajectoryStep]) -> dict:
        """The user turn answering one tool request: a rejection (no step) for a name outside
        the eight, else one dispatched step, appended to the trajectory."""
        if use.name not in TOOL_FUNCTIONS:
            text = rejected_tool_text(use.name)
        else:
            if not isinstance(use.input, dict):  # the API sends an object; a record needs one
                raise ProviderProtocolError(f"the arguments for {use.name} are not an object")
            step = len(trajectory) + 1
            started = self._monotonic()
            envelope = dispatch(use.name, self._tool_context, use.input)
            latency_ms = (self._monotonic() - started) * 1000.0
            trajectory.append(
                TrajectoryStep(
                    step=step,
                    tool=use.name,
                    args=use.input,
                    result=envelope,
                    result_digest=result_digest(envelope),
                    tokens_in=None,  # usage is per provider attempt (0026 §4.2), not per step
                    tokens_out=None,
                    latency_ms=latency_ms,
                )
            )
            text = tool_result_text(step, envelope)
        return {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": use.id, "content": text}],
        }


def agent_factory(
    *,
    client=None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Callable[[ModelCallRecorder, ToolContext], Agent]:
    """The runner's per-run agent factory. Calling this builds nothing: each invocation, at a
    run's agent stage, builds that run's adapter (and, with no `client`, its provider client)
    and its Agent. `monotonic` is the runner's clock family (time.monotonic, the runner's
    default); a test hands the runner's fake clock to both, and a fake `sleep`."""

    def build(recorder: ModelCallRecorder, tool_context: ToolContext) -> Agent:
        adapter = AnthropicAdapter(client, monotonic=monotonic, sleep=sleep)
        return Agent(
            adapter=adapter, recorder=recorder, tool_context=tool_context, monotonic=monotonic
        )

    return build
