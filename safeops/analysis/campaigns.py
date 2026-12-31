"""The pinned campaign-identity table (decision 0054 §6.3; gate A-1 Q3).

`safeops analyze --campaign <identity>` selects one entry; there is no default and no environment
switch. Each entry pins the identity's model and the SHA-256 of its frozen freeze, population and
replay artifact, which gates 1, 3 and 4 compare (0054 §6.2). `m14` is decision 0052 §2's frozen
M14 campaign on `claude-sonnet-5-5`. The Haiku identity's entry is added by the Haiku
implementation decision (0053 §9 item 6), never here. Tests use fabricated identities through the
library, never through a command-line override.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType

_HEX64 = re.compile(r"[0-9a-f]{64}")


class UnknownCampaign(ValueError):
    """`--campaign` names no entry of the pinned table."""


@dataclass(frozen=True)
class CampaignIdentity:
    name: str
    model_id: str
    freeze_sha256: str
    population_sha256: str
    replay_sha256: str

    def __post_init__(self) -> None:
        for field in ("name", "model_id"):
            if type(getattr(self, field)) is not str or not getattr(self, field):
                raise ValueError(f"campaign identity {field} must be a non-empty string")
        for field in ("freeze_sha256", "population_sha256", "replay_sha256"):
            value = getattr(self, field)
            if type(value) is not str or _HEX64.fullmatch(value) is None:
                raise ValueError(f"campaign identity {field} must be 64 lowercase hex characters")


IDENTITIES: MappingProxyType[str, CampaignIdentity] = MappingProxyType(
    {
        "m14": CampaignIdentity(
            name="m14",
            model_id="claude-sonnet-5-5",
            freeze_sha256="0583005e346e7d12e3e06ba1a877a0459a3c4c38f98cf57bde3a24848615c713",
            population_sha256="5557609af7cae0c2c949251e71037c0a25f41ec2d136a307facc06e0399abad8",
            replay_sha256="c15da09da56014fa70488077516177860dd79fbb4888d8b0112c2cec7311857a",
        ),
    }
)


def identity(name: str) -> CampaignIdentity:
    """The pinned entry `name`, or UnknownCampaign."""
    try:
        return IDENTITIES[name]
    except (KeyError, TypeError):
        raise UnknownCampaign(
            f"unknown campaign identity {name!r}; the pinned identities are"
            f" {', '.join(sorted(IDENTITIES))}"
        ) from None
