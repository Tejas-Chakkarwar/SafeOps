"""The final-freeze tooling (decision 0047 A19.8; §9, §12, §16, A9, A18.1, A18.2, A19.7;
decision 0022 §3). M14B-4b; docs/decisions/0049 §3-§6.

A19.8: "The commands that write the image lock, freeze.json and the capacity proof are implemented
in M14B-4, tested offline only, and first run at the final-freeze stage (§19)." They are not part
of the `safeops campaign` surface (A19.9), so they are a module entry point of their own:

    python -m safeops.experiment.campaign.execution.final_freeze image-lock
    python -m safeops.experiment.campaign.execution.final_freeze capacity-proof \\
        --provider-identity NAME --capacity-usd AMOUNT
    python -m safeops.experiment.campaign.execution.final_freeze freeze --provider-identity NAME \\
        --kubernetes-version V --kind-version V --chaos-mesh-version X.Y.Z
    python -m safeops.experiment.campaign.execution.final_freeze check

Every output is exactly what the existing readers consume, built by the existing B2 machinery
(`freeze.build_freeze`, `evidence.render_capacity_proof`, the image lock's canonical form) and read
back through the existing readers (`freeze.read_freeze`/`parse_freeze`, `parse_image_lock`,
`evidence.read_capacity_proofs`/`parse_capacity_proof`) before success is reported. Admission and
every reader are unchanged. Every file is written once (`O_EXCL`, never through a symlink, fsynced
with its directory); an existing file is never replaced, so nothing is ever regenerated.

**image-lock** (0022 §3). Reads the per-bootstrap observation `.safeops/images.json` that
`cluster-up` wrote (its `running` section: every image the bootstrap saw running, by the digest
the pods report; its `built` section: the testbed images built and loaded) and writes the
version-controlled lock `config/campaign-images.json`: `{normalized reference: digest}` of every
running image. Each running reference needs exactly one digest, whose repository is the
reference's own; every built image must be running at its built index digest. N-9 (the M14
repair; decision 0051, the owner's readings R-A and R-B): a built image's image id may name kind's
import repository (`docker.io/library/import-YYYY-MM-DD`), provided every digest is the one
bootstrap computed for it; a running key that is a bare image id is locked under the tagged key of
the one configured digest-pinned image (`config/cluster.yaml`'s `postgres_image`) whose repository
and digest its image ids report, identically. The lock is a
`config/` change: the operator commits it, and the frozen classifier runs on it (§16, §19). It
proves nothing about A7: the equivalence of the node's runtime image identity to the lock's digest
identity stays a live-preflight proof obligation (A7, A7-N1).

**capacity-proof** (A18.1, A9, A19.7). Writes the one-time retained operational-preflight proof
`data/campaign/m14/provider-capacity.json` that the owner has established (from the provider
console; no provider, billing or Admin API call is made here or at any admission): the frozen
provider's non-secret identity name, the proven capacity (at least $60.00) and the moment it is
recorded (this clock, UTC). No key material is read, stored or echoed.

**freeze** (§9, A18.2, A19.8). Builds `data/campaign/m14/freeze.json` from a clean HEAD (issue
#11's one clean-tree semantics, through `checkout.observe_checkout`): the commit; the surface
hashes of REQUIRED_SURFACE_PATHS, each equal both in the working tree (what admission observes)
and in the commit; the committed image lock; the operator's non-secret provider identity; the
platform versions in the exact form the live readers report (the Chaos Mesh version `X.Y.Z`, no
`v`, OD-1-M option (a)); and everything the frozen methodology fixes. It refuses a design document
that is still the Revision-5.1 blob 0047 §15.1 records: Revision 6 precedes the freeze (§15.2).
The whole-project review and the owner's Revision-6 approval are operator preconditions, not
machine gates. It prints the freeze's SHA-256, which `campaign open` anchors.

**check**. Offline validation of whatever is present: the lock, the freeze (its images equal to
the lock, its lock hash the lock's bytes) and the capacity proof (at least $60.00, not
future-dated, the freeze's provider). Reads files only.

**Exit codes** (the campaign command family's convention): 0 done; 2 usage; 12 refused (an input
or a precondition; nothing written); 14 (check only) an artifact is not there yet, an operator
step is outstanding; 16 integrity (an existing artifact or the bootstrap observation is unreadable,
malformed or inconsistent; nothing written). No STOP is ever recorded here (13 is unused).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from safeops.experiment.campaign.evidence import (
    CAPACITY_FILENAME,
    EvidenceError,
    observe_files,
    parse_capacity_proof,
    read_capacity_proofs,
    render_capacity_proof,
)
from safeops.experiment.campaign.execution.checkout import observe_checkout
from safeops.experiment.campaign.execution.phase_a import MANIFEST_NAME
from safeops.experiment.campaign.execution.production import (
    CAMPAIGN_SUBDIR,
    QUALIFICATION_SUBDIR,
    digest_pinned_locks,
    digest_ref,
)
from safeops.experiment.campaign.freeze import (
    FREEZE_FILENAME,
    FROZEN_PROVIDER_NAME,
    HEX40,
    IMAGE_LOCK_PATH,
    IMAGE_LOCK_SCHEMA_VERSION,
    REQUIRED_SURFACE_PATHS,
    FileMissing,
    FreezeError,
    FreezeUnavailable,
    build_freeze,
    canonical_bytes,
    check_platform,
    check_provider,
    normalize_reference,
    parse_freeze,
    parse_image_lock,
    read_freeze,
    read_regular_file,
)
from safeops.experiment.campaign.money import MoneyError, capacity_sufficient, parse_usd
from safeops.experiment.source_tree import git_argv, reader_env

OK = 0
USAGE = 2
REFUSED = 12
OPERATOR = 14
INTEGRITY = 16

OBSERVATION_DIR = ".safeops"  # where cluster-up writes images.json (config/cluster.yaml)
OBSERVATION_NAME = "images.json"
MAX_OBSERVATION_BYTES = 1 << 20
MAX_LOCK_BYTES = 1 << 20
DESIGN_PATH = "docs/safeops-design.md"
# 0047 §15.1: the design document's Revision-5.1 blob, the only version ever committed before
# Revision 6. §15.2: Revision 6 precedes the final freeze.
REVISION_5_1_DESIGN_BLOB = "63dfe5ea93e943aa87e13f5444c5f9c637f3e812"
# The form the live platform reader reports (production.running_chaos_mesh_version; 0048 §7).
CHAOS_MESH_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
# The forms the live Kubernetes and kind readers report (production.LiveReaders.kubernetes_version:
# serverVersion.gitVersion; kind_version: the token after `kind`), ASCII digits only (the M14
# repair, MF-1; decision 0051). Admission compares by exact equality, so the freeze must hold them.
KUBERNETES_VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+_-]+)?")
KIND_VERSION = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.]+)?")
_IMAGE_ID = re.compile(r"([^@\s]+)@(sha256:[0-9a-f]{64})")
# N-9 (decision 0051; the owner's N-9 approval). R-B: a running key that is a bare image id (the
# image's local config id, which a pod reports for an image pulled by tag and digest). R-A: the
# repository `kind load` gives a loaded archive's digest: exactly
# docker.io/library/import-YYYY-MM-DD.
_BARE_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
_KIND_IMPORT = re.compile(
    r"docker\.io/library/import-[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
)
CLUSTER_CONFIG = "config/cluster.yaml"
GIT_TIMEOUT_S = 60


class Refused(Exception):
    """An input or a precondition is refused; nothing was written."""

    code = REFUSED


class Integrity(Refused):
    """An existing artifact or the bootstrap observation is unreadable, malformed or
    inconsistent; nothing was written."""

    code = INTEGRITY


# --- writing once --------------------------------------------------------------------------------


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _walk_create(root: Path, path: Path) -> int:
    """`path`'s directory descriptor, every component below `root` opened (or created, then
    opened) relative to its parent's descriptor with O_NOFOLLOW: a symlinked component, an
    intermediate one included, is refused and nothing is created through it (the M14 repair,
    N-8; decision 0051)."""
    try:
        parts = Path(path).relative_to(Path(root)).parts
    except ValueError:
        raise Refused(f"{path}: not below the repository root") from None
    if any(part in ("", ".", "..") for part in parts):
        raise Refused(f"{path}: not a plain path below the repository root")
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise Refused(f"{root}: not an openable directory ({exc.strerror})") from None
    for part in parts:
        try:
            try:
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, 0o755, dir_fd=fd)
                nxt = os.open(part, _DIR_FLAGS, dir_fd=fd)
        except OSError as exc:
            os.close(fd)
            raise Refused(f"{path}: {part} is not a plain directory ({exc.strerror})") from None
        os.close(fd)
        fd = nxt
    return fd


def _open_dir(path: Path, *, create: bool, root: Path | None = None) -> int:
    if create:
        if root is None:
            raise Refused(f"{path}: creating it needs the repository root")
        return _walk_create(root, path)
    try:
        return os.open(path, _DIR_FLAGS)
    except OSError as exc:
        raise Refused(f"{path}: not an openable directory ({exc.strerror})") from None


def write_once(
    directory: Path, name: str, raw: bytes, *, create: bool = False, root: Path | None = None
) -> None:
    """Create `directory/name` with exactly `raw`: never over an existing file and never through
    a symlink (with `create`, no directory component below `root` either); the file and its
    directory are fsynced before success."""
    dfd = _open_dir(Path(directory), create=create, root=root)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        try:
            fd = os.open(name, flags, 0o644, dir_fd=dfd)
        except FileExistsError:
            raise Refused(f"{name} already exists; it is written once and never replaced") from None
        except OSError as exc:
            raise Refused(f"{name}: not writable ({exc.strerror})") from None
        try:
            view = memoryview(raw)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _exists(directory: Path, name: str) -> bool:
    return os.path.lexists(Path(directory) / name)


def campaign_dir(repo_root: Path) -> Path:
    return Path(repo_root).joinpath(*CAMPAIGN_SUBDIR)


# --- the image lock (0022 §3) --------------------------------------------------------------------


def _repository(normalized: str) -> str:
    """`registry/path` of a normalized tagged reference (its tag removed)."""
    head, slash, last = normalized.rpartition("/")
    return f"{head}{slash}{last.partition(':')[0]}"


def _strict_json(raw: bytes, what: str) -> object:
    def pairs(items):
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            raise Integrity(f"{what}: a repeated key")
        return dict(items)

    def constant(name):
        raise Integrity(f"{what}: non-standard JSON constant {name}")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)
    except Integrity:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Integrity(f"{what}: not valid JSON") from None


def _image_ids(what: str, ref: str, ids: object) -> list[tuple[str, str]]:
    """`(normalized image id, digest)` of each recorded image id of `ref`, strictly."""
    if type(ids) is not list or not ids or any(type(i) is not str for i in ids):
        raise Integrity(f"{what}: {ref!r} has no recorded image digest")
    out = []
    for image_id in ids:
        m = _IMAGE_ID.fullmatch(image_id)
        if m is None:
            raise Integrity(f"{what}: {ref!r} has an unreadable image id")
        try:
            out.append((normalize_reference(image_id), m.group(2)))
        except FreezeError:
            raise Integrity(f"{what}: {ref!r} has an unreadable image id") from None
    return out


def lock_from_observation(raw: bytes, pins: dict[str, str]) -> bytes:
    """The canonical image-lock bytes for the bootstrap observation `raw` (`.safeops/images.json`)
    and the configured digest-pinned images `pins` (production.digest_pinned_locks). Fails closed
    on anything missing, ambiguous or contradictory.

    A built image is checked by the index digest bootstrap computed for it, which is what its pods
    report (R-A), and locked at its `manifest_digest`: the index's one manifest, which the node's
    tag row carries and which admission, the rebuild check and the quarantine check read (owner
    ruling IMAGEFIX-1, decision 0051). A built entry whose `manifest_digest` is missing, not of the
    form `sha256:<64 lowercase hex>`, or equal to its `index_digest` refuses the whole lock."""
    what = f"{OBSERVATION_DIR}/{OBSERVATION_NAME}"
    if type(pins) is not dict or not pins:
        raise Integrity(f"{CLUSTER_CONFIG}: no configured digest-pinned image")
    doc = _strict_json(raw, what)
    if type(doc) is not dict or type(doc.get("running")) is not dict or not doc["running"]:
        raise Integrity(f"{what}: no running images recorded")
    if type(doc.get("built")) is not dict or not doc["built"]:
        raise Integrity(f"{what}: no built images recorded")
    built: dict[str, object] = {}
    manifest_digests: dict[str, str] = {}
    for name, info in doc["built"].items():
        if type(info) is not dict or type(info.get("ref")) is not str:
            raise Integrity(f"{what}: built image {name!r} is unreadable")
        try:
            built[normalize_reference(info["ref"])] = info.get("index_digest")
        except FreezeError:
            raise Integrity(f"{what}: built image {name!r} is unreadable") from None
        manifest_digest = info.get("manifest_digest")
        if (
            type(manifest_digest) is not str
            or not _BARE_IMAGE_ID.fullmatch(manifest_digest)  # exactly sha256:<64 lowercase hex>
            or manifest_digest == info.get("index_digest")
        ):
            raise Integrity(f"{what}: built image {name!r} has no manifest digest of its own")
        manifest_digests[normalize_reference(info["ref"])] = manifest_digest
    lock: dict[str, str] = {}
    for ref, ids in doc["running"].items():
        if type(ref) is str and _BARE_IMAGE_ID.fullmatch(ref):
            # R-B: one identical repository@digest across this key's image ids, matching exactly
            # one configured digest-pinned image; the bare id itself is the local config id.
            pairs = {normalized for normalized, _ in _image_ids(what, ref, ids)}
            if len(pairs) != 1:
                raise Integrity(f"{what}: {ref!r} reports more than one repository@digest")
            (pair,) = pairs
            matches = [key for key, digest in pins.items() if digest_ref(key, digest) == pair]
            if len(matches) != 1:
                raise Integrity(
                    f"{what}: {ref!r} matches {len(matches)} configured digest-pinned images,"
                    " not exactly one"
                )
            normalized, digest = matches[0], pair.partition("@")[2]
        else:
            try:
                normalized = normalize_reference(ref)
            except FreezeError:
                raise Integrity(f"{what}: a running reference is unreadable") from None
            if "@" in normalized:
                raise Integrity(
                    f"{what}: {ref!r} is digest-pinned; a lock key is a tagged reference"
                )
            digests = set()
            for image_id, image_digest in _image_ids(what, ref, ids):
                repository = image_id.partition("@")[0]
                if normalized in built:
                    # R-A: a built image is identified by the digest bootstrap computed for it;
                    # its image id names its own repository or kind's import repository.
                    if repository != _repository(normalized) and not _KIND_IMPORT.fullmatch(
                        repository
                    ):
                        raise Integrity(f"{what}: {ref!r} reports another repository's digest")
                    if image_digest != built[normalized]:
                        raise Integrity(f"{what}: {ref!r} is not running at its built digest")
                elif repository != _repository(normalized):
                    raise Integrity(f"{what}: {ref!r} reports another repository's digest")
                digests.add(image_digest)
            if len(digests) != 1:
                raise Integrity(f"{what}: {ref!r} runs with more than one digest")
            digest = digests.pop()
        if normalized in lock:
            raise Integrity(f"{what}: two running references normalize to {normalized!r}")
        lock[normalized] = digest
    for key, index_digest in built.items():
        if lock.get(key) != index_digest:
            raise Integrity(f"{what}: built image {key!r} is not running at its index digest")
        lock[key] = manifest_digests[key]
    out = canonical_bytes({"images": lock, "schema_version": IMAGE_LOCK_SCHEMA_VERSION})
    if parse_image_lock(out) != lock:  # pragma: no cover - the canonical form always round-trips
        raise Integrity("the image lock does not round-trip")
    return out


def configured_pins(repo_root: Path) -> dict[str, str]:
    """The configured digest-pinned images (`config/cluster.yaml`'s `postgres_image`), read
    through the existing loader; a missing, unreadable or not digest-pinned pin refuses the whole
    lock (N-9; the owner's N-9 approval)."""
    from safeops.cluster import load_cluster_config

    try:
        cfg = load_cluster_config(Path(repo_root) / CLUSTER_CONFIG)
    except Exception:
        raise Integrity(f"{CLUSTER_CONFIG} is missing or unreadable") from None
    try:
        return digest_pinned_locks(cfg.postgres_image)
    except ValueError as exc:
        raise Integrity(f"{CLUSTER_CONFIG} postgres_image: {exc}") from None


def write_image_lock(repo_root: Path) -> str:
    """Write `config/campaign-images.json` from the bootstrap observation; its SHA-256."""
    root = Path(repo_root)
    config = root / "config"
    name = Path(IMAGE_LOCK_PATH).name
    if _exists(config, name):
        raise Refused(f"{IMAGE_LOCK_PATH} already exists; it is never regenerated")
    try:
        raw = read_regular_file(
            root / OBSERVATION_DIR, OBSERVATION_NAME, limit=MAX_OBSERVATION_BYTES
        )
    except FileMissing:
        raise Refused(f"no bootstrap observation {OBSERVATION_DIR}/{OBSERVATION_NAME}") from None
    except FreezeUnavailable:
        raise Integrity(f"{OBSERVATION_DIR}/{OBSERVATION_NAME} is unreadable") from None
    lock = lock_from_observation(raw, configured_pins(root))
    write_once(config, name, lock)
    back = read_regular_file(config, name, limit=MAX_LOCK_BYTES)
    if back != lock:  # pragma: no cover - written once, then read back
        raise Integrity(f"{IMAGE_LOCK_PATH} does not read back as written")
    parse_image_lock(back)
    return hashlib.sha256(back).hexdigest()


# --- the capacity proof (A18.1) ------------------------------------------------------------------


def _provider(identity: object) -> dict:
    try:
        return check_provider({"name": FROZEN_PROVIDER_NAME, "identity": identity})
    except FreezeError as exc:  # its text never echoes the identity
        raise Refused(str(exc)) from None


def _no_dir(cdir: Path) -> bool:
    """The campaign directory does not exist yet (so nothing is retained in it)."""
    return not os.path.lexists(cdir)


def _retained_freeze(cdir: Path):
    """The retained freeze, if any (None when there is none)."""
    if _no_dir(cdir):
        return None
    try:
        return parse_freeze(read_freeze(cdir).raw)
    except FileMissing:
        return None
    except FreezeError:
        raise Integrity("the retained freeze.json is unreadable or invalid") from None


def _retained_proof(cdir: Path):
    """The retained capacity proof, if any (None when there is none)."""
    if _no_dir(cdir):
        return None
    try:
        proofs = read_capacity_proofs(cdir)
    except EvidenceError:
        raise Integrity(f"the retained {CAPACITY_FILENAME} is unreadable") from None
    if not proofs:
        return None
    try:
        return parse_capacity_proof(proofs[0])
    except EvidenceError:
        raise Integrity(f"the retained {CAPACITY_FILENAME} is invalid") from None


def utc_text(now: datetime) -> str:
    if type(now) is not datetime or now.tzinfo is None or now.utcoffset() is None:
        raise Refused("the clock is not timezone-aware")
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_capacity_proof(
    repo_root: Path, *, provider_identity: str, capacity_usd: str, now: datetime
) -> str:
    """Write the retained provider-capacity proof once; its SHA-256."""
    provider = _provider(provider_identity)
    try:
        amount = parse_usd(capacity_usd)
    except MoneyError:
        raise Refused("--capacity-usd is not a plain decimal USD amount") from None
    if not capacity_sufficient(amount):
        raise Refused("the proven capacity is below the frozen $60.00 (A9, A18.1)")
    cdir = campaign_dir(repo_root)
    if _exists(cdir, CAPACITY_FILENAME):
        raise Refused(f"{CAPACITY_FILENAME} already exists; the proof is one-time (A18.1)")
    freeze = _retained_freeze(cdir)
    if freeze is not None and dict(freeze.provider) != provider:
        raise Refused("the provider identity is not the retained freeze's (A19.7)")
    raw = render_capacity_proof(
        provider_identity=provider["identity"],
        capacity_usd=capacity_usd,
        established_at=utc_text(now),
    )
    write_once(cdir, CAPACITY_FILENAME, raw, create=True, root=Path(repo_root))
    (back,) = read_capacity_proofs(cdir)
    if back != raw:  # pragma: no cover - written once, then read back
        raise Integrity(f"{CAPACITY_FILENAME} does not read back as written")
    parse_capacity_proof(back)
    return hashlib.sha256(back).hexdigest()


# --- the freeze (§9, A18.2) ----------------------------------------------------------------------

Runner = Callable[..., subprocess.CompletedProcess]


def _git_bytes(repo_root: Path, runner: Runner, *args: str) -> bytes | None:
    try:
        proc = runner(  # OQ-13: fixed to the repository, location variables removed
            list(git_argv(repo_root, *args)),
            cwd=str(repo_root),
            env=reader_env(),
            capture_output=True,
            timeout=GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = proc.stdout
    if proc.returncode != 0 or type(out) is not bytes:
        return None
    return out


def _clean_head(repo_root: Path, runner: Runner) -> str:
    obs = observe_checkout(Path(repo_root), runner=runner)
    head = obs.head_commit
    if type(head) is not str or HEX40.fullmatch(head) is None or obs.tree_clean is not True:
        raise Refused("the checkout is not a clean tree at a readable commit (issue #11 semantics)")
    return head


def committed_surface(repo_root: Path, head: str, runner: Runner) -> dict[str, str]:
    """`{path: sha256}` of REQUIRED_SURFACE_PATHS, each identical in the working tree (what
    admission observes) and in commit `head`."""
    observed = observe_files(Path(repo_root), REQUIRED_SURFACE_PATHS)
    out = {}
    for path in REQUIRED_SURFACE_PATHS:
        blob = _git_bytes(repo_root, runner, "cat-file", "blob", f"{head}:{path}")
        if blob is None or path not in observed:
            raise Refused(f"{path} is not committed at {head} and present in the checkout")
        digest = hashlib.sha256(blob).hexdigest()
        if observed[path] != digest:
            raise Refused(f"{path} differs between the checkout and commit {head}")
        out[path] = digest
    return out


def _design_is_revised(repo_root: Path, head: str, runner: Runner) -> None:
    blob = _git_bytes(repo_root, runner, "rev-parse", f"{head}:{DESIGN_PATH}")
    if blob is None:
        raise Refused(f"{DESIGN_PATH} is not readable at {head}")
    if blob.decode("ascii", "replace").strip() == REVISION_5_1_DESIGN_BLOB:
        raise Refused(
            f"{DESIGN_PATH} is still Revision 5.1 (0047 §15.1); Revision 6 precedes the freeze"
        )


def reader_form_problems(platform: dict) -> list[str]:
    """The platform values not in the form the live readers report (MF-1): admission would see a
    condition-6 mismatch for each."""
    problems = []
    for field, pattern, form in (
        ("kubernetes_version", KUBERNETES_VERSION, "vX.Y.Z"),
        ("kind_version", KIND_VERSION, "vX.Y.Z"),
        ("chaos_mesh_version", CHAOS_MESH_VERSION, "X.Y.Z (no 'v')"),
    ):
        value = platform.get(field)
        if type(value) is not str or pattern.fullmatch(value) is None:
            problems.append(f"{field} is not {form} exactly as the live reader reports it")
    return problems


def platform_section(kubernetes: str, kind: str, chaos_mesh: str) -> dict[str, str]:
    if type(chaos_mesh) is not str or CHAOS_MESH_VERSION.fullmatch(chaos_mesh) is None:
        raise Refused(
            "--chaos-mesh-version must be X.Y.Z exactly as the live reader reports it (no 'v')"
        )
    if type(kubernetes) is not str or KUBERNETES_VERSION.fullmatch(kubernetes) is None:
        raise Refused(
            "--kubernetes-version must be vX.Y.Z exactly as the live reader reports it"
            " (serverVersion.gitVersion)"
        )
    if type(kind) is not str or KIND_VERSION.fullmatch(kind) is None:
        raise Refused("--kind-version must be vX.Y.Z exactly as `kind version` reports it")
    try:
        return check_platform(
            {
                "kubernetes_version": kubernetes,
                "kind_version": kind,
                "chaos_mesh_version": chaos_mesh,
            }
        )
    except FreezeError as exc:
        raise Refused(str(exc)) from None


def _qualification_started(root: Path) -> bool:
    """The qualification root exists as anything but an empty, real directory (N-7 (b))."""
    qroot = Path(root).joinpath(*QUALIFICATION_SUBDIR)
    if not os.path.lexists(qroot):
        return False
    if os.path.islink(qroot) or not os.path.isdir(qroot):
        return True
    try:
        return bool(os.listdir(qroot))
    except OSError:
        return True


def write_freeze(
    repo_root: Path,
    *,
    provider_identity: str,
    kubernetes_version: str,
    kind_version: str,
    chaos_mesh_version: str,
    runner: Runner = subprocess.run,
) -> str:
    """Build and write the authoritative freeze.json from a clean HEAD; its SHA-256."""
    root = Path(repo_root)
    provider = _provider(provider_identity)
    platform = platform_section(kubernetes_version, kind_version, chaos_mesh_version)
    cdir = campaign_dir(root)
    if _exists(cdir, FREEZE_FILENAME):
        raise Refused("freeze.json already exists; a freeze is written once and never replaced")
    if _exists(cdir, MANIFEST_NAME):
        raise Refused("a campaign manifest already exists; it anchors an earlier freeze (A18.2)")
    if _qualification_started(root):
        raise Refused(
            "the qualification root data/qualification/m14 already holds an entry; a freeze"
            " precedes every qualification (N-7)"
        )
    head = _clean_head(root, runner)
    _design_is_revised(root, head, runner)
    surface = committed_surface(root, head, runner)
    try:
        lock = read_regular_file(root / "config", Path(IMAGE_LOCK_PATH).name, limit=MAX_LOCK_BYTES)
        parse_image_lock(lock)
    except FreezeError:
        raise Integrity(f"the committed {IMAGE_LOCK_PATH} is unreadable or invalid") from None
    proof = _retained_proof(cdir)
    if proof is not None and dict(proof.provider) != provider:
        raise Refused("the provider identity is not the retained capacity proof's (A19.7)")
    try:
        raw = build_freeze(
            campaign_commit=head,
            provider_identity=provider["identity"],
            surface=surface,
            image_lock=lock,
            platform=platform,
        )
    except FreezeError as exc:
        raise Integrity(f"the freeze inputs are inconsistent: {exc}") from None
    if _clean_head(root, runner) != head:
        raise Refused("HEAD moved while the freeze was built")
    write_once(cdir, FREEZE_FILENAME, raw, create=True, root=root)
    read = read_freeze(cdir)
    if read.raw != raw:  # pragma: no cover - written once, then read back
        raise Integrity("freeze.json does not read back as written")
    parse_freeze(read.raw)
    return read.sha256


# --- check ---------------------------------------------------------------------------------------


def check(repo_root: Path, *, now: datetime) -> tuple[int, list[str]]:
    """Offline validation of the present artifacts: (exit code, report lines)."""
    root = Path(repo_root)
    cdir = campaign_dir(root)
    lines, missing = [], []
    try:
        lock_raw = read_regular_file(
            root / "config", Path(IMAGE_LOCK_PATH).name, limit=MAX_LOCK_BYTES
        )
        lock = parse_image_lock(lock_raw)
        lines.append(f"image lock: valid, sha256 {hashlib.sha256(lock_raw).hexdigest()}")
    except FileMissing:
        lock_raw, lock = None, None
        missing.append(IMAGE_LOCK_PATH)
    except FreezeError:
        return INTEGRITY, [f"{IMAGE_LOCK_PATH} is unreadable or invalid"]
    try:
        freeze = _retained_freeze(cdir)
    except Integrity as exc:
        return INTEGRITY, [str(exc)]
    if freeze is None:
        missing.append(FREEZE_FILENAME)
    else:
        lines.append(f"freeze: valid, sha256 {read_freeze(cdir).sha256}")
        if lock is None:  # N-7 (a): a freeze names a lock that is gone
            return INTEGRITY, lines + [f"a freeze exists but {IMAGE_LOCK_PATH} is missing"]
        form = reader_form_problems(dict(freeze.platform))
        if form:  # MF-1: admission would refuse every attempt on the platform condition
            return INTEGRITY, lines + form
    try:
        proof = _retained_proof(cdir)
    except Integrity as exc:
        return INTEGRITY, [str(exc)]
    if proof is None:
        missing.append(CAPACITY_FILENAME)
    else:
        lines.append(f"capacity proof: valid, sha256 {proof.sha256}")
    problems = []
    if freeze is not None and lock is not None:
        if dict(freeze.images) != lock:
            problems.append("the freeze's images are not the image lock's")
        if freeze.surface.get(IMAGE_LOCK_PATH) != hashlib.sha256(lock_raw).hexdigest():
            problems.append("the freeze's image-lock hash is not the lock's bytes")
    if proof is not None:
        if not capacity_sufficient(proof.capacity_usd):
            problems.append("the capacity proof is below the frozen $60.00")
        if proof.established_at > now.astimezone(UTC):
            problems.append("the capacity proof is future-dated")
        if freeze is not None and dict(proof.provider) != dict(freeze.provider):
            problems.append("the capacity proof names another provider identity than the freeze")
    if problems:
        return INTEGRITY, lines + problems
    if missing:
        return OPERATOR, lines + [f"not yet present: {', '.join(missing)}"]
    return OK, lines + ["every final-freeze artifact is present and consistent"]


# --- the command line ----------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m safeops.experiment.campaign.execution.final_freeze",
        description="Final-freeze tooling (0047 A19.8). First run at the final-freeze stage.",
    )
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("image-lock", help="write config/campaign-images.json from .safeops/images.json")
    cap = sub.add_parser("capacity-proof", help="record the owner's >= $60 capacity proof once")
    cap.add_argument("--provider-identity", required=True)
    cap.add_argument("--capacity-usd", required=True)
    fr = sub.add_parser("freeze", help="write data/campaign/m14/freeze.json from a clean HEAD")
    fr.add_argument("--provider-identity", required=True)
    fr.add_argument("--kubernetes-version", required=True)
    fr.add_argument("--kind-version", required=True)
    fr.add_argument("--chaos-mesh-version", required=True)
    sub.add_parser("check", help="validate the present final-freeze artifacts offline")
    return p


def _default_root() -> Path:
    from safeops.cluster import REPO_ROOT

    return REPO_ROOT


def main(
    argv: Sequence[str] | None = None,
    *,
    repo_root: Path | None = None,
    runner: Runner = subprocess.run,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return USAGE if exc.code else OK
    root = Path(repo_root) if repo_root is not None else _default_root()
    try:
        if args.command == "check":
            code, lines = check(root, now=clock())
            for line in lines:
                print(line)
            return code
        if args.command == "image-lock":
            digest = write_image_lock(root)
            print(
                f"wrote {IMAGE_LOCK_PATH} (sha256 {digest}); commit it; the classifier runs on it"
            )
        elif args.command == "capacity-proof":
            digest = write_capacity_proof(
                root,
                provider_identity=args.provider_identity,
                capacity_usd=args.capacity_usd,
                now=clock(),
            )
            print(f"wrote the capacity proof (sha256 {digest})")
        else:
            digest = write_freeze(
                root,
                provider_identity=args.provider_identity,
                kubernetes_version=args.kubernetes_version,
                kind_version=args.kind_version,
                chaos_mesh_version=args.chaos_mesh_version,
                runner=runner,
            )
            print(f"wrote freeze.json; freeze_sha256 {digest}")
    except Refused as exc:
        print(f"final-freeze {args.command}: {exc}", file=sys.stderr)
        return exc.code
    return OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
