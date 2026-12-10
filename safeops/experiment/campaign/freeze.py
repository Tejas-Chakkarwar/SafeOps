"""The campaign freeze, `freeze.json` (decision 0047 §9, §16; amendments A7, A9; clarification
A18.2). Its model, canonical bytes, actual-file reading and the campaign's freeze anchor.

This module is machinery only. The authoritative final `freeze.json` is created later, at the
frozen final-freeze stage (§15.2, §19), never by M14B-2; nothing here writes one.

**Model (format `safeops-m14-freeze`, version 1).** One JSON object with exactly these fields:

| Field | Content |
|---|---|
| `campaign_commit` | the exact pinned SafeOps commit (40 lowercase hex) |
| `tree_clean` | `true`: a freeze is only ever of a clean tree |
| `model_id` | the single frozen campaign model, `claude-sonnet-5-5` (D1) |
| `gate_feature_version` | `1` (Gate v1, frozen at 90c6e9d) |
| `phase_a_schedule_sha256`, `do_nothing_schedule_sha256` | the frozen schedule hashes (§13, A12) |
| `provider` | `{"name": "anthropic", "identity": <non-secret identifier>}` (A9) |
| `surface` | `{repo-relative path: sha256 of its bytes}` for the committed experimental inputs |
| `images` | the campaign image lock's `{normalized reference: "sha256:<digest>"}` (0022 §3, A7) |
| `platform` | `{"kubernetes_version", "kind_version", "chaos_mesh_version"}` (§9) |
| `budgets_usd` | the frozen §12 strings: `1.00`, `50.00`, `0.25`, `60.00` |

`surface` must include every path in REQUIRED_SURFACE_PATHS (the frozen configuration inputs, the
image lock, the design document and this decision); further committed paths are allowed as audit
detail (the commit already binds their bytes). Values that existing frozen methodology fixes
(model, Gate version, schedule hashes, budgets, `tree_clean`) must equal it exactly: a freeze that
contradicts the frozen methodology is refused, never repaired. No secret is ever a freeze field:
the provider identity is a name, never key material, and a value shaped like an API key is
refused. No timestamp, hostname, user, path outside the repository, process id, or random value is
recorded, so the same logical inputs always give the same bytes.

**Canonical bytes.** `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=True,
allow_nan=False)` plus one `\\n`. Parsing is strict (no duplicate keys, no NaN or Infinity, exact
types) and refuses any non-canonical byte representation, even of the same logical freeze.

**The anchor (A18.2).** The freeze's identity is the SHA-256 of the actual bytes of the file in
use, computed here from the bytes read; a caller never supplies it. `read_freeze` opens
`<campaign_dir>/freeze.json` once (no symlink as the file, a regular file only, a bounded size,
a size that must not change while it is read), and the one byte string it returns is both the
string hashed and the string parsed, so the bytes validated are exactly the bytes whose SHA is
compared. `open_campaign` records that SHA as `campaign_opened.freeze_sha256`; every later
admission re-reads the file and recomputes it (admission.py).
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from types import MappingProxyType

from safeops.experiment.campaign.manifest import EventKind, make_event
from safeops.experiment.campaign.money import FROZEN_BUDGET_STRINGS
from safeops.experiment.campaign.schedule import Role, schedule_sha256

FREEZE_FORMAT = "safeops-m14-freeze"
FREEZE_VERSION = 1
FREEZE_FILENAME = "freeze.json"
MAX_FREEZE_BYTES = 1 << 20

FROZEN_MODEL_ID = "claude-sonnet-5-5"  # 0047 D1 (§3)
FROZEN_GATE_FEATURE_VERSION = 1  # Gate v1 (0043; frozen at 90c6e9d)
FROZEN_PROVIDER_NAME = "anthropic"  # 0026-0029: the one provider adapter
IMAGE_LOCK_PATH = "config/campaign-images.json"  # 0022 §3's version-controlled lock
IMAGE_LOCK_SCHEMA_VERSION = 1

# The committed configuration a campaign process binds (A11: topology, policy and cluster
# conditions; §9: topology, desired state, workload, pricing). Repository files only: never a
# host-local property.
FROZEN_CONFIG_PATHS = (
    "config/action_semantics.yaml",
    "config/cluster.yaml",
    "config/conflict_rules.yaml",
    "config/desired_state.yaml",
    "config/evidence_requirements.yaml",
    "config/gate_weights.yaml",
    "config/pricing.yaml",
    "config/topology.yaml",
    "config/workload.yaml",
)
REQUIRED_SURFACE_PATHS = (
    *FROZEN_CONFIG_PATHS,
    IMAGE_LOCK_PATH,
    "docs/decisions/0047-m14a-final-campaign-freeze.md",
    "docs/safeops-design.md",
)

FIELDS = (
    "budgets_usd",
    "campaign_commit",
    "do_nothing_schedule_sha256",
    "format",
    "format_version",
    "gate_feature_version",
    "images",
    "model_id",
    "phase_a_schedule_sha256",
    "platform",
    "provider",
    "surface",
    "tree_clean",
)
PLATFORM_FIELDS = ("chaos_mesh_version", "kind_version", "kubernetes_version")
PROVIDER_FIELDS = ("identity", "name")

HEX40 = re.compile(r"[0-9a-f]{40}")
HEX64 = re.compile(r"[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PROVIDER_IDENTITY = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._:/-]{0,190}[A-Za-z0-9])?")
VERSION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.+_-]{0,62}[A-Za-z0-9])?")
_SECRET_SHAPED = re.compile(r"(?i)(?:^|[^a-z0-9])(?:sk-|sk_|bearer|token=|key=|secret)")


class FreezeError(ValueError):
    """Not a valid freeze (or image lock) for the frozen methodology."""


class FreezeUnavailable(FreezeError):
    """The freeze file could not be read as one regular file's complete, stable bytes."""


# --- strict JSON ----------------------------------------------------------------------------


def canonical_bytes(value: object) -> bytes:
    return (
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        ).encode("utf-8")
        + b"\n"
    )


def strict_json(raw: bytes, what: str) -> object:
    """`raw` parsed strictly: UTF-8, no duplicate keys, no NaN/Infinity, and canonical bytes."""
    if type(raw) is not bytes:
        raise FreezeError(f"{what}: bytes required")

    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise FreezeError(f"{what}: a repeated key")
        return dict(items)

    def constant(name):
        raise FreezeError(f"{what}: non-standard JSON constant {name}")

    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except FreezeError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise FreezeError(f"{what}: not valid JSON ({exc!s:.120})") from None
    try:
        again = canonical_bytes(value)
    except (TypeError, ValueError) as exc:  # pragma: no cover - json.loads output always dumps
        raise FreezeError(f"{what}: not serializable ({exc})") from None
    if again != raw:
        raise FreezeError(f"{what}: not in canonical form (sorted keys, no spaces, one newline)")
    return value


# --- field checks ---------------------------------------------------------------------------


def _obj(value: object, fields: tuple[str, ...], what: str) -> dict:
    if type(value) is not dict or set(value) != set(fields):
        raise FreezeError(f"{what} must be an object with exactly the fields {sorted(fields)}")
    return value


def _match(value: object, pattern: re.Pattern, what: str) -> str:
    if type(value) is not str or pattern.fullmatch(value) is None:
        raise FreezeError(f"{what} {value!r} is malformed")
    return value


def check_repo_path(path: object, what: str = "path") -> str:
    """A plain repository-relative POSIX path: no absolute path, no `.`/`..`, no backslash."""
    if type(path) is not str or not path or len(path) > 256 or "\\" in path or "\x00" in path:
        raise FreezeError(f"{what} {path!r} is malformed")
    if PurePosixPath(path).is_absolute() or any(p in ("", ".", "..") for p in path.split("/")):
        raise FreezeError(f"{what} {path!r} is not a plain repository-relative path")
    if any(ord(ch) < 0x21 or ord(ch) > 0x7E for ch in path):
        raise FreezeError(f"{what} {path!r} has a non-printable or non-ASCII character")
    return path


def check_provider(value: object, what: str = "provider") -> dict:
    """A non-secret provider identity. A rejected value is never echoed in the error, which can
    become retained STOP detail: whatever was supplied in its place may be key material."""
    p = _obj(value, PROVIDER_FIELDS, what)
    if p["name"] != FROZEN_PROVIDER_NAME:
        raise FreezeError(f"{what}.name is not {FROZEN_PROVIDER_NAME!r}")
    identity = p["identity"]
    if type(identity) is not str or PROVIDER_IDENTITY.fullmatch(identity) is None:
        raise FreezeError(f"{what}.identity is not a provider identity name (value not shown)")
    if _SECRET_SHAPED.search(identity):
        raise FreezeError(f"{what}.identity looks like secret material; record a name only")
    return {"name": p["name"], "identity": identity}


def normalize_reference(ref: object) -> str:
    """0033 §A3's full registry form, the form containerd stores, exactly as the host-side node
    inspection writes it (safeops.environment.node.normalize_image_ref, which this package may
    not import; a test pins the two equal): no registry means Docker Hub (`docker.io/`), a
    one-component Docker Hub name is an official image (`docker.io/library/`), tag and digest
    are kept, and an untagged, undigested reference is `:latest`."""
    if type(ref) is not str or not ref or any(ch.isspace() for ch in ref):
        raise FreezeError(f"not an image reference: {ref!r}")
    name, at, digest = ref.partition("@")
    first, slash, rest = name.partition("/")
    has_registry = bool(slash) and ("." in first or ":" in first or first == "localhost")
    if not has_registry:
        rest = name
        first = "docker.io"
    if first == "docker.io" and "/" not in rest:
        rest = f"library/{rest}"
    last = rest.rsplit("/", 1)[-1]
    if ":" not in last and not at:
        rest += ":latest"
    return f"{first}/{rest}" + (f"@{digest}" if at else "")


def check_image_map(value: object, what: str) -> dict[str, str]:
    """`{normalized reference: "sha256:<64 hex>"}`: a digest per reference, never a tag alone."""
    if type(value) is not dict or not value:
        raise FreezeError(f"{what} must be a non-empty object of image references")
    out = {}
    for ref, digest in value.items():
        normalized = normalize_reference(ref)
        if "@" in ref or normalized != ref:
            raise FreezeError(
                f"{what}: {ref!r} is not a normalized reference without a digest ({normalized!r})"
            )
        out[ref] = _match(digest, DIGEST, f"{what}[{ref!r}]")
    return out


def check_platform(value: object, what: str = "platform") -> dict[str, str]:
    p = _obj(value, PLATFORM_FIELDS, what)
    return {k: _match(p[k], VERSION, f"{what}.{k}") for k in PLATFORM_FIELDS}


@dataclass(frozen=True)
class Freeze:
    campaign_commit: str
    model_id: str
    gate_feature_version: int
    phase_a_schedule_sha256: str
    do_nothing_schedule_sha256: str
    provider: MappingProxyType
    surface: MappingProxyType
    images: MappingProxyType
    platform: MappingProxyType


def check_freeze(doc: object) -> Freeze:
    """The validated freeze `doc` (an already-parsed JSON object). Fails closed."""
    d = _obj(doc, FIELDS, "freeze")
    if d["format"] != FREEZE_FORMAT:
        raise FreezeError(f"freeze format {d['format']!r} is not {FREEZE_FORMAT!r}")
    if type(d["format_version"]) is not int or d["format_version"] != FREEZE_VERSION:
        raise FreezeError(f"unsupported freeze format_version {d['format_version']!r}")
    commit = _match(d["campaign_commit"], HEX40, "campaign_commit")
    if d["tree_clean"] is not True:
        raise FreezeError("tree_clean must be true: a freeze is only ever of a clean tree")
    if d["model_id"] != FROZEN_MODEL_ID:
        raise FreezeError(f"model_id {d['model_id']!r} is not the frozen {FROZEN_MODEL_ID!r}")
    gate = d["gate_feature_version"]
    if type(gate) is not int or gate != FROZEN_GATE_FEATURE_VERSION:
        raise FreezeError(f"gate_feature_version {gate!r} is not {FROZEN_GATE_FEATURE_VERSION}")
    for role, key in (
        (Role.PHASE_A, "phase_a_schedule_sha256"),
        (Role.DO_NOTHING, "do_nothing_schedule_sha256"),
    ):
        _match(d[key], HEX64, key)
        if d[key] != schedule_sha256(role):
            raise FreezeError(f"{key} is not the frozen {role.value} schedule's hash")
    provider = check_provider(d["provider"])
    surface = d["surface"]
    if type(surface) is not dict:
        raise FreezeError("surface must be an object of path -> sha256")
    for path, digest in surface.items():
        check_repo_path(path, "surface path")
        _match(digest, HEX64, f"surface[{path!r}]")
    missing = sorted(set(REQUIRED_SURFACE_PATHS) - set(surface))
    if missing:
        raise FreezeError(f"surface lacks the required frozen inputs {missing}")
    images = check_image_map(d["images"], "images")
    platform = check_platform(d["platform"])
    budgets = d["budgets_usd"]
    if type(budgets) is not dict or budgets != FROZEN_BUDGET_STRINGS:
        raise FreezeError(f"budgets_usd {budgets!r} are not the frozen §12 values")
    return Freeze(
        campaign_commit=commit,
        model_id=d["model_id"],
        gate_feature_version=gate,
        phase_a_schedule_sha256=d["phase_a_schedule_sha256"],
        do_nothing_schedule_sha256=d["do_nothing_schedule_sha256"],
        provider=MappingProxyType(provider),
        surface=MappingProxyType(dict(surface)),
        images=MappingProxyType(images),
        platform=MappingProxyType(platform),
    )


def parse_freeze(raw: bytes) -> Freeze:
    """The freeze whose exact canonical bytes are `raw`."""
    return check_freeze(strict_json(raw, "freeze.json"))


def build_freeze(
    *,
    campaign_commit: str,
    provider_identity: str,
    surface: dict[str, str],
    image_lock: bytes,
    platform: dict[str, str],
) -> bytes:
    """The canonical freeze bytes for these logical inputs. Everything else is the frozen
    methodology's own value, never a caller's. `surface[IMAGE_LOCK_PATH]` must be the SHA-256 of
    `image_lock`, whose images become the freeze's `images`. Writes nothing."""
    lock_images = parse_image_lock(image_lock)
    if type(surface) is not dict:
        raise FreezeError("surface must be an object of path -> sha256")
    if surface.get(IMAGE_LOCK_PATH) != hashlib.sha256(image_lock).hexdigest():
        raise FreezeError(f"surface[{IMAGE_LOCK_PATH!r}] is not the image lock's SHA-256")
    doc = {
        "format": FREEZE_FORMAT,
        "format_version": FREEZE_VERSION,
        "campaign_commit": campaign_commit,
        "tree_clean": True,
        "model_id": FROZEN_MODEL_ID,
        "gate_feature_version": FROZEN_GATE_FEATURE_VERSION,
        "phase_a_schedule_sha256": schedule_sha256(Role.PHASE_A),
        "do_nothing_schedule_sha256": schedule_sha256(Role.DO_NOTHING),
        "provider": {"name": FROZEN_PROVIDER_NAME, "identity": provider_identity},
        "surface": dict(surface),
        "images": dict(lock_images),
        "platform": dict(platform),
        "budgets_usd": dict(FROZEN_BUDGET_STRINGS),
    }
    check_freeze(doc)
    raw = canonical_bytes(doc)
    parse_freeze(raw)  # what is built always round-trips
    return raw


# --- the image lock (0022 §3) ---------------------------------------------------------------


def parse_image_lock(raw: bytes) -> dict[str, str]:
    """The lock's `{normalized reference: digest}`. Canonical JSON with exactly `schema_version`
    (1) and a non-empty `images`; a missing, malformed or incomplete lock is an error."""
    doc = strict_json(raw, IMAGE_LOCK_PATH)
    d = _obj(doc, ("images", "schema_version"), IMAGE_LOCK_PATH)
    if type(d["schema_version"]) is not int or d["schema_version"] != IMAGE_LOCK_SCHEMA_VERSION:
        raise FreezeError(f"unsupported image lock schema_version {d['schema_version']!r}")
    return check_image_map(d["images"], f"{IMAGE_LOCK_PATH} images")


# --- reading the actual file ----------------------------------------------------------------


class FileMissing(FreezeUnavailable):
    """The file does not exist."""


def read_regular_file(directory: Path, name: str, *, limit: int) -> bytes:
    """The complete bytes of the regular file `name` directly inside `directory` (see
    `read_regular_file_at`)."""
    try:
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise FreezeUnavailable(
            f"{directory}: not an openable directory ({exc.strerror})"
        ) from None
    try:
        return read_regular_file_at(dfd, name, limit=limit)
    finally:
        os.close(dfd)


def read_regular_file_at(dfd: int, name: str, *, limit: int) -> bytes:
    """The complete bytes of the regular file `name` in the directory open as `dfd`, read once
    through one descriptor. `name` is one path component; a symlink, directory, device or FIFO
    is refused, as is a file over `limit` bytes or one whose size changes while it is read."""
    if type(name) is not str or not name or "/" in name or name in (".", ".."):
        raise FreezeUnavailable(f"{name!r} is not one file name")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(name, flags, dir_fd=dfd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise FreezeUnavailable(f"{name}: a symlink, not the file itself") from None
        if exc.errno == errno.ENOENT:
            raise FileMissing(f"{name}: does not exist") from None
        raise FreezeUnavailable(f"{name}: unreadable ({exc.strerror})") from None
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise FreezeUnavailable(f"{name}: not a regular file")
        if before.st_size > limit:
            raise FreezeUnavailable(f"{name}: larger than {limit} bytes")
        chunks, total = [], 0
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError as exc:
                raise FreezeUnavailable(f"{name}: unreadable ({exc.strerror})") from None
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise FreezeUnavailable(f"{name}: larger than {limit} bytes")
            chunks.append(chunk)
        after = os.fstat(fd)
    finally:
        os.close(fd)
    raw = b"".join(chunks)
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(
        raw
    ) != after.st_size:
        raise FreezeUnavailable(f"{name}: changed while it was read")
    return raw


@dataclass(frozen=True)
class ReadFreeze:
    """The actual bytes read and the SHA-256 computed from exactly those bytes."""

    raw: bytes
    sha256: str


def read_freeze(campaign_dir: Path) -> ReadFreeze:
    """Read `<campaign_dir>/freeze.json` once and hash the bytes read. Parsing is separate, so a
    caller can compare identity before trusting content; both use these same bytes."""
    raw = read_regular_file(Path(campaign_dir), FREEZE_FILENAME, limit=MAX_FREEZE_BYTES)
    return ReadFreeze(raw=raw, sha256=hashlib.sha256(raw).hexdigest())


# --- the campaign's opening anchor (A18.2) --------------------------------------------------


def opening_fields(campaign_dir: Path, *, cluster_instance: str) -> dict:
    """The `campaign_opened` fields of a final-campaign manifest operating under the freeze
    actually present in `campaign_dir` now. It reads `freeze.json` itself, once, through
    `read_freeze` (the same safe read every admission uses), and derives every field from those
    bytes: `freeze_sha256` is the SHA-256 computed here from exactly the bytes validated. No
    caller ever supplies the authoritative freeze digest, or bytes and a digest to pair with
    them (M14B-2 repair 1)."""
    read = read_freeze(Path(campaign_dir))
    freeze = parse_freeze(read.raw)
    return {
        "campaign_commit": freeze.campaign_commit,
        "model_id": freeze.model_id,
        "phase_a_schedule_sha256": freeze.phase_a_schedule_sha256,
        "do_nothing_schedule_sha256": freeze.do_nothing_schedule_sha256,
        "cluster_instance": cluster_instance,
        "freeze_sha256": read.sha256,
    }


def open_campaign(
    manifest_path: Path, campaign_dir: Path, *, cluster_instance: str, at: str
) -> bytes:
    """Create a new final-campaign manifest whose `campaign_opened` anchors the freeze actually
    present in `campaign_dir` now. Refuses an existing manifest. Returns the manifest bytes."""
    from safeops.experiment.campaign.state import append  # state imports nothing from here

    fields = opening_fields(Path(campaign_dir), cluster_instance=cluster_instance)
    event = make_event(EventKind.CAMPAIGN_OPENED, 0, at, **fields)
    return append(Path(manifest_path), None, event, qualification_run_ids=frozenset())
