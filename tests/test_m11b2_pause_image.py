"""Milestone 11B-2: the Chaos Mesh pod-failure pause image (decision 0033 §14, §A4), offline.

- The Helm value is `controllerManager.podChaos.podFailure.pauseImage`, on the pinned Chaos
  Mesh 2.8.8.
- The value is the sandbox image the pinned kind node already holds. It comes from the node
  image's /etc/containerd/config.toml, by the config's own layout's explicit key, never a
  compiled-in default.
- It is bound to the node image digest in config/cluster.yaml: a different node image is
  refused until the image is derived again.
- Bootstrap asserts it is on the node, through the host-side node inspection, before Chaos
  Mesh is installed. It is never pulled, and the chart's public default is never a fallback.

The lookup's docker command is checked, never run here (fake runners only).
"""

from __future__ import annotations

import inspect
import subprocess

import pytest
import yaml

from safeops import bootstrap, kind_pause, manifests
from safeops.cluster import (
    CHAOS_DEFAULT_PAUSE_IMAGE,
    CLUSTER_CONFIG_PATH,
    GuardError,
    load_cluster_config,
    parse_cluster_config,
)
from safeops.environment.node import NodeCheckError
from safeops.kind_pause import PauseImageError, derive, lookup_argv, sandbox_image

CFG = load_cluster_config()
NODE_DIGEST = "sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"

# The pinned node image's own config (kindest/node v1.37.0, the digest above), trimmed to the
# parts the lookup reads. Non-secret.
KIND_NODE_CONFIG_V2 = """
# explicitly use v2 config format
version = 2

[plugins."io.containerd.grpc.v1.cri".containerd]
  snapshotter = "overlayfs"
  default_runtime_name = "runc"

[plugins."io.containerd.grpc.v1.cri"]
  # use fixed sandbox image
  sandbox_image = "registry.k8s.io/pause:3.10"
  tolerate_missing_hugepages_controller = true
"""
CONTAINERD_2_CONFIG_V3 = """
version = 3

[plugins."io.containerd.cri.v1.images".pinned_images]
  sandbox = "registry.k8s.io/pause:3.10"
"""
CONTAINERD_V1 = """
[plugins.cri]
  sandbox_image = "registry.k8s.io/pause:3.9"
"""


# --- the explicit key of each containerd layout -----------------------------------------------


def test_the_pinned_node_images_config_is_version_2_and_names_its_sandbox_image() -> None:
    found = sandbox_image(KIND_NODE_CONFIG_V2)
    assert (found.config_version, found.image) == (2, "registry.k8s.io/pause:3.10")
    assert found.key == 'plugins."io.containerd.grpc.v1.cri".sandbox_image'


def test_containerd_2_config_version_3_reads_pinned_images_sandbox() -> None:
    found = sandbox_image(CONTAINERD_2_CONFIG_V3)
    assert (found.config_version, found.image) == (3, "registry.k8s.io/pause:3.10")
    assert found.key == 'plugins."io.containerd.cri.v1.images".pinned_images.sandbox'


def test_config_version_1_or_no_version_reads_plugins_cri() -> None:
    found = sandbox_image(CONTAINERD_V1)
    assert (found.config_version, found.key, found.image) == (
        1,
        "plugins.cri.sandbox_image",
        "registry.k8s.io/pause:3.9",
    )


@pytest.mark.parametrize(
    "text",
    [
        'version = 2\n[plugins."io.containerd.grpc.v1.cri"]\n  other = 1\n',  # v2, no key
        'version = 3\n[plugins."io.containerd.cri.v1.images"]\n  x = 1\n',  # v3, no key
        'version = 3\n[plugins."io.containerd.grpc.v1.cri"]\n  sandbox_image = "a:b"\n',
        'version = 2\n[plugins."io.containerd.cri.v1.images".pinned_images]\n  sandbox = "a:b"\n',
        "version = 2\n",  # nothing at all
    ],
    ids=["v2-missing", "v3-missing", "v3-with-v2-key", "v2-with-v3-key", "empty"],
)
def test_without_the_layouts_own_key_the_lookup_stops(text) -> None:
    """No compiled-in default and no other layout's key: only the config's own key counts."""
    with pytest.raises(PauseImageError, match="never assumed"):
        sandbox_image(text)


@pytest.mark.parametrize(
    "text, match",
    [
        ("version = 4\n", "unsupported"),
        ("version = true\n", "unsupported"),
        ('version = "2"\n', "unsupported"),
        ("version = = 2\n", "not valid TOML"),
        (
            'version = 2\n[plugins."io.containerd.grpc.v1.cri"]\n  sandbox_image = ""\n',
            "not an image",
        ),
        (
            'version = 2\n[plugins."io.containerd.grpc.v1.cri"]\n  sandbox_image = 3\n',
            "not an image",
        ),
        (
            'version = 2\n[plugins."io.containerd.grpc.v1.cri"]\n  sandbox_image = "a b"\n',
            "not an image",
        ),
    ],
)
def test_a_malformed_config_stops(text, match) -> None:
    with pytest.raises(PauseImageError, match=match):
        sandbox_image(text)


def test_the_chart_default_is_never_produced_by_the_lookup() -> None:
    assert CHAOS_DEFAULT_PAUSE_IMAGE == "gcr.io/google-containers/pause:latest"
    for text in (KIND_NODE_CONFIG_V2, CONTAINERD_2_CONFIG_V3):
        assert sandbox_image(text).image != CHAOS_DEFAULT_PAUSE_IMAGE


# --- the lookup is inert ----------------------------------------------------------------------


def test_the_lookup_command_is_inert_offline_and_reads_one_file() -> None:
    argv = lookup_argv(CFG.kind_node_image)
    assert argv == [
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
        CFG.kind_node_image,
        "/etc/containerd/config.toml",
    ]
    forbidden = {"--privileged", "-v", "--volume", "--mount", "--cap-add", "exec", "pull", "-it"}
    assert not forbidden & set(argv)
    assert not [a for a in argv if a.startswith(("--volume=", "--mount=", "-v="))]


class FakeDocker:
    def __init__(self, present: bool = True, config: str = KIND_NODE_CONFIG_V2) -> None:
        self.present, self.config, self.calls = present, config, []

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        assert argv[0] == "docker" and argv[1] in ("image", "run"), argv  # nothing else, ever
        if argv[1] == "image":
            ok = self.present
            return subprocess.CompletedProcess(
                argv,
                0 if ok else 1,
                NODE_DIGEST if ok else "",
                "" if ok else "Error: No such image",
            )
        return subprocess.CompletedProcess(argv, 0, self.config, "")


def test_derive_checks_presence_then_reads_the_config() -> None:
    docker = FakeDocker()
    found = derive(CFG.kind_node_image, runner=docker)
    assert found.image == "registry.k8s.io/pause:3.10"
    assert docker.calls[0] == [
        "docker",
        "image",
        "inspect",
        "--format",
        "{{.Id}}",
        CFG.kind_node_image,
    ]
    assert docker.calls[1] == lookup_argv(CFG.kind_node_image)
    assert len(docker.calls) == 2


def test_a_missing_node_image_stops_and_is_never_pulled() -> None:
    docker = FakeDocker(present=False)
    with pytest.raises(PauseImageError, match="No such image"):
        derive(CFG.kind_node_image, runner=docker)
    assert docker.calls == [
        ["docker", "image", "inspect", "--format", "{{.Id}}", CFG.kind_node_image]
    ]


def test_an_unpinned_node_image_is_refused_before_any_docker_call() -> None:
    docker = FakeDocker()
    with pytest.raises(PauseImageError, match="pinned by sha256 digest"):
        derive("kindest/node:v1.37.0", runner=docker)
    assert docker.calls == []


def test_the_lookup_never_touches_kubernetes_or_a_running_node() -> None:
    source = inspect.getsource(kind_pause)
    for word in ("kubectl", "Kubectl", "safeops.cluster import Kubectl", '"exec"', "NodeInspector"):
        assert word not in source, word


# --- the constant, bound to the node digest ---------------------------------------------------


def test_the_configured_pause_image_is_the_derived_one_for_the_pinned_digest() -> None:
    assert CFG.chaos_pause_image == "registry.k8s.io/pause:3.10"
    assert CFG.kind_node_image.endswith("@" + NODE_DIGEST)
    assert CFG.chaos_pause_image_node_digest == NODE_DIGEST
    assert sandbox_image(KIND_NODE_CONFIG_V2).image == CFG.chaos_pause_image


def _data(**changes) -> dict:
    data = yaml.safe_load(CLUSTER_CONFIG_PATH.read_text())
    data.update(changes)
    return data


def test_a_new_node_image_makes_the_pause_image_stale(tmp_path) -> None:
    other = "kindest/node:v1.38.0@sha256:" + "b" * 64
    with pytest.raises(ValueError, match="derive it again"):
        parse_cluster_config(_data(kind_node_image=other), root=tmp_path)


@pytest.mark.parametrize(
    "changes, match",
    [
        ({"chaos_pause_image_node_digest": "sha256:" + "c" * 64}, "derive it again"),
        ({"chaos_pause_image": CHAOS_DEFAULT_PAUSE_IMAGE}, "not a node-local sandbox image"),
        ({"chaos_pause_image": ""}, "not a node-local sandbox image"),
        ({"chaos_pause_image": "registry.k8s.io/pause 3.10"}, "not a node-local"),
        ({"kind_node_image": "kindest/node:v1.37.0"}, "pinned by sha256 digest"),
    ],
)
def test_the_binding_is_enforced_on_load(changes, match, tmp_path) -> None:
    with pytest.raises(ValueError, match=match):
        parse_cluster_config(_data(**changes), root=tmp_path)


def test_both_keys_are_required(tmp_path) -> None:
    for key in ("chaos_pause_image", "chaos_pause_image_node_digest"):
        data = _data()
        del data[key]
        with pytest.raises(ValueError, match=key):
            parse_cluster_config(data, root=tmp_path)


# --- the Helm value ---------------------------------------------------------------------------


def _rendered_values() -> dict:
    text = (bootstrap.HELM_VALUES / "chaos-mesh-values.yaml").read_text()
    return yaml.safe_load(
        manifests.render(text, manifests.template_values(CFG, manifests.image_refs()))
    )


def test_the_helm_value_path_is_exact_and_carries_the_configured_image() -> None:
    values = _rendered_values()
    assert (
        values["controllerManager"]["podChaos"]["podFailure"]["pauseImage"]
        == "registry.k8s.io/pause:3.10"
    )
    assert CFG.chaos_mesh_version == "2.8.8"


def test_every_other_chaos_mesh_value_is_unchanged() -> None:
    values = _rendered_values()
    assert values == {
        "chaosDaemon": {"runtime": "containerd", "socketPath": "/run/containerd/containerd.sock"},
        "dashboard": {"create": False},
        "controllerManager": {
            "replicaCount": 1,
            "podChaos": {"podFailure": {"pauseImage": "registry.k8s.io/pause:3.10"}},
        },
    }


# --- bootstrap asserts presence before installing ---------------------------------------------


class Inspector:
    def __init__(self, inventory=None, error=None) -> None:
        self.inventory, self.error = inventory, error

    def image_inventory(self):
        if self.error:
            raise self.error
        return self.inventory


def test_present_on_the_node_passes() -> None:
    inv = frozenset(
        {"registry.k8s.io/pause:3.10", "docker.io/library/safeops-testbed:f94176c42488"}
    )
    bootstrap.assert_pause_image_present(CFG, Inspector(inv))


@pytest.mark.parametrize(
    "inspector, match",
    [
        (Inspector(frozenset({"registry.k8s.io/pause:3.9"})), "is not on the kind node"),
        (
            Inspector(frozenset({"gcr.io/google-containers/pause:latest"})),
            "is not on the kind node",
        ),
        (Inspector(error=NodeCheckError("identity mismatch")), "could not be proven present"),
    ],
)
def test_absent_or_unprovable_stops_bootstrap(inspector, match) -> None:
    with pytest.raises(GuardError, match=match):
        bootstrap.assert_pause_image_present(CFG, inspector)


def test_bootstrap_checks_the_pause_image_before_installing_chaos_mesh() -> None:
    source = inspect.getsource(bootstrap.up)
    check = source.index("assert_pause_image_present(cfg)")
    install = source.index('"install"')
    kind_create = source.index('"create",\n            "cluster"')
    assert kind_create < check < install


def test_the_api_server_is_read_by_the_named_context(tmp_path) -> None:
    kc = tmp_path / "kubeconfig"
    kc.write_text(
        yaml.safe_dump(
            {
                "current-context": "minikube",
                "contexts": [
                    {"name": "minikube", "context": {"cluster": "minikube"}},
                    {"name": "kind-safeops", "context": {"cluster": "kind-safeops"}},
                ],
                "clusters": [
                    {"name": "minikube", "cluster": {"server": "https://192.168.49.2:8443"}},
                    {"name": "kind-safeops", "cluster": {"server": "https://127.0.0.1:50000"}},
                ],
            }
        )
    )
    assert bootstrap._api_server(kc, "kind-safeops") == "https://127.0.0.1:50000"


def test_the_pause_image_is_shared_infrastructure_in_the_chaos_mesh_release() -> None:
    """Every family runs on one Chaos Mesh installation that already carries the value
    (0033 §A4); nothing C3-specific installs or changes it."""
    spec = bootstrap._charts(CFG)["chaos-mesh"]
    assert spec["values"].name == "chaos-mesh-values.yaml" and spec["version"] == "2.8.8"
    assert "pauseImage: ${CHAOS_PAUSE_IMAGE}" in spec["values"].read_text()
