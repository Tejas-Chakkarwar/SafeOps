"""Milestone 11B-2: the host-side node image inventory and the bad-image cache-absence
preflight (decision 0033 §A3), offline with fakes.

The rules, exactly as frozen:
- the two frozen references are normalized to `docker.io/library/...` and matched exactly;
- eligible nodes are the ones `NodeInspector.verify_identity()` proves. A candidate it can't
  prove fails the preflight rather than being skipped, and no candidate fails too;
- PASS only when every frozen reference is absent from every eligible node. One cached
  reference on one node is CACHE_PRESENT; any inspection failure is INSPECTION_UNAVAILABLE;
- the transport is `docker exec` with a fixed, read-only argv. It never uses Kubernetes, never
  pulls, deletes or retags an image, and never chooses another tag.
"""

from __future__ import annotations

import inspect
import subprocess

import pytest

from safeops.cluster import load_cluster_config
from safeops.environment import preflight
from safeops.environment.node import (
    IMAGE_INVENTORY_ARGV,
    NodeCheckError,
    NodeInspector,
    kind_node_containers,
    normalize_image_ref,
    parse_image_inventory,
)
from safeops.environment.preflight import (
    BAD_IMAGE_FROZEN_REFS,
    CACHE_PRESENT,
    INSPECTION_UNAVAILABLE,
    PASS,
    bad_image_cache_preflight,
    cluster_bad_image_preflight,
    eligible_inspectors,
    normalized_frozen_refs,
)

CFG = load_cluster_config()
HEALTHY = frozenset(
    {
        "docker.io/library/safeops-testbed:f94176c42488",
        "docker.io/library/safeops-loadgen:f293f5994357",
        "registry.k8s.io/pause:3.10",
        "docker.io/library/postgres:16-alpine",
    }
)


# --- normalization (0033 §A3) -----------------------------------------------------------------


def test_the_frozen_references_normalize_to_docker_io_library() -> None:
    assert BAD_IMAGE_FROZEN_REFS == ("safeops-testbed:latest", "safeops-testbed:7c41d09e3a58")
    assert normalized_frozen_refs() == (
        "docker.io/library/safeops-testbed:latest",
        "docker.io/library/safeops-testbed:7c41d09e3a58",
    )


@pytest.mark.parametrize(
    "ref, full",
    [
        ("safeops-testbed:latest", "docker.io/library/safeops-testbed:latest"),
        ("library/safeops-testbed:latest", "docker.io/library/safeops-testbed:latest"),
        ("docker.io/safeops-testbed:latest", "docker.io/library/safeops-testbed:latest"),
        ("docker.io/library/safeops-testbed:latest", "docker.io/library/safeops-testbed:latest"),
        ("safeops-testbed", "docker.io/library/safeops-testbed:latest"),
        ("registry.k8s.io/pause:3.10", "registry.k8s.io/pause:3.10"),
        ("localhost:5000/app:v1", "localhost:5000/app:v1"),
        ("someuser/app:v1", "docker.io/someuser/app:v1"),
        ("postgres@sha256:" + "a" * 64, "docker.io/library/postgres@sha256:" + "a" * 64),
    ],
)
def test_normalization_is_dockers_own(ref, full) -> None:
    assert normalize_image_ref(ref) == full
    assert normalize_image_ref(full) == full  # idempotent


@pytest.mark.parametrize("bad", ["", " ", "a b", None, 5])
def test_a_non_reference_is_refused(bad) -> None:
    with pytest.raises(NodeCheckError):
        normalize_image_ref(bad)


# --- the inventory parser ---------------------------------------------------------------------


def test_the_inventory_parses_and_normalizes() -> None:
    out = (
        "docker.io/library/safeops-testbed:f94176c42488\nsha256:"
        + "b" * 64
        + "\nregistry.k8s.io/pause:3.10\n"
    )
    refs = parse_image_inventory(out)
    assert "docker.io/library/safeops-testbed:f94176c42488" in refs
    assert "sha256:" + "b" * 64 in refs and len(refs) == 3


@pytest.mark.parametrize(
    "out",
    [
        "",
        "\n\n",
        "docker.io/library/x:1\nnot a ref with spaces\n",
        "ERROR: ctr: failed\n",
        "été:1\n",
    ],
)
def test_an_empty_or_malformed_inventory_fails_closed(out) -> None:
    with pytest.raises(NodeCheckError):
        parse_image_inventory(out)


# --- the transport ----------------------------------------------------------------------------


def test_the_inventory_command_is_fixed_and_read_only() -> None:
    assert IMAGE_INVENTORY_ARGV == ("ctr", "--namespace", "k8s.io", "images", "list", "--quiet")
    for verb in ("rm", "rmi", "remove", "delete", "pull", "tag", "prune", "import", "export"):
        assert verb not in IMAGE_INVENTORY_ARGV


def test_the_inspector_verifies_identity_then_runs_exactly_the_fixed_argv() -> None:
    calls = []

    def runner(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, "\n".join(sorted(HEALTHY)) + "\n", "")

    node = NodeInspector(CFG, runner=runner, expected_api_server="https://127.0.0.1:1")
    order = []
    node.verify_identity = lambda: order.append("identity")  # proven elsewhere (0012 tests)
    assert node.image_inventory() == HEALTHY
    assert order == ["identity"]
    assert calls == [["docker", "exec", f"{CFG.cluster_name}-control-plane", *IMAGE_INVENTORY_ARGV]]
    assert "sh" not in calls[0] and "-c" not in calls[0]  # no shell: nothing to interpolate into


def test_an_unproven_node_is_never_inspected() -> None:
    calls = []
    node = NodeInspector(
        CFG, runner=lambda argv, **kw: calls.append(argv), expected_api_server=None
    )

    def refuse():
        raise NodeCheckError("node identity not proven")

    node.verify_identity = refuse
    with pytest.raises(NodeCheckError):
        node.image_inventory()
    assert calls == []


def test_a_docker_failure_fails_closed() -> None:
    node = NodeInspector(
        CFG,
        runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "ctr: not found"),
        expected_api_server="https://127.0.0.1:1",
    )
    node.verify_identity = lambda: None
    with pytest.raises(NodeCheckError, match="ctr: not found"):
        node.image_inventory()


# --- the preflight ----------------------------------------------------------------------------


class Node:
    def __init__(self, name, inventory=HEALTHY, identity_error=None, inventory_error=None):
        self.node = name
        self.inventory, self.identity_error, self.inventory_error = (
            inventory,
            identity_error,
            inventory_error,
        )
        self.calls = []

    def verify_identity(self):
        self.calls.append("verify_identity")
        if self.identity_error:
            raise self.identity_error

    def image_inventory(self):
        self.calls.append("image_inventory")
        if self.inventory_error:
            raise self.inventory_error
        return self.inventory


FROZEN_0, FROZEN_1 = normalized_frozen_refs()


def test_one_clean_node_passes() -> None:
    result = bad_image_cache_preflight([Node("safeops-control-plane")])
    assert result.status == PASS and result.passed and result.present == ()


def test_several_clean_nodes_pass() -> None:
    result = bad_image_cache_preflight([Node("a"), Node("b"), Node("c")])
    assert result.status == PASS and result.nodes == ("a", "b", "c")


@pytest.mark.parametrize("ref", [FROZEN_0, FROZEN_1])
def test_one_frozen_reference_on_one_node_fails(ref) -> None:
    nodes = [Node("a"), Node("b", HEALTHY | {ref}), Node("c")]
    result = bad_image_cache_preflight(nodes)
    assert result.status == CACHE_PRESENT and result.present == (("b", ref),)
    assert "never delete the image or choose another tag" in result.detail


def test_a_frozen_reference_on_every_node_is_reported_on_each() -> None:
    nodes = [Node("a", HEALTHY | {FROZEN_0}), Node("b", HEALTHY | {FROZEN_0, FROZEN_1})]
    result = bad_image_cache_preflight(nodes)
    assert result.status == CACHE_PRESENT
    assert result.present == (("a", FROZEN_0), ("b", FROZEN_0), ("b", FROZEN_1))


def test_every_node_is_checked_even_after_a_clean_one() -> None:
    """All eligible nodes must be clean: one clean node is never enough."""
    nodes = [Node("a"), Node("b", HEALTHY | {FROZEN_1})]
    assert bad_image_cache_preflight(nodes).status == CACHE_PRESENT
    assert all("image_inventory" in n.calls for n in nodes)


@pytest.mark.parametrize(
    "image",
    [
        "docker.io/library/safeops-testbed:f94176c42488",  # the running testbed
        "docker.io/library/safeops-testbed:7c41d09e3a5",  # one hex short
        "docker.io/library/safeops-testbed:latest-1",
        "docker.io/other/safeops-testbed:latest",  # another repository's latest
        "docker.io/library/safeops-loadgen:latest",
        "registry.k8s.io/safeops-testbed:latest",  # another registry
    ],
)
def test_only_the_exact_normalized_reference_counts(image) -> None:
    assert bad_image_cache_preflight([Node("a", HEALTHY | {image})]).status == PASS


def test_a_short_form_in_the_inventory_still_matches() -> None:
    """The inventory is normalized by the parser: a short spelling can't hide a cached image."""
    refs = parse_image_inventory("safeops-testbed:latest\nregistry.k8s.io/pause:3.10\n")
    assert bad_image_cache_preflight([Node("a", refs)]).status == CACHE_PRESENT


@pytest.mark.parametrize(
    "bad_node",
    [
        Node("b", identity_error=NodeCheckError("node b doesn't publish the harness API server")),
        Node("b", inventory_error=NodeCheckError("docker exec failed: 1")),
        Node("b", inventory_error=NodeCheckError("image inventory line is not an image reference")),
        Node("b", inventory=frozenset()),
        Node("b", inventory=None),
        Node("b", inventory=["docker.io/library/x:1"]),
    ],
    ids=["identity", "docker", "malformed", "empty", "none", "not-a-frozenset"],
)
def test_one_node_that_cant_be_inspected_fails_everything(bad_node) -> None:
    result = bad_image_cache_preflight([Node("a"), bad_node, Node("c")])
    assert result.status == INSPECTION_UNAVAILABLE and not result.passed
    assert "node b" in result.detail


def test_an_identity_failure_is_never_skipped_as_ineligible() -> None:
    bad = Node("b", identity_error=NodeCheckError("labels don't match"))
    assert bad_image_cache_preflight([bad]).status == INSPECTION_UNAVAILABLE
    assert bad.calls == ["verify_identity"]  # its cache was never read, so never "absent"


def test_no_eligible_node_fails_closed() -> None:
    result = bad_image_cache_preflight([])
    assert result.status == INSPECTION_UNAVAILABLE and result.nodes == ()


# --- eligibility from the live cluster's node containers (decision 0036 §2) ---------------


def _docker_ps(names: str, rc: int = 0, err: str = ""):
    calls = []

    def runner(argv, **kw):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, rc, names, err)

    return runner, calls


def test_the_live_cluster_is_the_one_control_plane_node() -> None:
    runner, calls = _docker_ps(f"{CFG.cluster_name}-control-plane\n")
    (node,) = eligible_inspectors(CFG, "https://127.0.0.1:1", runner)
    assert isinstance(node, NodeInspector) and node.node == f"{CFG.cluster_name}-control-plane"
    assert calls == [
        [
            "docker",
            "ps",
            "--all",
            "--filter",
            f"label=io.x-k8s.kind.cluster={CFG.cluster_name}",
            "--format",
            "{{.Names}}",
        ]
    ]


@pytest.mark.parametrize(
    "names",
    [
        "safeops-control-plane\nsafeops-worker\n",  # a live worker the config may not declare
        "safeops-worker\n",
        "safeops-control-plane2\n",
        "",
        "\n\n",
        "safeops-control-plane\nbad name with spaces\n",
    ],
    ids=["extra-worker", "worker-only", "renamed", "none", "blank", "unreadable"],
)
def test_a_live_node_without_an_identity_check_makes_the_preflight_unavailable(names) -> None:
    runner, _ = _docker_ps(names)
    with pytest.raises(NodeCheckError):
        eligible_inspectors(CFG, "https://127.0.0.1:1", runner)
    assert (
        cluster_bad_image_preflight(CFG, "https://127.0.0.1:1", runner).status
        == INSPECTION_UNAVAILABLE
    )


def test_a_docker_failure_listing_nodes_fails_closed() -> None:
    runner, _ = _docker_ps("", rc=1, err="Cannot connect to the Docker daemon")
    result = cluster_bad_image_preflight(CFG, "https://127.0.0.1:1", runner)
    assert result.status == INSPECTION_UNAVAILABLE and "docker ps failed" in result.detail


def test_a_live_worker_is_refused_whatever_the_kind_config_says() -> None:
    """The repository's kind config declares one node; a live cluster with a worker still
    fails, because eligibility comes from the containers, not the config."""
    runner, _ = _docker_ps(f"{CFG.cluster_name}-control-plane\n{CFG.cluster_name}-worker\n")
    with pytest.raises(NodeCheckError, match="can't be proven eligible"):
        eligible_inspectors(CFG, "https://127.0.0.1:1", runner)


@pytest.mark.parametrize("name", ["", "Safe Ops", "a;rm -rf /", "-x", None])
def test_a_bad_cluster_name_never_reaches_docker(name) -> None:
    runner, calls = _docker_ps("x\n")
    with pytest.raises(NodeCheckError):
        kind_node_containers(name, runner)
    assert calls == []


# --- no Kubernetes, no mutation ---------------------------------------------------------------


def test_the_preflight_uses_no_kubernetes_api() -> None:
    """No Kubernetes client is imported or named: the node inspection is host-side only."""
    import ast

    for module in (preflight, __import__("safeops.environment.node", fromlist=["x"])):
        tree = ast.parse(inspect.getsource(module))
        imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        assert "safeops.cluster" not in imported and "kubernetes" not in imported, imported
        assert "kubectl" not in inspect.getsource(module).lower()


def test_the_preflight_never_deletes_pulls_or_retags() -> None:
    source = inspect.getsource(preflight) + inspect.getsource(NodeInspector.image_inventory)
    for word in ('"rmi"', '"rm"', '"pull"', '"tag"', '"prune"', "delete(", "remove("):
        assert word not in source, word


def test_an_oversized_inventory_fails_closed() -> None:
    from safeops.environment.node import MAX_INVENTORY_BYTES, MAX_INVENTORY_LINES

    many = "\n".join(f"docker.io/library/x:{i}" for i in range(MAX_INVENTORY_LINES + 1))
    with pytest.raises(NodeCheckError, match="lines"):
        parse_image_inventory(many)
    huge = "docker.io/library/" + "a" * (MAX_INVENTORY_BYTES + 1) + ":1\n"
    with pytest.raises(NodeCheckError, match="bytes"):
        parse_image_inventory(huge)
    parse_image_inventory("\n".join(f"docker.io/library/x:{i}" for i in range(MAX_INVENTORY_LINES)))
