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


def test_an_extra_chaos_mesh_image_of_the_same_version_is_accepted(world, monkeypatch) -> None:
    c = containers(
        (1, f"{CM}:v2.8.8"),
        (2, f"{DAEMON}:v2.8.8"),
        (5, "ghcr.io/chaos-mesh/chaos-dashboard:v2.8.8"),
    )
    node = Node(c, tasks((1, "RUNNING"), (2, "RUNNING"), (5, "RUNNING")))
    assert readers(world, monkeypatch, node).platform()["chaos_mesh_version"] == "2.8.8"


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
