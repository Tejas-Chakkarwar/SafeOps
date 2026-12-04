"""Historical run record version 3 for the tests of code that reads only version 3 (M11B-4a).

The production writer writes version 4 (decision 0034 §9), and nothing in safeops/ writes
version 3 any more. Two things still read only version 3: the M10 pilot manifest and analysis
(decision 0031; `safeops.analysis`), which admit exactly the six stored M10 records, and the
version-3 validator itself. Their tests need version-3 records of runs the fake harness
produces, so this module restates one such record in its historical form, test-side only:

- schema_version 3;
- `fault`: `variant` as version 3's `{env, value}`, the single `backend`, no `variant_id`;
- `provenance.fault_backend`, the single backend, in place of `fault_backends`;
- the historical symptom and alert (`HighErrorRate`, `http_5xx_rate > 0.2 over 30s`), with
  each observation's value the 5xx rate and no `succeeded` (version 3's observation).

Only bad-deployment-config runs (one Kubernetes-API backend, an env variant) have a
version-3 form: anything else raises. The result is validated by the version-3 schema before
it is returned. It is never a production path, and never a stored record.
"""

from __future__ import annotations

import copy
import json

HISTORICAL_ALERT_NAME = "HighErrorRate"
HISTORICAL_EXPRESSION = "http_5xx_rate > 0.2 over 30s"
HISTORICAL_THRESHOLD = 0.2


def as_historical_v3(record: dict) -> dict:
    """``record`` (a version-4 record dict the writer wrote) in its version-3 form."""
    from safeops.experiment.schema import RunRecordV3, validate_record_json

    if record.get("schema_version") != 4:
        raise ValueError(f"expected a version-4 record, not {record.get('schema_version')!r}")
    d = copy.deepcopy(record)
    d["schema_version"] = 3
    pv = d["provenance"]
    backends = pv.pop("fault_backends")
    pv["fault_backend"] = None if backends is None else _single(backends)
    fault = d["fault"]
    if fault is not None:
        variant = fault.pop("variant")
        if variant.pop("mechanism") != "set_container_env":
            raise ValueError("only an env variant has a version-3 form")
        fault.pop("variant_id")
        fault["variant"] = variant
        fault["backend"] = _single(fault.pop("backends"))
    v = d["fault_verification"]
    if v is not None:
        v["symptom"]["alert_name"] = HISTORICAL_ALERT_NAME
        v["symptom"]["expression"] = HISTORICAL_EXPRESSION
        for o in v["observations"]:
            o.pop("succeeded")
            o["value"] = o["server_error_responses"] / o["attempts"]
            if o["held"] != (o["value"] > HISTORICAL_THRESHOLD):
                raise ValueError("this run's windows don't hold on the historical 5xx metric")
    if d["alert"] is not None:
        d["alert"]["alert_name"] = HISTORICAL_ALERT_NAME
        d["alert"]["symptom"] = HISTORICAL_EXPRESSION
    reason = d["discard_reason"]
    if reason is not None and reason["cause"] == "attribution_unverified":
        raise ValueError("attribution_unverified is a version-4 cause")
    validated = validate_record_json(json.dumps(d))
    assert type(validated) is RunRecordV3
    return d


def _single(backends: list[dict]) -> dict:
    if len(backends) != 1:
        raise ValueError(f"version 3 holds one backend, not {backends}")
    return backends[0]
