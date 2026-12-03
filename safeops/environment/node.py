"""Node-level clean-state checks via host-side `docker exec` (decision 0012; 0003 F3).

This is a host-side experiment-harness capability. It operates outside Kubernetes RBAC and
is not performed by the experiment-controller ServiceAccount. It runs only fixed, read-only
inspection scripts that take no caller input, and only against the container proven to be
the SafeOps kind node. If any part of the identity check or the inspection fails, the caller
gets an exception, and verify_clean_state counts that as "not clean" (fail closed).
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable

# Residue signatures (0012). Extend here, with a planted-residue test, for new fault types.
RESIDUE_QDISCS = ("netem", "tbf")
RESIDUE_PROCESSES = ("stress-ng", "memStress")

# Every network namespace on the node: every distinct /proc netns, plus every namespace
# pinned under /var/run/netns, even one with no process left in it (review L3). Then every
# qdisc in each, deduplicated. Fixed text: nothing from the caller is interpolated into it.
#
# Fail closed (decision 0021). A namespace that still exists but can't be inspected prints
# QDISC_ERROR_MARKER, never nothing: tc missing, nsenter refused, or empty tc output (every
# namespace has at least a loopback qdisc). Discovery races stay quiet: a /proc entry that
# vanishes while being listed is skipped, and each namespace's processes are tried oldest
# first, so one transient process can't trip the check. A namespace whose processes are
# all gone has been destroyed (it can't hold residue) and prints QDISC_GONE_MARKER.
QDISC_ERROR_MARKER = "SAFEOPS_QDISC_INSPECTION_ERROR:"
QDISC_GONE_MARKER = "SAFEOPS_QDISC_NAMESPACE_GONE:"
_QDISC_SCRIPT = r"""
ERR='SAFEOPS_QDISC_INSPECTION_ERROR:'
GONE='SAFEOPS_QDISC_NAMESPACE_GONE:'
{
for q in /proc/[0-9]*; do n=$(readlink "$q/ns/net" 2>/dev/null) && echo "$n ${q#/proc/}"; done \
  | sort -k1,1 -k2,2n | awk '{p[$1] = p[$1] " " $2} END {for (n in p) print n p[n]}' \
  | while read -r ns pids; do
      inspected=""; alive=""; last=""
      for pid in $pids; do
        if out=$(nsenter -t "$pid" -n tc qdisc show 2>&1); then
          if [ -n "$out" ]; then printf '%s\n' "$out" | sed "s|^|$ns |"
          else echo "$ERR $ns pid $pid: tc printed no qdiscs"; fi
          inspected=1; break
        fi
        last=$(printf '%s' "$out" | head -1)
        [ -e "/proc/$pid" ] && alive=1
      done
      if [ -z "$inspected" ]; then
        if [ -n "$alive" ]; then echo "$ERR $ns: every process failed: $last"
        else echo "$GONE $ns"; fi
      fi
    done
for f in /var/run/netns/*; do
  [ -e "$f" ] || continue
  if ino=$(stat -L -c %i "$f" 2>&1) && out=$(nsenter --net="$f" tc qdisc show 2>&1); then
    if [ -n "$out" ]; then printf '%s\n' "$out" | sed "s|^|net:[$ino] |"
    else echo "$ERR $f: tc printed no qdiscs"; fi
  elif [ -e "$f" ]; then echo "$ERR $f: $(printf '%s' "$out$ino" | head -1)"
  else echo "$GONE $f"; fi
done
} | sort -u
"""
_PROCESS_SCRIPT = "ps -eo pid=,comm=,args="

# The node's image store (decision 0033 §A3, §14): containerd's k8s.io namespace, the one the
# kubelet uses, listed by reference only. Fixed argv, run without a shell, with nothing from
# the caller in it, and read-only: `images list` never pulls, tags, removes or prunes.
IMAGE_INVENTORY_ARGV = ("ctr", "--namespace", "k8s.io", "images", "list", "--quiet")
# One reference per line: registry/path[:tag][@digest], or a bare content digest.
_IMAGE_LINE = re.compile(r"[a-z0-9][a-z0-9._/:@+-]*", re.ASCII | re.IGNORECASE)
# Bounds on the inventory read (CLAUDE.md rule 12; decision 0036 §4). A kind node holds tens of
# images; anything past these is not a listing this check can trust, so it fails closed.
MAX_INVENTORY_BYTES = 1_000_000
MAX_INVENTORY_LINES = 5_000
_CONTAINER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", re.ASCII)
_CLUSTER_NAME = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", re.ASCII)


class NodeCheckError(Exception):
    """The node couldn't be identified or inspected. Fail closed: treat the node as not clean."""


def parse_qdisc_output(out: str) -> list[str]:
    """Residue from the qdisc script's output. Raises NodeCheckError when the inspection
    itself failed: an error marker anywhere, or no inspected qdisc at all (decision 0021)."""
    errors = [ln for ln in out.splitlines() if ln.startswith(QDISC_ERROR_MARKER)]
    if errors:
        raise NodeCheckError(
            f"qdisc inspection failed for {len(errors)} network namespace(s): {errors[0]}"
        )
    lines = [ln for ln in out.splitlines() if ln.strip() and not ln.startswith(QDISC_GONE_MARKER)]
    if not lines:
        raise NodeCheckError(
            "qdisc inspection returned no qdiscs at all; refusing to call it clean"
        )
    found = []
    for line in lines:
        parts = line.split()
        # "<netns> qdisc <kind> <handle> ..." from the script's prefixing
        if len(parts) >= 3 and parts[1] == "qdisc" and parts[2] in RESIDUE_QDISCS:
            found.append(f"{parts[2]} qdisc in network namespace {parts[0]}: {' '.join(parts[1:])}")
    return found


def normalize_image_ref(ref: str) -> str:
    """An image reference in its full registry form, the form containerd stores (decision 0033
    §A3): a reference without a registry is Docker Hub's, `docker.io/`, and a Docker Hub image
    with one path component is an official image, `docker.io/library/`. Tag and digest are
    kept exactly; an untagged, undigested reference is `:latest`. Already-full references
    (`registry.k8s.io/pause:3.10`, `docker.io/library/x:y`) are unchanged."""
    if not isinstance(ref, str) or not ref or any(ch.isspace() for ch in ref):
        raise NodeCheckError(f"not an image reference: {ref!r}")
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


def parse_image_inventory(out: str) -> frozenset[str]:
    """The node's image references, normalized. Fail closed (decision 0021): an empty listing
    (a kind node always holds its own images) or any line that isn't one reference means the
    inventory couldn't be read, never that the image is absent."""
    if len(out.encode()) > MAX_INVENTORY_BYTES:
        raise NodeCheckError(f"image inventory exceeds {MAX_INVENTORY_BYTES} bytes")
    lines = out.splitlines()
    if len(lines) > MAX_INVENTORY_LINES:
        raise NodeCheckError(f"image inventory exceeds {MAX_INVENTORY_LINES} lines")
    if not any(ln.strip() for ln in lines):
        raise NodeCheckError(
            "image inventory returned no images at all; refusing to call it absent"
        )
    refs = set()
    for line in lines:
        ref = line.strip()
        if not ref:
            continue
        if not _IMAGE_LINE.fullmatch(ref):
            raise NodeCheckError(f"image inventory line is not an image reference: {ref[:120]!r}")
        refs.add(ref if ref.startswith("sha256:") else normalize_image_ref(ref))
    return frozenset(refs)


Runner = Callable[..., subprocess.CompletedProcess]


def kind_node_containers(cluster_name: str, runner: Runner = subprocess.run) -> tuple[str, ...]:
    """Every container kind labels as a node of `cluster_name`, running or stopped (a stopped
    node still holds its image store), read host-side from Docker. It is the live cluster's
    real topology, never the repository's kind config (decision 0036 §2). Fixed argv, no shell;
    a failure, an empty answer or an unreadable name fails closed."""
    from safeops.kind_identity import CLUSTER_LABEL

    if not isinstance(cluster_name, str) or not _CLUSTER_NAME.fullmatch(cluster_name):
        raise NodeCheckError(f"not a kind cluster name: {cluster_name!r}")
    argv = [
        "docker",
        "ps",
        "--all",
        "--filter",
        f"label={CLUSTER_LABEL}={cluster_name}",
        "--format",
        "{{.Names}}",
    ]
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise NodeCheckError(f"docker ps failed: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        raise NodeCheckError(f"docker ps failed: {err[-1] if err else proc.returncode}")
    names = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip()]
    if not names:
        raise NodeCheckError(f"no kind node container is labelled for cluster {cluster_name!r}")
    bad = [n for n in names if not _CONTAINER_NAME.fullmatch(n)]
    if bad or len(names) > 100:
        raise NodeCheckError(f"unreadable kind node container list: {names[:5]!r}")
    return tuple(sorted(names))


class NodeInspector:
    def __init__(
        self, cfg, runner: Runner = subprocess.run, expected_api_server: str | None = None
    ):
        """`expected_api_server` is the harness kubeconfig's API server URL; the node must be
        the container Docker publishes it from."""
        self.cfg = cfg
        self.node = f"{cfg.cluster_name}-control-plane"
        self._run = runner
        self._expected_api_server = expected_api_server
        self._verified = False

    def _docker(self, *args: str, timeout: float = 60) -> str:
        try:
            proc = self._run(
                ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise NodeCheckError(f"docker {args[0]} failed: {type(exc).__name__}") from exc
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            raise NodeCheckError(f"docker {args[0]} failed: {err[-1] if err else proc.returncode}")
        return proc.stdout

    def verify_identity(self) -> None:
        """Node name, kind labels, and the published API port must all match (0012).

        The label check is the shared primitive teardown uses too (decision 0021). On top of
        it, inspection also requires the harness API server, which teardown deliberately
        does not: a node is inspected only if it's the cluster the harness talks to.
        """
        if self._verified:
            return
        from safeops.kind_identity import KindIdentityError, verify_control_plane

        try:
            verify_control_plane(self.cfg.cluster_name, self._run)
        except KindIdentityError as exc:
            raise NodeCheckError(str(exc)) from exc
        if self._expected_api_server is None:
            raise NodeCheckError("no expected API server to match the node against")
        published = {
            f"https://{line.strip()}"
            for line in self._docker("port", self.node, "6443/tcp").splitlines()
            if line.strip().startswith("127.0.0.1:")
        }
        if self._expected_api_server not in published:
            raise NodeCheckError(
                f"node {self.node!r} doesn't publish the harness API server"
                f" {self._expected_api_server}"
            )
        self._verified = True

    def qdisc_residue(self) -> list[str]:
        self.verify_identity()
        out = self._docker("exec", self.node, "sh", "-c", _QDISC_SCRIPT, timeout=120)
        return parse_qdisc_output(out)

    def process_residue(self) -> list[str]:
        self.verify_identity()
        out = self._docker("exec", self.node, "sh", "-c", _PROCESS_SCRIPT)
        found = []
        for line in out.splitlines():
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            pid, comm = parts[0], parts[1]
            args = parts[2] if len(parts) > 2 else ""
            argv0 = args.split()[0].rsplit("/", 1)[-1] if args.split() else ""
            if comm in RESIDUE_PROCESSES or argv0 in RESIDUE_PROCESSES:
                found.append(f"{comm} process on the node (pid {pid}): {args[:120]}")
        return found

    def image_inventory(self) -> frozenset[str]:
        """Every image reference in the node's kubelet image store, normalized (0033 §A3).
        Identity first; a fixed read-only argv, no shell."""
        self.verify_identity()
        return parse_image_inventory(self._docker("exec", self.node, *IMAGE_INVENTORY_ARGV))

    def residue(self) -> list[str]:
        return self.qdisc_residue() + self.process_residue()
