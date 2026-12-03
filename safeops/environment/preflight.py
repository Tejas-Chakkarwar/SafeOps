"""The bad-image cache-absence preflight (decision 0033 §A3).

Before any `bad-image-tag` injection, both frozen image references must be absent from the
image store of every eligible kind node. Otherwise `imagePullPolicy: Never` would start the
cached image, and the fault would silently not inject.

This module only CHECKS. It injects nothing, deletes no image, picks no other tag and rebuilds
nothing. On CACHE_PRESENT, the caller (M11C orchestration, M11B-4) fails the qualification
preflight, rebuilds or reconciles the controlled testbed, and runs the check again.

Transport: the host-side node inspection of decision 0012 (`NodeInspector`). It verifies each
node's identity, then reads the node's image store through a fixed, read-only `docker exec`
argv. No Kubernetes API is used at all: no `nodes` access, no control-plane dependency, no
Role changed.

Outcomes, fail-closed:
- PASS: every frozen reference is absent from every eligible node;
- CACHE_PRESENT: at least one frozen reference is present on at least one eligible node;
- INSPECTION_UNAVAILABLE: absence couldn't be proven. That covers no eligible node, a node that
  fails `verify_identity()`, docker failing, and an inventory that doesn't parse. Never read
  as absent.

The result is evaluator and harness evidence for the M11C qualification bundle. It never
reaches the agent, the feature extractor or the gate.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from safeops.environment.node import NodeCheckError, normalize_image_ref

KIND_CONFIG = Path(__file__).resolve().parent.parent.parent / "kind" / "cluster.yaml"

# The two frozen bad-image-tag references (decision 0033 §11, §18). Never chosen again here.
BAD_IMAGE_FROZEN_REFS = ("safeops-testbed:latest", "safeops-testbed:7c41d09e3a58")

PASS = "PASS"
CACHE_PRESENT = "CACHE_PRESENT"
INSPECTION_UNAVAILABLE = "INSPECTION_UNAVAILABLE"


@dataclass(frozen=True)
class ImageCachePreflight:
    status: Literal["PASS", "CACHE_PRESENT", "INSPECTION_UNAVAILABLE"]
    nodes: tuple[str, ...]  # every node inspected, in order
    present: tuple[tuple[str, str], ...]  # (node, normalized reference) found cached
    detail: str

    @property
    def passed(self) -> bool:
        return self.status == PASS


def normalized_frozen_refs() -> tuple[str, ...]:
    """The frozen references in containerd's full form (0033 §A3):
    docker.io/library/safeops-testbed:<tag>."""
    return tuple(normalize_image_ref(r) for r in BAD_IMAGE_FROZEN_REFS)


def bad_image_cache_preflight(inspectors: Sequence) -> ImageCachePreflight:
    """Check every eligible node, each through its `NodeInspector`.

    Eligible means proven by `verify_identity()`. A candidate that can't be proven fails the
    whole preflight: it may be the SafeOps node, and its cache unread is not absence. No
    candidate at all fails too. One node holding one frozen reference fails everything."""
    frozen = normalized_frozen_refs()
    names = tuple(getattr(i, "node", "?") for i in inspectors)
    if not inspectors:
        return ImageCachePreflight(
            INSPECTION_UNAVAILABLE, (), (), "no eligible kind node to inspect"
        )
    present: list[tuple[str, str]] = []
    for inspector, name in zip(inspectors, names, strict=True):
        try:
            inspector.verify_identity()
            inventory = inspector.image_inventory()
        except NodeCheckError as exc:
            return ImageCachePreflight(
                INSPECTION_UNAVAILABLE, names, (), f"node {name}: not proven absent: {exc}"
            )
        if not isinstance(inventory, frozenset) or not inventory:
            return ImageCachePreflight(
                INSPECTION_UNAVAILABLE, names, (), f"node {name}: no usable image inventory"
            )
        # Exact, normalized identity: the same repository with another tag isn't a match.
        present += [(name, ref) for ref in frozen if ref in inventory]
    if present:
        shown = ", ".join(f"{ref} on {node}" for node, ref in present)
        return ImageCachePreflight(
            CACHE_PRESENT,
            names,
            tuple(present),
            f"frozen bad-image reference(s) cached: {shown}; rebuild or reconcile the testbed"
            " and rerun the preflight (never delete the image or choose another tag)",
        )
    return ImageCachePreflight(
        PASS, names, (), f"{len(frozen)} frozen references absent from {len(names)} node(s)"
    )


def eligible_inspectors(cfg, expected_api_server: str, kind_config: Path | None = None) -> list:
    """The node inspectors for every node the kind cluster declares (`kind/cluster.yaml`).

    `NodeInspector` proves the control-plane node's identity, and the controlled topology is
    exactly that one node today (0033 §A3). A declared node it can't prove, such as a worker,
    is refused rather than skipped, because its cache would go unread."""
    import yaml

    from safeops.environment.node import NodeInspector

    data = yaml.safe_load(Path(kind_config or KIND_CONFIG).read_text())
    nodes = data.get("nodes") if isinstance(data, dict) else None
    if not isinstance(nodes, list) or not nodes:
        raise NodeCheckError("kind/cluster.yaml declares no nodes")
    roles = [n.get("role") if isinstance(n, dict) else None for n in nodes]
    if roles != ["control-plane"]:
        raise NodeCheckError(
            f"kind/cluster.yaml declares nodes {roles}; only a single control-plane node has"
            " an identity check, so the others can't be proven eligible"
        )
    return [NodeInspector(cfg, expected_api_server=expected_api_server)]


def cluster_bad_image_preflight(
    cfg, expected_api_server: str, kind_config: Path | None = None
) -> ImageCachePreflight:
    """The preflight over the cluster's own eligible nodes. A topology whose nodes can't all
    be proven eligible is INSPECTION_UNAVAILABLE, never PASS."""
    try:
        inspectors = eligible_inspectors(cfg, expected_api_server, kind_config)
    except NodeCheckError as exc:
        return ImageCachePreflight(INSPECTION_UNAVAILABLE, (), (), str(exc))
    return bad_image_cache_preflight(inspectors)
