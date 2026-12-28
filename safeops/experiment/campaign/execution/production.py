"""Production wiring of the `safeops campaign` command family (decision 0047 A19.9, A11, A19.1,
A19.6, A19.7, §9, §16; the B3b-1 handover's N-4(a), N-4(b), NB-2, N-8; the B3b-2a handover's
BIND-N1, WIRE-N1, RF-N1, PA-N1, QR-N1). M14B-3b-2b-1.

This module builds the reviewed domain services (B3a's QualificationService, B3b-1's opening and
CampaignRebuild, B3b-2a's PhaseACampaign and PreQualificationRefresh) with their live,
non-secret inputs. It adds no authority and no scientific rule: every decision stays the domain
service's, reconstructed from retained evidence on disk.

**Fixed locations, no caller input.** The campaign directory is `data/campaign/m14/` (0047
§7.1), the qualification root `data/qualification/m14/` (A19.1), both under the repository the
package was imported from. No command option, environment variable or configuration field
selects them, a runner, an environment, a run id, a rebuild id, a freeze hash, a qualification
run-id list, a unit or a position.

**Conditions once per process (A11; 0025).** One `ProcessConditions` per command process binds the
cluster configuration, policy, topology condition and adapter provenance once; every service,
verifier, environment and reader here is built from exactly those objects (identity).

**What is never passed (RF-N1, PA-N1).** The test seams `runner_factory`, `worker_environment`,
`new_id`, `checkpoint` and the quarantine `rebuild_id` are never given a value here: production
uses each constructor's own default (the final-path `campaign_runner`, the once-bound worker
environment, uuid4). `tests/test_m14b3b2b1_*.py` pin that.

**The clean-state requirement (WIRE-N1, R2-N1).** The one `Verifier` every Phase-A, quarantine and
refresh verification uses observes `bootstrap_clean` as `env.verify_clean_state().clean` of one
EnvironmentManager built from the once-bound topology and cluster configuration: the very check
B3b-1's `BootstrapRebuildBackend.observe` applies after a campaign rebuild. The same environment is
the rebuild backend's, so both recovery authorities apply equal criteria.

**One checkout observation per admission (N-4(b), N-R3).** `CheckoutFeed` takes exactly one
`observe_checkout()` (the reviewed B3b-1 reader, a live `git` read of this repository) for each
qualification admission and feeds both the family surface and the evidence document's `source`
from it; a Phase-A admission takes its own fresh one. Campaign opening takes one more, at the
moment of opening, and passes it to B3b-1's `opening.open_campaign` (never the legacy
`freeze.open_campaign`, NB-2), which applies `require_qualification_success` first.

**Live readers (N-4(a), A7, A8, 0022 §3).** Every reader is read-only and non-secret: the cluster
instance is the kind control-plane container's full ID, proven equal to SafeOps' own ownership
record (decision 0022); credential validity is the names and lifetimes bootstrap recorded beside
each token (decision 0009; the token itself is never opened); the running images come from
host-side node inspection through the established, identity-checked NodeInspector (A7: no
Kubernetes permission is widened); the Kubernetes and kind versions use the run-provenance probes
(records.py), the Kubernetes one through the RUNTIME `Kubectl`, which always passes `--context`
from config/cluster.yaml. **A7's equivalence of the node's image identity to the lock's digest
identity is a live-preflight proof obligation; nothing here claims it.** N-9 (the M14 repair;
decision 0051): the one configured digest-pinned image (`config/cluster.yaml`'s `postgres_image`,
from the run's bound configuration) has no tag row on the node, so its locked tagged reference is
read from containerd's tag-removed `registry/path@<pinned digest>` row; no other reference has a
fallback (`pick_locked_images`). That listing shape is inferred, not observed: if the live listing
differs, admission refuses. The Chaos Mesh version is observed as the owner's ruling OD-1-M selects
(option (a); docs/decisions/0048 §7): host-side, through the identity-checked NodeInspector, from
the images of the running Chaos Mesh containers on the kind node (`ctr` containers and tasks, fixed
read-only argvs), failing closed on any ambiguity; never from configuration or self-attested
evidence. Owner ruling OD-1-B4b (decision 0050 R-30, C-5) makes option (a) the sole Chaos Mesh
platform reading for M14; option (b) is not adopted. No live observation has been made yet: the
first is checked by hand against the actual host `ctr` output. Failing closed covers a reading that
is refused; it does not cover a wrong acceptance, which only that live check can rule out.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.evidence import (
    CLUSTER_CREDENTIALS,
    EVIDENCE_FORMAT,
    EVIDENCE_VERSION,
    observe_files,
)
from safeops.experiment.campaign.execution.checkout import observe_checkout
from safeops.experiment.campaign.execution.phase_a import (
    MANIFEST_NAME,
    PhaseACampaign,
    bound_worker_environment,
)
from safeops.experiment.campaign.execution.qualify import QualificationService
from safeops.experiment.campaign.execution.quarantine import PreQualificationRefresh, Verifier
from safeops.experiment.campaign.execution.rebuild import (
    BootstrapRebuildBackend,
    CampaignRebuild,
)
from safeops.experiment.campaign.execution.wiring import ProcessConditions
from safeops.experiment.campaign.freeze import (
    FROZEN_CONFIG_PATHS,
    IMAGE_LOCK_PATH,
    FreezeError,
    FreezeUnavailable,
    normalize_reference,
    parse_freeze,
    parse_image_lock,
    read_freeze,
    read_regular_file,
)
from safeops.experiment.campaign.opening import CheckoutObservation, Opened, open_campaign

CAMPAIGN_SUBDIR = ("data", "campaign", "m14")  # 0047 §7.1
QUALIFICATION_SUBDIR = ("data", "qualification", "m14")  # A19.1
CTR_IMAGES_ARGV = ("ctr", "--namespace", "k8s.io", "images", "list")  # read-only, fixed argv
CTR_CONTAINERS_ARGV = ("ctr", "--namespace", "k8s.io", "containers", "list")  # OD-1-M (a)
CTR_TASKS_ARGV = ("ctr", "--namespace", "k8s.io", "tasks", "list")  # OD-1-M (a)
CHAOS_MESH_PREFIX = "ghcr.io/chaos-mesh/"  # the Chaos Mesh images' repository namespace
# The two components that must be running: the daemon and the controller manager.
CHAOS_MESH_REQUIRED = ("ghcr.io/chaos-mesh/chaos-daemon", "ghcr.io/chaos-mesh/chaos-mesh")
# The one other repository allowed under the prefix (owner ruling PLATFIX-1; 0048's PLATFIX-1
# amendment): the pinned chart's DNS server, whose tag is not the Chaos Mesh release version.
CHAOS_MESH_UNVERSIONED = ("ghcr.io/chaos-mesh/chaos-coredns",)
MAX_CTR_BYTES = 1 << 20
MAX_CTR_LINES = 4096
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
_CHAOS_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def _repo_root() -> Path:
    from safeops.cluster import REPO_ROOT

    return REPO_ROOT


class LiveReadError(RuntimeError):
    """A live, non-secret observation could not be made. Never a clean or valid reading."""


@dataclass(frozen=True)
class Locations:
    """The fixed campaign locations under one repository (0047 §7.1, A19.1)."""

    repo_root: Path

    @property
    def campaign_dir(self) -> Path:
        return self.repo_root.joinpath(*CAMPAIGN_SUBDIR)

    @property
    def qualification_root(self) -> Path:
        return self.repo_root.joinpath(*QUALIFICATION_SUBDIR)

    @property
    def manifest_path(self) -> Path:
        return self.campaign_dir / MANIFEST_NAME


def locations() -> Locations:
    """The production locations: the repository this package was imported from. No override."""
    return Locations(_repo_root())


def _utc(epoch: object) -> str:
    if type(epoch) is not int:
        raise LiveReadError("a credential lifetime is not an integer epoch")
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class LiveReaders:
    """The non-secret live readers, over one process's once-bound conditions."""

    def __init__(
        self,
        conditions: ProcessConditions,
        where: Locations,
        *,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.conditions = conditions
        self.where = where
        self._run = runner
        self.clock = clock
        self._env = None

    # --- bound objects ---------------------------------------------------------------------

    @property
    def cfg(self):
        return self.conditions.bound().cluster

    def topology_sha256(self) -> str:
        """SHA-256 of the process-bound config/topology.yaml bytes (64 hex, no prefix)."""
        value = self.conditions.bound().condition.sha256
        return value.removeprefix("sha256:")

    def environment(self):
        """The one campaign-side EnvironmentManager of this process: exactly the once-bound
        topology and cluster configuration objects (as every attempt environment is)."""
        if self._env is None:
            self._env = bound_worker_environment(self.conditions)
        return self._env

    # --- WIRE-N1 ---------------------------------------------------------------------------

    def bootstrap_clean(self) -> bool:
        """The rebuild-recovery clean-state requirement: env.verify_clean_state().clean."""
        return self.environment().verify_clean_state().clean is True

    # --- readers ---------------------------------------------------------------------------

    def instance(self) -> str:
        """The kind control-plane container's full ID, proven equal to the ownership record
        cluster-up wrote right after its own `kind create` (decision 0022)."""
        from safeops.kind_identity import (
            KindIdentityError,
            _read_identity,
            identity_path,
            verify_owned,
        )

        cfg = self.cfg
        try:
            before = _read_identity(identity_path(cfg.state_dir), cfg.cluster_name)
            verify_owned(cfg.state_dir, cfg.cluster_name, self._run)
            after = _read_identity(identity_path(cfg.state_dir), cfg.cluster_name)
        except KindIdentityError as exc:
            raise LiveReadError(f"cluster instance unavailable: {exc}") from None
        if before != after:
            raise LiveReadError("the ownership record changed while it was read")
        return after

    def credentials(self) -> list:
        """Names and lifetimes of the three bootstrap-issued credentials, from the metadata
        bootstrap wrote beside each token (decision 0009). The token files are never opened."""
        cfg = self.cfg
        metas = {
            "executor": cfg.executor_token_meta_path,
            "harness": cfg.harness_token_meta_path,
            "reader": cfg.reader_token_meta_path,
        }
        if tuple(sorted(metas)) != tuple(sorted(CLUSTER_CREDENTIALS)):  # pragma: no cover
            raise LiveReadError("credential names drifted from the admission evidence")
        out = []
        for name in sorted(metas):
            path = Path(metas[name])
            try:
                meta = json.loads(read_regular_file(path.parent, path.name, limit=1 << 16))
            except (FreezeError, ValueError, OSError):
                raise LiveReadError(f"{name} credential metadata is unreadable") from None
            if type(meta) is not dict:
                raise LiveReadError(f"{name} credential metadata is malformed")
            out.append(
                {
                    "name": name,
                    "issued_at": _utc(meta.get("issued_at")),
                    "expires_at": _utc(meta.get("expires_at")),
                }
            )
        return out

    def _frozen_refs(self) -> tuple[str, ...]:
        try:
            freeze = parse_freeze(read_freeze(self.where.campaign_dir).raw)
        except FreezeError:
            raise LiveReadError("the freeze is unreadable, so no locked image is known") from None
        return tuple(sorted(freeze.images))

    def images(self) -> dict:
        """`{reference: digest}` of the freeze's locked references as the node's runtime image
        store holds them (A7's host-side node inspection, identity-checked first; no Kubernetes
        permission involved). A7's equivalence proof is the live preflight's, not this."""
        from safeops.environment.node import NodeCheckError, normalize_image_ref

        refs = self._frozen_refs()
        try:  # N-9: the configured digest-pinned image, from the run's bound configuration
            pins = digest_pinned_locks(self.cfg.postgres_image)
        except ValueError as exc:
            raise LiveReadError(f"the configured digest-pinned image is unusable: {exc}") from None
        node = self.environment()._nodes()
        try:
            node.verify_identity()
            out = node._docker("exec", node.node, *CTR_IMAGES_ARGV)
        except NodeCheckError as exc:
            raise LiveReadError(f"node image inventory unavailable: {exc}") from None
        return pick_locked_images(parse_ctr_images(out, normalize_image_ref), refs, pins)

    def _platform_freeze(self) -> None:
        """No live contact for the platform section without a readable freeze (as `images`):
        admission refuses a campaign without one anyway. The freeze is never its source."""
        try:
            parse_freeze(read_freeze(self.where.campaign_dir).raw)
        except FreezeError:
            raise LiveReadError("the freeze is unreadable, so no platform is observed") from None

    def platform(self) -> dict:
        """The platform section (OD-1-M, option (a); docs/decisions/0048 §7): the Chaos Mesh version
        of the running Chaos Mesh containers, observed host-side through the identity-checked
        NodeInspector (no Kubernetes permission involved), then the kind and Kubernetes versions
        from their established readers. Anything missing, incomplete or ambiguous fails closed;
        the configuration's chart version is never consulted."""
        from safeops.environment.node import normalize_image_ref

        self._platform_freeze()
        try:
            node = self.environment()._nodes()
            node.verify_identity()
            listed = node._docker("exec", node.node, *CTR_CONTAINERS_ARGV)
            running = node._docker("exec", node.node, *CTR_TASKS_ARGV)
        except Exception as exc:  # a failed identity check or unreadable node setup: no reading
            raise LiveReadError(
                f"the running Chaos Mesh images are unavailable ({type(exc).__name__})"
            ) from None
        chaos = running_chaos_mesh_version(
            parse_ctr_containers(listed, normalize_image_ref), parse_ctr_tasks(running)
        )
        return {
            "chaos_mesh_version": chaos,
            "kind_version": self.kind_version(),
            "kubernetes_version": self.kubernetes_version(),
        }

    def kubernetes_version(self) -> str:
        from safeops.cluster import Kubectl, Phase

        try:
            out = Kubectl(self.cfg, Phase.RUNTIME).read("version", "-o", "json")
            value = json.loads(out)["serverVersion"]["gitVersion"]
        except Exception:
            raise LiveReadError("the Kubernetes server version is unavailable") from None
        if type(value) is not str or not value:
            raise LiveReadError("the Kubernetes server version is unavailable")
        return value

    def kind_version(self) -> str:
        try:
            proc = self._run(
                ["kind", "version"], capture_output=True, text=True, timeout=30, check=False
            )
        except (OSError, subprocess.SubprocessError):
            raise LiveReadError("the kind version is unavailable") from None
        parts = (proc.stdout or "").split() if proc.returncode == 0 else []
        if len(parts) < 2:
            raise LiveReadError("the kind version is unavailable")
        return parts[1]

    def verifier(self) -> Verifier:
        """The one campaign Verifier of this process (WIRE-N1)."""
        return Verifier(
            campaign_dir=self.where.campaign_dir,
            repo_root=self.where.repo_root,
            topology_sha256=self.topology_sha256(),
            instance=self.instance,
            images=self.images,
            credentials=self.credentials,
            observed_topology=self.topology_sha256,
            bootstrap_clean=self.bootstrap_clean,
            clock=self.clock,
        )

    def backend(self) -> BootstrapRebuildBackend:
        """B3b-1's production physical backend over the same environment and readers."""
        return BootstrapRebuildBackend(
            environment=self.environment(),
            instance=self.instance,
            images=self.images,
            credentials=self.credentials,
            topology_sha256=self.topology_sha256,
        )


def parse_ctr_images(out: str, normalize: Callable[[str], str]) -> dict[str, str]:
    """`ctr images list` (header, then `REF TYPE DIGEST ...`) as `{normalized ref: digest}`.
    Bounded; anything unreadable fails closed; a reference listed twice with two digests is
    refused."""
    if len(out.encode()) > MAX_CTR_BYTES:
        raise LiveReadError("the node image listing exceeds its bound")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) > MAX_CTR_LINES:
        raise LiveReadError("the node image listing exceeds its bound")
    if not lines or lines[0].split()[:3] != ["REF", "TYPE", "DIGEST"]:
        raise LiveReadError("the node image listing has no REF TYPE DIGEST header")
    found: dict[str, str] = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 3 or _DIGEST.fullmatch(parts[2]) is None:
            raise LiveReadError("a node image listing line is unreadable")
        if parts[0].startswith("sha256:"):
            continue  # a bare content digest names no reference
        try:
            ref = normalize(parts[0])
        except Exception:
            raise LiveReadError("a node image reference is unreadable") from None
        if found.get(ref, parts[2]) != parts[2]:
            raise LiveReadError("a node image reference has two digests")
        found[ref] = parts[2]
    return found


def _bounded_lines(out: str, what: str) -> list[str]:
    if len(out.encode()) > MAX_CTR_BYTES:
        raise LiveReadError(f"the node {what} listing exceeds its bound")
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if len(lines) > MAX_CTR_LINES:
        raise LiveReadError(f"the node {what} listing exceeds its bound")
    return lines


def parse_ctr_containers(out: str, normalize: Callable[[str], str]) -> dict[str, str]:
    """`ctr containers list` (header, then `CONTAINER IMAGE RUNTIME`) as `{container id: image
    reference}`, the reference normalized. Bounded; anything unreadable or listed twice fails
    closed."""
    lines = _bounded_lines(out, "container")
    if not lines or lines[0].split()[:3] != ["CONTAINER", "IMAGE", "RUNTIME"]:
        raise LiveReadError("the node container listing has no CONTAINER IMAGE RUNTIME header")
    found: dict[str, str] = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 3 or _CONTAINER_ID.fullmatch(parts[0]) is None:
            raise LiveReadError("a node container listing line is unreadable")
        if parts[0] in found:
            raise LiveReadError("a node container is listed twice")
        try:
            found[parts[0]] = normalize(parts[1])
        except Exception:
            raise LiveReadError("a node container image reference is unreadable") from None
    return found


def parse_ctr_tasks(out: str) -> dict[str, str]:
    """`ctr tasks list` (header, then `TASK PID STATUS`) as `{container id: status}`. Bounded;
    anything unreadable or listed twice fails closed."""
    lines = _bounded_lines(out, "task")
    if not lines or lines[0].split()[:3] != ["TASK", "PID", "STATUS"]:
        raise LiveReadError("the node task listing has no TASK PID STATUS header")
    found: dict[str, str] = {}
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 3 or _CONTAINER_ID.fullmatch(parts[0]) is None or not parts[1].isdigit():
            raise LiveReadError("a node task listing line is unreadable")
        if parts[0] in found:
            raise LiveReadError("a node task is listed twice")
        found[parts[0]] = parts[2]
    return found


def running_chaos_mesh_version(containers: Mapping[str, str], tasks: Mapping[str, str]) -> str:
    """The one Chaos Mesh version of the running Chaos Mesh containers (OD-1-M (a), as owner ruling
    PLATFIX-1 amends it; docs/decisions/0048 §7 and its PLATFIX-1 amendment). Every running
    `ghcr.io/chaos-mesh/` image must carry a tag and no digest. The version is read only from the
    two required components, the controller manager and the daemon, which must both be running:
    each tag is a version `X.Y.Z` after removing one leading `v`, and the two must be equal. The
    only other repository allowed under the prefix is the chart's DNS server, `chaos-coredns`,
    whose tag must be an explicit version, `X.Y.Z` after removing one leading `v` (clarification
    PLATFIX-1-C1): an untagged reference, which the production parser completes to `:latest`, or
    any other non-version tag fails closed. It is not version-bearing and never enters the version.
    Anything else, another repository under the prefix or a running task without a listed
    container included, fails closed."""
    images = []
    for container, status in tasks.items():
        if status != "RUNNING":
            continue
        if container not in containers:
            raise LiveReadError("a running node task has no listed container")
        if containers[container].startswith(CHAOS_MESH_PREFIX):
            images.append(containers[container])
    versions, repositories = set(), set()
    for ref in images:
        if "@" in ref:
            raise LiveReadError("a running Chaos Mesh image is named by digest, not a version tag")
        repository, sep, tag = ref.rpartition(":")
        if not sep or not tag or "/" in tag or not repository.startswith(CHAOS_MESH_PREFIX):
            raise LiveReadError("a running Chaos Mesh image carries no version tag")
        if repository in CHAOS_MESH_UNVERSIONED and (
            _CHAOS_VERSION.fullmatch(tag[1:] if tag.startswith("v") else tag) is None
        ):
            raise LiveReadError("the running Chaos Mesh DNS server's tag is not a version")
        if repository in CHAOS_MESH_UNVERSIONED:
            continue  # tagged, no digest; not version-bearing (PLATFIX-1)
        if repository not in CHAOS_MESH_REQUIRED:
            raise LiveReadError("a running Chaos Mesh image is not a known component")
        version = tag[1:] if tag.startswith("v") else tag
        if _CHAOS_VERSION.fullmatch(version) is None:
            raise LiveReadError("a running Chaos Mesh image's tag is not a version")
        versions.add(version)
        repositories.add(repository)
    if any(r not in repositories for r in CHAOS_MESH_REQUIRED):
        raise LiveReadError("a required Chaos Mesh component is not running")
    if len(versions) != 1:
        raise LiveReadError("the running Chaos Mesh images disagree on their version")
    return versions.pop()


def _untagged(key: str) -> str:
    """`registry/path` of a normalized tagged reference (its tag removed)."""
    head, slash, last = key.rpartition("/")
    return f"{head}{slash}{last.partition(':')[0]}"


def digest_ref(key: str, digest: str) -> str:
    """The reference containerd stores for an image pulled by tag and digest: the tag removed,
    `registry/path@digest` (N-9; decision 0051)."""
    return f"{_untagged(key)}@{digest}"


def digest_pinned_locks(*pinned: str) -> dict[str, str]:
    """N-9 (decision 0051; the owner's N-9 approval): `{tagged lock key: digest}` of each configured
    digest-pinned pod image, named explicitly by the caller (today config/cluster.yaml's
    `postgres_image` only). A pin without a tag, without a sha256 digest, unreadable, or sharing a
    lock key with another pin raises ValueError (the whole lock, or the admission read, fails)."""
    out: dict[str, str] = {}
    for ref in pinned:
        name, at, digest = ref.partition("@") if type(ref) is str else ("", "", "")
        if not at or _DIGEST.fullmatch(digest) is None:
            raise ValueError("a configured image is not digest-pinned (sha256)")
        try:
            key = normalize_reference(name)
        except FreezeError:
            raise ValueError("a configured digest-pinned image is unreadable") from None
        if ":" not in name.rpartition("/")[2] or "@" in key:
            raise ValueError("a configured digest-pinned image carries no tag")
        if key in out:
            raise ValueError("two configured digest-pinned images share a lock key")
        out[key] = digest
    return out


def pick_locked_images(
    found: Mapping[str, str], refs: tuple[str, ...], pins: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The locked references the node holds; a missing one is simply absent (admission reports
    it, never this). N-9 (decision 0051): a locked reference with no tag row that is a configured
    digest-pinned image (`pins`, from digest_pinned_locks) is read from containerd's tag-removed
    `registry/path@<pinned digest>` row; no other reference has a fallback."""
    out = {}
    for ref in refs:
        if ref in found:
            out[ref] = found[ref]
        elif pins is not None and ref in pins and digest_ref(ref, pins[ref]) in found:
            out[ref] = found[digest_ref(ref, pins[ref])]
    return out


class CheckoutFeed:
    """One `observe_checkout()` per admission, feeding the family surface and the evidence
    document's `source` (N-R3). `fresh()` takes the observation; the feeds read the last one."""

    def __init__(
        self,
        repo_root: Path,
        *,
        observe: Callable[[Path], CheckoutObservation] = observe_checkout,
    ) -> None:
        self.repo_root = Path(repo_root)
        self._observe = observe
        self.current: CheckoutObservation | None = None
        self.taken = 0

    def fresh(self) -> CheckoutObservation:
        self.current = self._observe(self.repo_root)
        self.taken += 1
        return self.current

    def last(self) -> CheckoutObservation:
        return self.current if self.current is not None else self.fresh()


class Evidence:
    """The admission evidence document (M14B-2 format v1) from live, non-secret observations.
    A section that can't be observed is null, which the evaluator refuses (fail-closed); the
    `provider` section is the service's own (A19.7)."""

    def __init__(self, readers: LiveReaders, feed: CheckoutFeed, *, fresh_source: bool) -> None:
        self.readers = readers
        self.feed = feed
        self.fresh_source = fresh_source  # Phase-A: a fresh observation per admission
        self.unavailable: tuple[str, ...] = ()

    def _try(self, name: str, fn: Callable[[], object]) -> object:
        try:
            return fn()
        except LiveReadError:
            self.unavailable = (*self.unavailable, name)
            return None

    def _image_lock(self) -> dict:
        root = self.readers.where.repo_root
        try:
            raw = read_regular_file(root / "config", Path(IMAGE_LOCK_PATH).name, limit=1 << 20)
            return parse_image_lock(raw)
        except (FreezeError, FreezeUnavailable, OSError):
            raise LiveReadError("the campaign image lock is unreadable") from None

    def _surface(self) -> dict:
        try:
            freeze = parse_freeze(read_freeze(self.readers.where.campaign_dir).raw)
        except FreezeError:
            raise LiveReadError("the freeze is unreadable") from None
        return observe_files(self.readers.where.repo_root, tuple(sorted(freeze.surface)))

    def _config(self) -> dict:
        observed = observe_files(self.readers.where.repo_root, FROZEN_CONFIG_PATHS)
        if observed.get("config/topology.yaml") != self.readers.topology_sha256():
            # 0025: a multi-unit process refuses a topology file changed since it was bound.
            raise LiveReadError("config/topology.yaml is not the process-bound topology")
        return observed

    def __call__(self) -> dict:
        self.unavailable = ()
        obs = self.feed.fresh() if self.fresh_source else self.feed.last()
        return {
            "format": EVIDENCE_FORMAT,
            "format_version": EVIDENCE_VERSION,
            "source": obs.source_section(),
            "surface": self._try("surface", self._surface),
            "image_lock": self._try("image_lock", self._image_lock),
            "images": self._try("images", self.readers.images),
            "platform": self._try("platform", self.readers.platform),
            "config": self._try("config", self._config),
            "cluster_credentials": self._try("cluster_credentials", self.readers.credentials),
            "provider": None,  # the service supplies the retained declaration (A19.7)
        }


def family_surface(
    feed: CheckoutFeed, families: Callable[[object], tuple]
) -> Callable[[], q.FamilySurface]:
    """C1-C4 at the current HEAD (A19.1), fed from one fresh checkout observation. `families`
    maps the observed HEAD to each family's M11B-4b state; the command line supplies it (M11C's
    `family_state` over the harness's own store, infrastructure and §20.3 classifier), so the
    campaign package itself never reads M11C qualification state."""

    def surface() -> q.FamilySurface:
        obs = feed.fresh()
        return obs.family_surface(
            evaluated_commit=obs.head_commit, families=families(obs.head_commit)
        )

    return surface


@dataclass
class Production:
    """One command process's production graph (A11: conditions bound once)."""

    where: Locations
    conditions: ProcessConditions
    readers: LiveReaders
    environ: Mapping[str, str]

    def rate_rows(self) -> tuple:
        from safeops.analysis.rate_card import load_rate_cards

        return load_rate_cards()

    def phase_a(self) -> PhaseACampaign:
        """B3b-2a's orchestration with its production defaults (no test seam passed)."""
        feed = CheckoutFeed(self.where.repo_root)
        return PhaseACampaign(
            campaign_dir=self.where.campaign_dir,
            qualification_root=self.where.qualification_root,
            conditions=self.conditions,
            evidence=Evidence(self.readers, feed, fresh_source=True),
            rate_rows=self.rate_rows,
            instance=self.readers.instance,
            verifier=self.readers.verifier(),
            environ=self.environ,
        )

    def rebuild(self, qualification_run_ids: frozenset) -> CampaignRebuild:
        return CampaignRebuild(
            campaign_dir=self.where.campaign_dir,
            repo_root=self.where.repo_root,
            backend=self.readers.backend(),
            topology_sha256=self.readers.topology_sha256(),
            qualification_run_ids=qualification_run_ids,
        )

    def refresh(self) -> PreQualificationRefresh:
        return PreQualificationRefresh(
            campaign_dir=self.where.campaign_dir,
            backend=self.readers.backend(),
            verifier=self.readers.verifier(),
        )

    def qualification(
        self,
        families: Callable[[object], tuple],
        replay_integrity: Callable[[Path, Path, Path], bool],
    ) -> QualificationService:
        """B3a's service with its production defaults (no runner_factory, no new_id)."""
        feed = CheckoutFeed(self.where.repo_root)
        service = QualificationService(
            root=self.where.qualification_root,
            campaign_dir=self.where.campaign_dir,
            conditions=self.conditions,
            surface=family_surface(feed, families),
            evidence=Evidence(self.readers, feed, fresh_source=False),
            replay_integrity=replay_integrity,
            rate_rows=self.rate_rows,
            environ=self.environ,
        )
        qdir = present_qualification_dir(self.where)
        if qdir is not None and (qdir.exists() or qdir.is_symlink()):
            service.qdir = qdir
        return service

    def do_nothing(self):
        """M14B-4a-2's do-nothing orchestration (DN-OD-3) with its production defaults: the same
        readers, verifier and evidence as Phase A, and no test seam passed (RF-N1, PA-N1)."""
        from safeops.experiment.campaign.execution.do_nothing import DoNothingCampaign

        feed = CheckoutFeed(self.where.repo_root)
        return DoNothingCampaign(
            campaign_dir=self.where.campaign_dir,
            qualification_root=self.where.qualification_root,
            conditions=self.conditions,
            evidence=Evidence(self.readers, feed, fresh_source=True),
            rate_rows=self.rate_rows,
            instance=self.readers.instance,
            verifier=self.readers.verifier(),
            environ=self.environ,
        )

    def open(self, *, at: str) -> Opened:
        """B3b-1's opening authority, fed one live checkout observation taken now and the live
        instance reader (N-4(b)). `require_qualification_success` runs inside it, first."""
        observation = observe_checkout(self.where.repo_root)
        return open_campaign(
            manifest_path=self.where.manifest_path,
            campaign_dir=self.where.campaign_dir,
            qualification_root=self.where.qualification_root,
            observation=observation,
            cluster_instance=self.readers.instance(),
            at=at,
        )


def present_qualification_dir(where: Locations) -> Path | None:
    """The qualification directory of the freeze actually present (A19.1: one per anchor), or
    None when no freeze can be read."""
    try:
        anchor = read_freeze(where.campaign_dir).sha256
    except FreezeError:
        return None
    return q.qualification_dir(where.qualification_root, anchor)


def production(environ: Mapping[str, str] = os.environ) -> Production:
    """The production graph. Building it reads nothing and contacts nothing: conditions bind at
    first use, readers observe only when called."""
    where = locations()
    conditions = ProcessConditions()
    return Production(where, conditions, LiveReaders(conditions, where), environ)
