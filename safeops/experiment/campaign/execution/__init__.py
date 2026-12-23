"""M14B-3a's execution layer for provider-backed M14 attempts (decision 0047 A1, A2, A11, A19).

The campaign package's core modules stay pure (no provider, runner, cluster or writer import);
this subpackage is the only place in the campaign package that builds runners and wraps the
provider request seam: the A11 wiring (conditions bound once per process, a fresh runner per
attempt, the final record path with `is_pilot_run = false`), the durable agent-stage marker and
call journal in front of every provider request (A19.3, A19.4), the current provider identity
(A19.7), pricing, the §10 criteria and the qualification service; and (M14B-3b-1) the campaign
rebuild orchestrator over its physical backend seam (rebuild.py: A19.6, A17, 0022 §3). Nothing
outside the campaign package imports it, and no command reaches it yet (the `safeops campaign`
CLI is M14B-3b-2's).
"""
