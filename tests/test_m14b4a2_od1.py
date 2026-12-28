"""M14B-4a-2: the OD-1 admission path (owner ruling OD-1-M: option (a), host-side NodeInspector
observation of the running Chaos Mesh images, failing closed on any ambiguity; option (b) left to
B4b; docs/decisions/0048 §7). Synthetic NodeInspector responses only: no live observation, no real
node, no cluster. The platform section is then judged by B2's unchanged admission."""

from __future__ import annotations

import uuid

import pytest
from m14b2_fakes import IMAGES, NOW, PLATFORM, capacity_proof
from m14b3b2b1_fakes import ProdWorld

from safeops.environment.node import NodeCheckError
from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import production as P

CM = "ghcr.io/chaos-mesh/chaos-mesh"
DAEMON = "ghcr.io/chaos-mesh/chaos-daemon"


def cid(n: int) -> str:
    return f"{n:064x}"


def containers(*rows: tuple[int, str]) -> str:
    lines = ["CONTAINER    IMAGE    RUNTIME"]
    lines += [f"{cid(n)}    {image}    io.containerd.runc.v2" for n, image in rows]
    return "\n".join(lines) + "\n"


def tasks(*rows: tuple[int, str]) -> str:
    lines = ["TASK    PID    STATUS"]
    lines += [f"{cid(n)}    {1000 + n}    {status}" for n, status in rows]
    return "\n".join(lines) + "\n"


HEALTHY_C = containers(
    (1, f"{CM}:v2.8.8"),
    (2, f"{DAEMON}:v2.8.8"),
    (3, "registry.k8s.io/pause:3.10"),
    (4, "docker.io/library/postgres:16-alpine"),
)
HEALTHY_T = tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING"), (4, "RUNNING"))


class Node:
    """A synthetic identity-checked NodeInspector: what `ctr` would print, nothing real."""

    node = "safeops-control-plane"

    def __init__(self, c: str = HEALTHY_C, t: str = HEALTHY_T, *, identity_ok: bool = True):
        self.c, self.t, self.identity_ok = c, t, identity_ok
        self.calls: list = []

    def verify_identity(self) -> None:
        self.calls.append("identity")
        if not self.identity_ok:
            raise NodeCheckError("the node is not the cluster's own")

    def _docker(self, *args: str, timeout: float = 60) -> str:
        self.calls.append(args)
        if args[2:] == P.CTR_CONTAINERS_ARGV:
            return self.c
        if args[2:] == P.CTR_TASKS_ARGV:
            return self.t
        if args[2:] == P.CTR_IMAGES_ARGV:  # the evidence document's images section (A7)
            rows = [
                f"{ref} application/vnd.oci.image.index.v1+json {d} 1 MiB"
                for ref, d in IMAGES.items()
            ]
            return "\n".join(["REF TYPE DIGEST SIZE PLATFORMS LABELS", *rows]) + "\n"
        raise AssertionError(f"unexpected node command {args}")


@pytest.fixture
def world(tmp_path, monkeypatch) -> ProdWorld:
    return ProdWorld(tmp_path, monkeypatch)


def readers(world, monkeypatch, node: Node) -> P.LiveReaders:
    prod = P.production()
    monkeypatch.setattr(prod.readers.environment(), "_nodes", lambda: node)
    monkeypatch.setattr(
        P.LiveReaders, "kubernetes_version", lambda self: PLATFORM["kubernetes_version"]
    )
    monkeypatch.setattr(P.LiveReaders, "kind_version", lambda self: PLATFORM["kind_version"])
    return prod.readers


# --- the observation ----------------------------------------------------------------------------


def test_the_running_chaos_mesh_images_give_the_platform_section(world, monkeypatch) -> None:
    node = Node()
    section = readers(world, monkeypatch, node).platform()
    assert section == PLATFORM
    assert node.calls[0] == "identity"  # identity first, then the two fixed read-only argvs
    assert node.calls[1:] == [
        ("exec", "safeops-control-plane", *P.CTR_CONTAINERS_ARGV),
        ("exec", "safeops-control-plane", *P.CTR_TASKS_ARGV),
    ]
    assert P.CTR_CONTAINERS_ARGV == ("ctr", "--namespace", "k8s.io", "containers", "list")
    assert P.CTR_TASKS_ARGV == ("ctr", "--namespace", "k8s.io", "tasks", "list")


def test_a_tag_without_a_leading_v_is_the_version_itself(world, monkeypatch) -> None:
    node = Node(
        containers((1, f"{CM}:2.8.8"), (2, f"{DAEMON}:2.8.8")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    )
    assert readers(world, monkeypatch, node).platform()["chaos_mesh_version"] == "2.8.8"


def test_an_unknown_chaos_mesh_image_of_the_same_version_is_refused(world, monkeypatch) -> None:
    """Owner ruling PLATFIX-1: under `ghcr.io/chaos-mesh/` only the two components and the chart's
    DNS server may run; another repository fails closed even when its tag is the same version
    (before PLATFIX-1 this extra image was accepted)."""
    c = containers(
        (1, f"{CM}:v2.8.8"),
        (2, f"{DAEMON}:v2.8.8"),
        (5, "ghcr.io/chaos-mesh/chaos-dashboard:v2.8.8"),
    )
    node = Node(c, tasks((1, "RUNNING"), (2, "RUNNING"), (5, "RUNNING")))
    with pytest.raises(P.LiveReadError, match="not a known component"):
        readers(world, monkeypatch, node).platform()


# --- owner ruling PLATFIX-1: the chart's DNS server is not version-bearing ----------------------

COREDNS = "ghcr.io/chaos-mesh/chaos-coredns"

# The three running rows under the prefix at live step 2 (m14-live/s02, 03-ctr-containers.txt and
# 04-ctr-tasks.txt), with their real container ids and pids, plus one other running image.
STEP_2_ROWS = (  # (container id, image reference, pid)
    (
        "11456adad938ea008ec5a1b065b52cbfd02c3b27cbffe5290ff6c726d99aa5d3",
        "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8",
        5378,
    ),
    (
        "1695bbe576a8d0c2921e1e4909839b1a071b42857517decd7b38beaaef302332",
        "registry.k8s.io/pause:3.10",
        4673,
    ),
    (
        "423ed5abc8735057b2aa8b362cbdafc10f0e764a3a2498ef5424a967e44295c0",
        "ghcr.io/chaos-mesh/chaos-coredns:v0.2.8",
        5422,
    ),
    (
        "ce24f287b97315a4af30b5f09382c6234c4aed68249277e3ecbe9003e41997bb",
        "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8",
        5490,
    ),
)
STEP_2_C = "CONTAINER    IMAGE    RUNTIME\n" + "".join(
    f"{i}    {image}    io.containerd.runc.v2\n" for i, image, _ in STEP_2_ROWS
)
STEP_2_T = "TASK    PID    STATUS\n" + "".join(
    f"{i}    {pid}    RUNNING\n" for i, _, pid in STEP_2_ROWS
)


def test_the_live_step_2_shape_gives_the_components_version(world, monkeypatch) -> None:
    """The real cluster: the manager and the daemon at v2.8.8 and the chart's DNS server at
    v0.2.8 give 2.8.8 (before PLATFIX-1 this refused: the images disagreed on their version)."""
    node = Node(STEP_2_C, STEP_2_T)
    assert readers(world, monkeypatch, node).platform()["chaos_mesh_version"] == "2.8.8"


def test_the_version_is_the_components_whatever_the_dns_servers_tag(world, monkeypatch) -> None:
    for dns_tag in ("v0.2.8", "v2.8.8", "v2.9.0", "0.2.8"):  # a non-version tag refuses (C1)
        node = Node(
            containers((1, f"{CM}:v2.9.1"), (2, f"{DAEMON}:v2.9.1"), (3, f"{COREDNS}:{dns_tag}")),
            tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        )
        assert readers(world, monkeypatch, node).platform()["chaos_mesh_version"] == "2.9.1"


def test_without_the_dns_server_the_components_still_give_the_version(world, monkeypatch) -> None:
    node = Node(
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, "registry.k8s.io/pause:3.10")),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
    )
    assert readers(world, monkeypatch, node).platform()["chaos_mesh_version"] == "2.8.8"
    stopped = Node(
        containers(
            (1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}@sha256:{'c' * 64}")
        ),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "STOPPED")),
    )  # a stopped container is not running, whatever its reference
    assert readers(world, monkeypatch, stopped).platform()["chaos_mesh_version"] == "2.8.8"


PLATFIX_REFUSED = {  # (containers, tasks, the reason each must fail with)
    "components disagree beside the dns server": (
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.7"), (3, f"{COREDNS}:v0.2.8")),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        "disagree on their version",
    ),
    "the dns server by digest": (
        containers(
            (1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}@sha256:{'c' * 64}")
        ),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        "named by digest",
    ),
    "the dns server by tag and digest": (
        containers(
            (1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}:v0.2.8@sha256:{'c' * 64}")
        ),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        "named by digest",
    ),
    "an unknown repository under the prefix": (
        containers(
            (1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, "ghcr.io/chaos-mesh/other:v0.2.8")
        ),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        "not a known component",
    ),
    "an unknown repository at the components version": (
        containers(
            (1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, "ghcr.io/chaos-mesh/other:v2.8.8")
        ),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        "not a known component",
    ),
    "a nested repository under a component": (
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}/x:v0.2.8")),
        tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING")),
        "not a known component",
    ),
    "no manager beside the dns server": (
        containers((2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}:v0.2.8")),
        tasks((2, "RUNNING"), (3, "RUNNING")),
        "required Chaos Mesh component is not running",
    ),
    "no daemon beside the dns server": (
        containers((1, f"{CM}:v2.8.8"), (3, f"{COREDNS}:v2.8.8")),
        tasks((1, "RUNNING"), (3, "RUNNING")),
        "required Chaos Mesh component is not running",
    ),
    "the dns server alone": (
        containers((3, f"{COREDNS}:v2.8.8")),
        tasks((3, "RUNNING")),
        "required Chaos Mesh component is not running",
    ),
    "a stopped daemon beside the dns server": (
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}:v0.2.8")),
        tasks((1, "RUNNING"), (2, "STOPPED"), (3, "RUNNING")),
        "required Chaos Mesh component is not running",
    ),
}


@pytest.mark.parametrize("case", sorted(PLATFIX_REFUSED))
def test_platfix_1_refuses_every_other_shape(world, monkeypatch, case) -> None:
    c, t, reason = PLATFIX_REFUSED[case]
    with pytest.raises(P.LiveReadError, match=reason):
        readers(world, monkeypatch, Node(c, t)).platform()


@pytest.mark.parametrize(
    "ref",
    [COREDNS, f"{COREDNS}:", f"{COREDNS}@sha256:{'c' * 64}", f"{COREDNS}:a/b"],
    ids=["untagged", "empty-tag", "digest", "slash-in-tag"],
)
def test_the_dns_server_must_carry_a_tag_and_no_digest(ref) -> None:
    """The reader over references it is given directly (the node listing normalizes an untagged
    reference to `:latest` before the reader sees it, as containerd stores it)."""
    a, b, d = cid(1), cid(2), cid(3)
    images = {a: f"{CM}:v2.8.8", b: f"{DAEMON}:v2.8.8", d: ref}
    running = {a: "RUNNING", b: "RUNNING", d: "RUNNING"}
    with pytest.raises(P.LiveReadError):
        P.running_chaos_mesh_version(images, running)
    assert P.running_chaos_mesh_version({**images, d: f"{COREDNS}:v0.2.8"}, running) == "2.8.8"


def test_the_dns_server_is_the_only_unversioned_repository() -> None:
    assert P.CHAOS_MESH_UNVERSIONED == ("ghcr.io/chaos-mesh/chaos-coredns",)
    assert set(P.CHAOS_MESH_REQUIRED) == {CM, DAEMON}
    assert all(r.startswith(P.CHAOS_MESH_PREFIX) for r in (*P.CHAOS_MESH_UNVERSIONED, CM, DAEMON))


# --- clarification PLATFIX-1-C1: the DNS server's tag must be an explicit version ---------------
# Through the production path: `ctr containers list` and `ctr tasks list` text, the production
# parsers with the production normalization, then the reader, exactly as `LiveReaders.platform`.

RUNNING_3 = tasks((1, "RUNNING"), (2, "RUNNING"), (3, "RUNNING"))
NOT_A_DNS_VERSION = "DNS server's tag is not a version"


def through_the_parsers(listed: str, running: str) -> str:
    from safeops.environment.node import normalize_image_ref

    return P.running_chaos_mesh_version(
        P.parse_ctr_containers(listed, normalize_image_ref), P.parse_ctr_tasks(running)
    )


def test_an_untagged_dns_server_through_the_parsers_is_refused(world, monkeypatch) -> None:
    """The production parser completes an untagged reference to `:latest`; that is not an explicit
    version tag, so the reading fails closed (before C1 it passed as "carrying a tag")."""
    from safeops.environment.node import normalize_image_ref

    listed = containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, COREDNS))
    assert P.parse_ctr_containers(listed, normalize_image_ref)[cid(3)] == f"{COREDNS}:latest"
    with pytest.raises(P.LiveReadError, match=NOT_A_DNS_VERSION):
        through_the_parsers(listed, RUNNING_3)
    with pytest.raises(P.LiveReadError, match=NOT_A_DNS_VERSION):
        readers(world, monkeypatch, Node(listed, RUNNING_3)).platform()


@pytest.mark.parametrize(
    "tag", ["latest", "stable", "v0.2", "v0.2.8.1", "v0.2.8-rc1", "vv0.2.8", "V0.2.8", "v"]
)
def test_a_dns_server_with_a_non_version_tag_through_the_parsers_is_refused(
    world, monkeypatch, tag
) -> None:
    listed = containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}:{tag}"))
    with pytest.raises(P.LiveReadError, match=NOT_A_DNS_VERSION):
        through_the_parsers(listed, RUNNING_3)
    with pytest.raises(P.LiveReadError, match=NOT_A_DNS_VERSION):
        readers(world, monkeypatch, Node(listed, RUNNING_3)).platform()


def test_the_real_dns_server_shape_through_the_parsers_gives_the_components_version() -> None:
    """`chaos-coredns:v0.2.8`, the real node's shape (live step 2), passes; its tag never enters
    the version."""
    assert through_the_parsers(STEP_2_C, STEP_2_T) == "2.8.8"
    for dns in ("v0.2.8", "0.2.8"):
        listed = containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (3, f"{COREDNS}:{dns}"))
        assert through_the_parsers(listed, RUNNING_3) == "2.8.8"


@pytest.mark.parametrize("component", [CM, DAEMON], ids=["chaos-mesh", "chaos-daemon"])
def test_an_untagged_component_through_the_parsers_is_refused(component) -> None:
    other = DAEMON if component == CM else CM
    listed = containers((1, component), (2, f"{other}:v2.8.8"), (3, f"{COREDNS}:v0.2.8"))
    with pytest.raises(P.LiveReadError, match="tag is not a version"):
        through_the_parsers(listed, RUNNING_3)


@pytest.mark.parametrize(
    "image", [COREDNS, CM, DAEMON], ids=["chaos-coredns", "chaos-mesh", "chaos-daemon"]
)
def test_an_empty_tag_through_the_parsers_carries_no_version_tag(image) -> None:
    """An empty tag (`repository:`) reaches the reader as written and counts as no tag (P.3)."""
    from safeops.environment.node import normalize_image_ref

    rows = {COREDNS: f"{COREDNS}:v0.2.8", CM: f"{CM}:v2.8.8", DAEMON: f"{DAEMON}:v2.8.8"}
    rows[image] = f"{image}:"
    listed = containers(*enumerate((rows[CM], rows[DAEMON], rows[COREDNS]), start=1))
    assert f"{image}:" in P.parse_ctr_containers(listed, normalize_image_ref).values()
    with pytest.raises(P.LiveReadError, match="carries no version tag"):
        through_the_parsers(listed, RUNNING_3)


def test_a_stopped_container_of_another_version_is_not_running(world, monkeypatch) -> None:
    c = containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8"), (6, f"{CM}:v2.7.0"))
    node = Node(c, tasks((1, "RUNNING"), (2, "RUNNING"), (6, "STOPPED")))
    assert readers(world, monkeypatch, node).platform()["chaos_mesh_version"] == "2.8.8"


# --- fail closed --------------------------------------------------------------------------------


FAIL_CLOSED = {
    "two versions": Node(
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.7")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    ),
    "no daemon": Node(containers((1, f"{CM}:v2.8.8")), tasks((1, "RUNNING"))),
    "daemon not running": Node(
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8")),
        tasks((1, "RUNNING"), (2, "STOPPED")),
    ),
    "no controller": Node(containers((2, f"{DAEMON}:v2.8.8")), tasks((2, "RUNNING"))),
    "digest reference": Node(
        containers((1, f"{CM}@sha256:{'a' * 64}"), (2, f"{DAEMON}:v2.8.8")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    ),
    "tag and digest": Node(
        containers((1, f"{CM}:v2.8.8@sha256:{'a' * 64}"), (2, f"{DAEMON}:v2.8.8")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    ),
    "untagged": Node(
        containers((1, CM), (2, f"{DAEMON}:v2.8.8")), tasks((1, "RUNNING"), (2, "RUNNING"))
    ),
    "unparsable version": Node(
        containers((1, f"{CM}:latest"), (2, f"{DAEMON}:latest")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    ),
    "running task without a container": Node(
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8")),
        tasks((1, "RUNNING"), (2, "RUNNING"), (9, "RUNNING")),
    ),
    "duplicate container": Node(  # otherwise healthy: only the duplicate is wrong
        containers((1, f"{CM}:v2.8.8"), (1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    ),
    "duplicate task": Node(
        containers((1, f"{CM}:v2.8.8"), (2, f"{DAEMON}:v2.8.8")),
        tasks((1, "RUNNING"), (1, "RUNNING"), (2, "RUNNING")),
    ),
    "no containers header": Node("REF TYPE DIGEST\n", HEALTHY_T),
    "no tasks header": Node(HEALTHY_C, "PID STATUS\n"),
    "empty listing": Node("", ""),
    "malformed container line": Node(HEALTHY_C + "not-an-id\n", HEALTHY_T),
    "malformed task line": Node(HEALTHY_C, HEALTHY_T + f"{cid(7)} notapid RUNNING\n"),
    "listing over its bound": Node(HEALTHY_C + "x" * (P.MAX_CTR_BYTES + 1), HEALTHY_T),
    "identity not verified": Node(identity_ok=False),
}


@pytest.mark.parametrize("case", sorted(FAIL_CLOSED))
def test_any_ambiguity_fails_closed(world, monkeypatch, case) -> None:
    node = FAIL_CLOSED[case]
    node.calls = []
    with pytest.raises(P.LiveReadError):
        readers(world, monkeypatch, node).platform()


def test_a_failed_identity_check_runs_no_node_command(world, monkeypatch) -> None:
    node = Node(identity_ok=False)
    with pytest.raises(P.LiveReadError):
        readers(world, monkeypatch, node).platform()
    assert node.calls == ["identity"]


def test_no_freeze_means_no_live_contact(world, monkeypatch) -> None:
    (world.campaign / "freeze.json").unlink()
    node = Node()
    with pytest.raises(P.LiveReadError):
        readers(world, monkeypatch, node).platform()
    assert node.calls == []


def test_the_version_is_never_taken_from_configuration(world, monkeypatch) -> None:
    """The bound configuration names chart 2.8.8; the node runs 2.9.0, which is reported, and a
    failed observation never falls back to the configuration's value."""
    r = readers(
        world,
        monkeypatch,
        Node(
            containers((1, f"{CM}:v2.9.0"), (2, f"{DAEMON}:v2.9.0")),
            tasks((1, "RUNNING"), (2, "RUNNING")),
        ),
    )
    assert r.cfg.chaos_mesh_version == "2.8.8"
    assert r.platform()["chaos_mesh_version"] == "2.9.0"
    r2 = readers(world, monkeypatch, Node(identity_ok=False))
    with pytest.raises(P.LiveReadError):
        r2.platform()


@pytest.mark.parametrize("which", ["kubernetes_version", "kind_version"])
def test_an_unavailable_kubernetes_or_kind_version_fails_the_section(
    world, monkeypatch, which
) -> None:
    r = readers(world, monkeypatch, Node())

    def unavailable(self):
        raise P.LiveReadError(f"{which} unavailable")

    monkeypatch.setattr(P.LiveReaders, which, unavailable)
    with pytest.raises(P.LiveReadError):
        r.platform()


# --- through the evidence document and B2's unchanged admission ---------------------------------


def _platform_failures(world, doc) -> set:
    decision = ad.evaluate_qualification_admission(
        attempt_id=str(uuid.uuid4()),
        unit=q.QUALIFICATION_UNIT,
        qualification_anchor=world.anchor,
        campaign_dir=world.campaign,
        evidence=doc,
        capacity_proofs=(capacity_proof(),),
        ledger_entries=(),
        now=NOW,
    )
    return {
        (f.check.value, f.reason.value) for f in decision.failures if f.check is ad.Check.PLATFORM
    }


def _evidence(world, monkeypatch, node: Node) -> dict:
    r = readers(world, monkeypatch, node)
    feed = P.CheckoutFeed(world.repo)
    return P.Evidence(r, feed, fresh_source=True)()


def test_an_observed_platform_matching_the_freeze_passes_admissions_platform_check(
    world, monkeypatch
) -> None:
    doc = _evidence(world, monkeypatch, Node())
    assert doc["platform"] == PLATFORM
    assert _platform_failures(world, doc) == set()


def test_an_observed_version_other_than_the_freezes_is_refused(world, monkeypatch) -> None:
    node = Node(
        containers((1, f"{CM}:v2.9.0"), (2, f"{DAEMON}:v2.9.0")),
        tasks((1, "RUNNING"), (2, "RUNNING")),
    )
    doc = _evidence(world, monkeypatch, node)
    assert doc["platform"]["chaos_mesh_version"] == "2.9.0"
    assert _platform_failures(world, doc) == {("platform", "platform_version_mismatch")}


def test_an_ambiguous_observation_leaves_the_section_null_and_admission_refuses(
    world, monkeypatch
) -> None:
    doc = _evidence(world, monkeypatch, FAIL_CLOSED["two versions"])
    assert doc["platform"] is None
    assert _platform_failures(world, doc) == {("platform", "invalid_evidence")}
