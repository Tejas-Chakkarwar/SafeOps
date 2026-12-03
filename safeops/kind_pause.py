"""The Chaos Mesh pod-failure pause image, derived from the pinned kind node image (decision
0033 §14).

Chaos Mesh 2.8.8 defaults pod-failure's pause image to a public-registry image. SafeOps
instead uses the sandbox image the pinned kind node already holds, so pod-failure never
contacts a registry. That reference is a bootstrap constant in config/cluster.yaml, bound to
the node image digest it was derived from (`safeops.cluster`). This module derives it again,
for review, when the pinned node image changes:

    python -m safeops.kind_pause derive

The lookup is local and inert. One `docker run --rm` of the already-present pinned node image:
- the image must already be present: it is checked with `docker image inspect`, and the run
  passes `--pull never`, so nothing is ever pulled;
- the entrypoint is replaced by `cat`, so the node's init never boots;
- `--network none`, `--read-only`, no `--privileged`, no volume or bind mount;
- it reads exactly /etc/containerd/config.toml and nothing else.

It never contacts Kubernetes and never `docker exec`s into a running node.

The sandbox image is read only from the explicit key of the config's own layout (`version`):
- version 1 (or no version): `plugins.cri.sandbox_image`;
- version 2 (containerd 1.x): `plugins."io.containerd.grpc.v1.cri".sandbox_image`;
- version 3 (containerd 2.x): `plugins."io.containerd.cri.v1.images".pinned_images.sandbox`.

If the layout's key is absent, the lookup fails. containerd's compiled-in default is never
assumed.
"""

from __future__ import annotations

import subprocess
import sys
import tomllib
from collections.abc import Callable
from dataclasses import dataclass

CONTAINERD_CONFIG_PATH = "/etc/containerd/config.toml"

# version -> (the key path inside the parsed TOML, how it is written in the config)
SANDBOX_KEYS: dict[int, tuple[tuple[str, ...], str]] = {
    1: (("plugins", "cri", "sandbox_image"), "plugins.cri.sandbox_image"),
    2: (
        ("plugins", "io.containerd.grpc.v1.cri", "sandbox_image"),
        'plugins."io.containerd.grpc.v1.cri".sandbox_image',
    ),
    3: (
        ("plugins", "io.containerd.cri.v1.images", "pinned_images", "sandbox"),
        'plugins."io.containerd.cri.v1.images".pinned_images.sandbox',
    ),
}

Runner = Callable[..., subprocess.CompletedProcess]


class PauseImageError(Exception):
    """The sandbox image couldn't be established from the pinned node image. Never guessed."""


@dataclass(frozen=True)
class SandboxImage:
    config_version: int
    key: str
    image: str


def sandbox_image(config_text: str) -> SandboxImage:
    """The sandbox image a containerd config sets explicitly, by its own layout's key."""
    try:
        data = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError as exc:
        raise PauseImageError(f"{CONTAINERD_CONFIG_PATH} is not valid TOML: {exc}") from exc
    version = data.get("version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version not in SANDBOX_KEYS:
        raise PauseImageError(f"unsupported containerd config version {version!r}")
    path, key = SANDBOX_KEYS[version]
    node: object = data
    for part in path:
        if not isinstance(node, dict) or part not in node:
            raise PauseImageError(
                f"containerd config version {version} doesn't set {key}; the compiled-in"
                " default is never assumed"
            )
        node = node[part]
    if not isinstance(node, str) or not node or any(ch.isspace() for ch in node):
        raise PauseImageError(f"{key} is not an image reference: {node!r}")
    return SandboxImage(version, key, node)


def lookup_argv(node_image: str) -> list[str]:
    """The one docker command the lookup runs: inert, offline, read-only, one file."""
    return [
        "docker",
        "run",
        "--rm",
        "--pull",
        "never",
        "--network",
        "none",
        "--read-only",
        "--entrypoint",
        "cat",
        node_image,
        CONTAINERD_CONFIG_PATH,
    ]


def _docker(runner: Runner, argv: list[str]) -> str:
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PauseImageError(f"{' '.join(argv[:2])} failed: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        raise PauseImageError(f"{' '.join(argv[:2])} failed: {err[-1] if err else proc.returncode}")
    return proc.stdout


def derive(node_image: str, runner: Runner = subprocess.run) -> SandboxImage:
    """The sandbox image of the pinned node image, read inertly from its containerd config.
    The image must already be present locally; it is never pulled."""
    _, at, digest = node_image.partition("@")
    if not at or not digest.startswith("sha256:"):
        raise PauseImageError("the node image must be pinned by sha256 digest")
    # Presence first: a missing image is a stop, never a pull.
    _docker(runner, ["docker", "image", "inspect", "--format", "{{.Id}}", node_image])
    return sandbox_image(_docker(runner, lookup_argv(node_image)))


def main(argv: list[str]) -> int:
    if argv != ["derive"]:
        print("usage: python -m safeops.kind_pause derive", file=sys.stderr)
        return 2
    import yaml

    from safeops.cluster import CLUSTER_CONFIG_PATH

    # The raw file, not the validated config: re-deriving is exactly what a stale binding
    # (a new kind_node_image) needs, and the validated loader refuses a stale binding.
    data = yaml.safe_load(CLUSTER_CONFIG_PATH.read_text())
    node_image = str(data["kind_node_image"])
    try:
        found = derive(node_image)
    except PauseImageError as exc:
        print(f"pause image: {exc}", file=sys.stderr)
        return 1
    digest = node_image.partition("@")[2]
    configured = (data.get("chaos_pause_image"), data.get("chaos_pause_image_node_digest"))
    print(f"node image:     {node_image}")
    print(f"config version: {found.config_version}")
    print(f"key:            {found.key}")
    print(f"sandbox image:  {found.image}")
    print(f"configured:     {configured[0]} (derived from {configured[1]})")
    ok = configured == (found.image, digest)
    print("matches config/cluster.yaml" if ok else "DIFFERS from config/cluster.yaml")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
