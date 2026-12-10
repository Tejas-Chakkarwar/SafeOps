"""Admission evidence for the M14B-2 control plane (decision 0047 §9, §12, §16; amendments A7-A9;
clarifications A18.1, A18.3). Strict parsers, and local observation of committed files.

B2 never gathers live evidence: it makes no provider, billing, Docker, kind or Kubernetes call.
A later piece (M14B-3, and the live preflight) supplies the observations below as plain JSON
values; B2 validates them deterministically and fails closed on anything malformed, missing,
contradictory or of an unsupported version. The only thing read here is local repository bytes
(`observe_files`), through one descriptor per file and never through a symlink.

**The admission evidence document** (format `safeops-m14-admission-evidence`, version 1), one
object with exactly these sections; each is parsed on its own, so one malformed section fails
only its own check:

- `source`: `{"commit": <40 hex>, "tree_clean": <bool>}` of the checkout in use (§9: the exact
  pinned SHA and a clean tree);
- `surface`: `{path: sha256}` of the freeze's surface paths as read locally (the frozen
  surface);
- `image_lock`: the on-disk lock's `{reference: digest}`, which must equal the freeze's;
- `images`: the running relevant images' `{reference: digest}` (A7's node evidence; 0022 §3's
  per-run check);
- `platform`: `{"kubernetes_version", "kind_version", "chaos_mesh_version"}`;
- `config`: `{path: sha256}` of the bound configuration, exactly FROZEN_CONFIG_PATHS;
- `cluster_credentials`: `[{"name", "issued_at", "expires_at"}]` for harness, reader and
  executor (A8, A18.3);
- `provider`: `{"name", "identity"}`, or null where no provider request is made (A9).

Timestamps are UTC with an explicit `Z` (`YYYY-MM-DDTHH:MM:SS[.ffffff]Z`); a naive or offset
form is refused. Credential contents are never part of the evidence: only names and lifetimes.

**The provider-capacity proof** (A18.1; format `safeops-m14-provider-capacity-proof`, version 1)
is a one-time retained operational-preflight document, written once before the first
provider-backed qualification call and never sampled again: `{"provider": {"name", "identity"},
"capacity_usd": <plain decimal>, "established_at": <UTC Z>}`. It records no secret and no
provider-side headroom.

**Qualification accounting entries** (§12, A9: the qualification ledger is separate by role) are
`{"attempt_id": <uuid>, "accounting": reconciled|unreconciled|unresolved, "cost_usd": <plain
decimal or null>}`, supplied by the qualification manifest M14B-3 introduces.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

from safeops.experiment.campaign.freeze import (
    FROZEN_CONFIG_PATHS,
    HEX40,
    HEX64,
    FileMissing,
    FreezeError,
    FreezeUnavailable,
    check_image_map,
    check_platform,
    check_provider,
    check_repo_path,
    read_regular_file,
    read_regular_file_at,
    strict_json,
)
from safeops.experiment.campaign.manifest import Accounting
from safeops.experiment.campaign.money import MoneyError, parse_usd

EVIDENCE_FORMAT = "safeops-m14-admission-evidence"
EVIDENCE_VERSION = 1
EVIDENCE_SECTIONS = (
    "cluster_credentials",
    "config",
    "image_lock",
    "images",
    "platform",
    "provider",
    "source",
    "surface",
)
CAPACITY_FORMAT = "safeops-m14-provider-capacity-proof"
CAPACITY_VERSION = 1
CAPACITY_FILENAME = "provider-capacity.json"
MAX_EVIDENCE_FILE_BYTES = 1 << 22

# The bootstrap-issued cluster credentials (0009; bootstrap.py): harness, reader and executor.
CLUSTER_CREDENTIALS = ("executor", "harness", "reader")

_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class EvidenceError(ValueError):
    """Evidence that is malformed, contradictory, unsupported or missing."""


def _fields(value: object, fields: tuple[str, ...], what: str) -> dict:
    if type(value) is not dict or set(value) != set(fields):
        raise EvidenceError(f"{what} must be an object with exactly the fields {sorted(fields)}")
    return value


def parse_utc(value: object, what: str) -> datetime:
    """A timezone-aware UTC instant from `YYYY-MM-DDTHH:MM:SS[.ffffff]Z` only."""
    if type(value) is not str or _UTC.fullmatch(value) is None:
        raise EvidenceError(f"{what} is not a UTC timestamp ending in Z (value not shown)")
    try:
        return datetime.fromisoformat(value[:-1]).replace(tzinfo=UTC)
    except ValueError:
        raise EvidenceError(f"{what} is not a real time") from None


def require_aware(now: object) -> datetime:
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise EvidenceError(f"{now!r} is not a timezone-aware datetime")
    return now.astimezone(UTC)


def _hash_map(value: object, what: str) -> dict[str, str]:
    if type(value) is not dict:
        raise EvidenceError(f"{what} must be an object of path -> sha256")
    out = {}
    for path, digest in value.items():
        try:
            check_repo_path(path, f"{what} path")
        except FreezeError as exc:
            raise EvidenceError(str(exc)) from None
        if type(digest) is not str or HEX64.fullmatch(digest) is None:
            raise EvidenceError(f"{what}[{path!r}] {digest!r} is not a sha256")
        out[path] = digest
    return out


# --- the sections ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Source:
    commit: str
    tree_clean: bool


def parse_source(value: object) -> Source:
    v = _fields(value, ("commit", "tree_clean"), "source")
    if type(v["commit"]) is not str or HEX40.fullmatch(v["commit"]) is None:
        raise EvidenceError(f"source.commit {v['commit']!r} is not a 40-hex commit")
    if type(v["tree_clean"]) is not bool:
        raise EvidenceError("source.tree_clean must be a boolean")
    return Source(v["commit"], v["tree_clean"])


def parse_surface(value: object) -> dict[str, str]:
    return _hash_map(value, "surface")


def parse_config(value: object) -> dict[str, str]:
    """The bound configuration's hashes: exactly FROZEN_CONFIG_PATHS, nothing host-local."""
    out = _hash_map(value, "config")
    if set(out) != set(FROZEN_CONFIG_PATHS):
        raise EvidenceError(
            f"config must name exactly the frozen configuration {list(FROZEN_CONFIG_PATHS)}"
        )
    return out


def parse_images(value: object, what: str) -> dict[str, str]:
    """`{normalized reference: digest}`: a tag alone, a malformed digest, or a reference given
    twice under different spellings is refused (freeze.check_image_map)."""
    try:
        return check_image_map(value, what)
    except FreezeError as exc:
        raise EvidenceError(str(exc)) from None


def parse_platform(value: object) -> dict[str, str]:
    try:
        return check_platform(value)
    except FreezeError as exc:
        raise EvidenceError(str(exc)) from None


def parse_provider(value: object) -> dict[str, str]:
    try:
        return check_provider(value)
    except FreezeError as exc:
        raise EvidenceError(str(exc)) from None


@dataclass(frozen=True)
class ClusterCredential:
    name: str
    issued_at: datetime
    expires_at: datetime


def parse_cluster_credentials(value: object) -> dict[str, ClusterCredential]:
    """Exactly one entry per bootstrap-issued credential; contradictory lifetimes refused."""
    if type(value) is not list:
        raise EvidenceError("cluster_credentials must be a list")
    out: dict[str, ClusterCredential] = {}
    for i, item in enumerate(value):
        v = _fields(item, ("expires_at", "issued_at", "name"), f"cluster_credentials[{i}]")
        name = v["name"]
        if type(name) is not str or name not in CLUSTER_CREDENTIALS:
            raise EvidenceError(f"cluster_credentials[{i}].name is not a credential name")
        if name in out:
            raise EvidenceError(f"cluster credential {name!r} is given twice")
        issued = parse_utc(v["issued_at"], f"{name}.issued_at")
        expires = parse_utc(v["expires_at"], f"{name}.expires_at")
        if issued >= expires:
            raise EvidenceError(f"cluster credential {name!r} expires before it is issued")
        out[name] = ClusterCredential(name, issued, expires)
    missing = sorted(set(CLUSTER_CREDENTIALS) - set(out))
    if missing:
        raise EvidenceError(f"no validity evidence for cluster credentials {missing}")
    return out


def parse_evidence_document(doc: object) -> dict:
    """The document's sections, unparsed (each is parsed by its own check). The envelope itself
    must be exactly the frozen format and version."""
    expected = ("format", "format_version", *EVIDENCE_SECTIONS)
    if type(doc) is not dict or set(doc) != set(expected):
        raise EvidenceError(
            f"the admission evidence must have exactly the fields {sorted(expected)}"
        )
    if doc["format"] != EVIDENCE_FORMAT:
        raise EvidenceError(f"evidence format {doc['format']!r} is not {EVIDENCE_FORMAT!r}")
    if type(doc["format_version"]) is not int or doc["format_version"] != EVIDENCE_VERSION:
        raise EvidenceError(f"unsupported evidence format_version {doc['format_version']!r}")
    return MappingProxyType({k: doc[k] for k in EVIDENCE_SECTIONS})


# --- the retained provider-capacity proof (A18.1) -------------------------------------------


@dataclass(frozen=True)
class CapacityProof:
    provider: MappingProxyType
    capacity_usd: Decimal
    established_at: datetime
    sha256: str


def parse_capacity_proof(raw: bytes) -> CapacityProof:
    try:
        doc = strict_json(raw, CAPACITY_FILENAME)
    except FreezeError as exc:
        raise EvidenceError(str(exc)) from None
    v = _fields(
        doc,
        ("capacity_usd", "established_at", "format", "format_version", "provider"),
        CAPACITY_FILENAME,
    )
    if v["format"] != CAPACITY_FORMAT:
        raise EvidenceError(f"capacity proof format {v['format']!r} is not {CAPACITY_FORMAT!r}")
    if type(v["format_version"]) is not int or v["format_version"] != CAPACITY_VERSION:
        raise EvidenceError(f"unsupported capacity proof format_version {v['format_version']!r}")
    try:
        amount = parse_usd(v["capacity_usd"])
    except MoneyError as exc:
        raise EvidenceError(f"capacity_usd: {exc}") from None
    return CapacityProof(
        provider=MappingProxyType(parse_provider(v["provider"])),
        capacity_usd=amount,
        established_at=parse_utc(v["established_at"], "established_at"),
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def render_capacity_proof(
    *, provider_identity: str, capacity_usd: str, established_at: str
) -> bytes:
    """The canonical bytes of a capacity proof (validated by round trip). Writes nothing."""
    from safeops.experiment.campaign.freeze import FROZEN_PROVIDER_NAME, canonical_bytes

    raw = canonical_bytes(
        {
            "format": CAPACITY_FORMAT,
            "format_version": CAPACITY_VERSION,
            "provider": {"name": FROZEN_PROVIDER_NAME, "identity": provider_identity},
            "capacity_usd": capacity_usd,
            "established_at": established_at,
        }
    )
    parse_capacity_proof(raw)
    return raw


def read_capacity_proofs(campaign_dir: Path) -> tuple[bytes, ...]:
    """The retained proof's bytes as read now (one descriptor, never through a symlink): () if
    none is retained. An unreadable retained proof is an error, never "no proof"."""
    try:
        return (read_regular_file(Path(campaign_dir), CAPACITY_FILENAME, limit=1 << 16),)
    except FileMissing:
        return ()
    except FreezeUnavailable as exc:
        raise EvidenceError(str(exc)) from None


# --- qualification accounting (the qualification ledger's entries) --------------------------


@dataclass(frozen=True)
class AccountingEntry:
    attempt_id: str
    accounting: Accounting
    cost_usd: Decimal | None


def parse_accounting_entry(value: object, what: str = "entry") -> AccountingEntry:
    v = _fields(value, ("accounting", "attempt_id", "cost_usd"), what)
    if type(v["attempt_id"]) is not str or _UUID.fullmatch(v["attempt_id"]) is None:
        raise EvidenceError(f"{what}.attempt_id {v['attempt_id']!r} is not a uuid")
    if type(v["accounting"]) is not str:
        raise EvidenceError(f"{what}.accounting must be a string")
    try:
        accounting = Accounting(v["accounting"])
    except ValueError:
        raise EvidenceError(f"{what}.accounting {v['accounting']!r} is unknown") from None
    cost = v["cost_usd"]
    if cost is None:
        if accounting is Accounting.RECONCILED:
            raise EvidenceError(f"{what}: a reconciled attempt records its cost_usd")
        return AccountingEntry(v["attempt_id"], accounting, None)
    try:
        return AccountingEntry(v["attempt_id"], accounting, parse_usd(cost))
    except MoneyError as exc:
        raise EvidenceError(f"{what}.cost_usd: {exc}") from None


# --- local observation of committed bytes ---------------------------------------------------


def observe_files(root: Path, paths: tuple[str, ...]) -> dict[str, str]:
    """`{path: sha256}` of each repository file under `root` as read now. Every component is
    opened without following a symlink; a missing or unreadable file is simply absent, so the
    comparison that consumes this reports it. Depends on nothing host-local but the bytes."""
    out: dict[str, str] = {}
    for path in paths:
        check_repo_path(path)
        *dirs, name = path.split("/")
        try:
            fd = os.open(Path(root), os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            continue
        try:
            ok = True
            for part in dirs:
                try:
                    nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                except OSError:
                    ok = False
                    break
                os.close(fd)
                fd = nfd
            if not ok:
                continue
            try:
                raw = read_regular_file_at(fd, name, limit=MAX_EVIDENCE_FILE_BYTES)
            except FreezeUnavailable:
                continue
        finally:
            os.close(fd)
        out[path] = hashlib.sha256(raw).hexdigest()
    return out
