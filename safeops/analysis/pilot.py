"""The Milestone 10 pilot analysis (decisions 0030 and 0031): deterministic, offline, from the
stored version-3 records, the external pilot manifest and the rate card.

    python -m safeops.analysis.pilot --out <path>

It reads files only. It never contacts the provider or the cluster, never writes a run record,
and never edits one. Every dollar figure carries the identity of the rate card it used.

Populations, never blended:
- **all recorded**: every manifest unit that produced a record (qualification, measurement,
  discarded, invalidated), for the selection-effect report and the late-window observation;
- **selected**: the final five, when the manifest has selected them. Signatures, V and `k`,
  and the primary feature-activation table, use these only.

It works before the final five exist, and without any decision 0028 choice: the p95 rule,
`delta` and `factor` are M10C's to derive from what this exposes (decision 0031 §19). It is
not Milestone 15's report (`report.py`): no risk-automation curve and no funnel.
"""

from __future__ import annotations

import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

from safeops.analysis import activation, blast_strata, cost, ledger, signature, windows
from safeops.analysis._stats import describe
from safeops.analysis.rate_card import RateRow


def _rate(numerator: int, denominator: int) -> dict:
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": None if denominator == 0 else numerator / denominator,
    }


def accounting(units: list[dict]) -> dict:
    states = Counter(u["state"] for u in units if u["state"] is not None)
    discards = Counter(
        f"{u['discard_phase']}:{u['discard_cause']}" for u in units if u["state"] == "B"
    )
    return {
        "attempted_units": len(units),
        "by_state": {s: states.get(s, 0) for s in ("A", "B", "C", "D")},
        "discards_by_phase_and_cause": dict(sorted(discards.items())),
        "no_record_reasons": dict(
            Counter(u["no_record_reason"] for u in units if u["state"] == "D")
        ),
        "recorded_reset_failures": states.get("C", 0),
        "cluster_rebuilds": sum(1 for u in units if u["cluster_rebuilt"]),
    }


def token_cache(costs: list[cost.RunCost]) -> dict:
    """Known tokens per class, with how many attempts left each class unknown. The cache-read
    share is reported only when every input class is known in every attempt."""
    known = {c: sum(x.class_tokens[c] for x in costs) for c in cost.CLASSES}
    unknown = {c: sum(x.class_unknown_attempts[c] for x in costs) for c in cost.CLASSES}
    inputs = ("uncached_input", "cache_write", "cache_read")
    input_complete = all(unknown[c] == 0 for c in inputs)
    total_input = sum(known[c] for c in inputs)
    return {
        "known_tokens": known,
        "unknown_attempts_per_class": unknown,
        "total_input_tokens": total_input if input_complete else None,
        "total_output_tokens": known["output"] if unknown["output"] == 0 else None,
        "cache_read_share_of_input": (
            known["cache_read"] / total_input if input_complete and total_input else None
        ),
        "cache_write_cost_usd": str(
            sum((x.class_cost_usd["cache_write"] for x in costs), Decimal(0))
        ),
        "cache_write_cost_complete": unknown["cache_write"] == 0,
    }


def runtime(records: list) -> dict:
    """`totals.agent_seconds` and `wall_seconds` as frozen. A null `agent_seconds` (a
    pre-agent discard, for one) stays null: it is excluded and counted, never a zero."""
    agent = [r.totals.agent_seconds for r in records if r.totals is not None]
    observed = [v for v in agent if v is not None]
    wall = [r.totals.wall_seconds for r in records if r.totals is not None]
    return {
        "agent_seconds": {
            **describe(observed),
            "observed_n": len(observed),
            "null_n": len(records) - len(observed),
            "per_run": {
                r.run_id: (None if r.totals is None else r.totals.agent_seconds) for r in records
            },
        },
        "wall_seconds": {**describe(wall), "n": len(wall)},
    }


def efficiency(records: list) -> dict:
    per_run = [ledger.provider_efficiency(r) for r in records]
    pooled = ledger.pooled([ledger.retry_stats(ledger.record_outcomes(r)) for r in records])
    return {"per_run": per_run, "pooled_retry": pooled.to_dict()}


def selection_effects(records: list, costs: dict) -> dict:
    """0030 §6, reported together: incomplete cost, response-budget terminations, cohort-G
    membership (the stored `in_cohort_g`), and the pooled retry rate."""
    n = len(records)
    pooled = ledger.pooled([ledger.retry_stats(ledger.record_outcomes(r)) for r in records])
    return {
        "population": "all recorded pilot runs",
        "incomplete_cost": _rate(sum(1 for r in records if not costs[r.run_id].cost_complete), n),
        "response_budget_terminations": _rate(
            sum(1 for r in records if ledger.response_budget_terminated(r)), n
        ),
        "cohort_g_membership": _rate(sum(1 for r in records if r.in_cohort_g), n),
        "retry": pooled.to_dict(),
        "provider_failure_discards": _rate(
            sum(
                1
                for r in records
                if r.discard_reason is not None and r.discard_reason.cause == "provider_failure"
            ),
            n,
        ),
    }


def analyze_pilot(
    manifest_summary: dict,
    records_by_id: dict,
    rows: tuple[RateRow, ...],
    policy,
    topology_condition,
    reporting,
) -> dict:
    units = manifest_summary["units"]
    recorded_ids = [u["run_id"] for u in units if u["run_id"] is not None]
    missing = [rid for rid in recorded_ids if rid not in records_by_id]
    if missing:
        raise ValueError(f"the manifest names runs with no record file: {missing}")
    recorded = [records_by_id[rid] for rid in recorded_ids]
    selected_ids = manifest_summary["selected_run_ids"]
    selected = [records_by_id[rid] for rid in selected_ids] if selected_ids else []
    costs = {r.run_id: cost.run_cost(r, rows) for r in recorded}

    def cost_section(records: list) -> dict:
        return {
            "per_run": [costs[r.run_id].to_dict() for r in records],
            "populations": cost.cost_populations([costs[r.run_id] for r in records]),
            "per_effective_remediation": cost.per_effective_remediation(costs, records),
            "per_escalation": cost.per_escalation(records, reporting),
        }

    return {
        "analysis": "safeops milestone 10 pilot (decisions 0030, 0031)",
        "membership": {
            "fault_id": manifest_summary["fault_id"],
            "fault_seed": manifest_summary["fault_seed"],
            "recorded_run_ids": recorded_ids,
            "selected_run_ids": selected_ids,
            "stopped": manifest_summary["stopped"],
            "strikes": manifest_summary["strikes"],
            "batches": manifest_summary["batches"],
        },
        "accounting": accounting(units),
        "cost": {"all_recorded": cost_section(recorded), "selected": cost_section(selected)},
        "tokens_and_cache": {
            "all_recorded": token_cache([costs[r.run_id] for r in recorded]),
            "selected": token_cache([costs[r.run_id] for r in selected]),
        },
        "runtime": {"all_recorded": runtime(recorded), "selected": runtime(selected)},
        "provider_efficiency": {
            "all_recorded": efficiency(recorded),
            "selected": efficiency(selected),
        },
        "selection_effects": selection_effects(recorded, costs),
        "decision_0025": {
            "strata": blast_strata.strata_report(recorded, policy, topology_condition),
            "blast_evidence_association": blast_strata.association(recorded),
            "postgres_service_subset": blast_strata.postgres_service_subset(
                recorded, policy, topology_condition
            ),
        },
        "decision_0024_late_recovery_window": windows.late_window_observation(recorded),
        "feature_activation": {
            "selected_cohort_g": activation.activation_table(selected),
            "all_recorded_cohort_g": activation.activation_table(recorded),
            "note": "measurement only: no feature is removed at Milestone 10 (decision 0031)",
        },
        "variance_and_k": (
            signature.variance_report(selected)
            if len(selected) == signature.PILOT_SAMPLE_SIZE
            else {"k": None, "reason": "the final five are not selected yet"}
        ),
        "decision_0028_inputs": {
            "all_recorded": windows.degradation_inputs(recorded),
            "selected": windows.degradation_inputs(selected),
        },
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    from safeops.analysis.manifest import PilotManifest, manifest_path
    from safeops.analysis.pricing_config import load_pricing
    from safeops.analysis.rate_card import load_rate_cards
    from safeops.cluster import load_cluster_config
    from safeops.experiment.records import RUNS_DIR, load_record
    from safeops.features.policy import load_policy
    from safeops.topology import load_topology_condition

    parser = argparse.ArgumentParser(prog="python -m safeops.analysis.pilot")
    parser.add_argument("--out", type=Path, required=True, help="where to write the JSON")
    parser.add_argument("--manifest", type=Path, default=None)
    parser.add_argument("--runs", type=Path, default=None)
    args = parser.parse_args(argv)
    path = args.manifest or manifest_path(load_cluster_config().state_dir)
    summary = PilotManifest.load(path).summary()
    runs = Path(args.runs or RUNS_DIR)
    records = {
        u["run_id"]: load_record(runs / f"{u['run_id']}.json")
        for u in summary["units"]
        if u["run_id"] is not None
    }
    result = analyze_pilot(
        summary,
        records,
        load_rate_cards(),
        load_policy(),
        load_topology_condition(),
        load_pricing(),
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
