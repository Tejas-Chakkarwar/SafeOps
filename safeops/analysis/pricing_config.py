"""`config/pricing.yaml`: the escalation reporting constant (design §5; decision 0030, 2026-12-02
review amendment).

Design §5 fixes both the file and its content: escalation cost is "a reporting constant, not
part of any decision. It is one unit of human intervention, set in `config/pricing.yaml` as
`escalation_cost_units: 1.0`." It is a count of human-intervention units, never currency, and
never an input to the agent, the extractor or any gate: it appears only in cost columns.

It is read through the repository's one strict config path, `safeops.policy.read_policy_file`
(exact bytes read once, the strict YAML loader that refuses duplicate, merge and non-string
keys, PolicyError on failure, and the sha256 of those exact bytes). Using that loader makes
nothing here a decision-policy input. The value itself lives only in the file: this module
checks its shape and never supplies it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

from safeops.policy import CONFIG_DIR, PolicyError, PolicyFile, read_policy_file, require_keys

PRICING_FILE = "pricing.yaml"


@dataclass(frozen=True)
class ReportingConstants:
    escalation_cost_units: float  # human-intervention units per escalation, not USD
    sha256: str  # of config/pricing.yaml's exact bytes


def parse_pricing(loaded: PolicyFile) -> ReportingConstants:
    body = require_keys(loaded.data, {"escalation_cost_units"}, loaded.name)
    units = body["escalation_cost_units"]
    if type(units) is not float or not math.isfinite(units) or units <= 0:
        raise PolicyError(
            f"{loaded.name}: escalation_cost_units must be a positive finite YAML float,"
            f" got {units!r}"
        )
    return ReportingConstants(escalation_cost_units=units, sha256=loaded.sha256)


def load_pricing(config_dir: Path = CONFIG_DIR) -> ReportingConstants:
    return parse_pricing(read_policy_file(Path(config_dir) / PRICING_FILE))
