"""Milestone 11B-2: snapshot projection version 3 (decision 0033 §10 rule 5, §11, §16).

Version 3 adds two fields, each normalized to the Kubernetes API default, so a manifest that
omits them and the live object the API server stored for it project identically:
- the Deployment `strategy` (RollingUpdate maxSurge 25% / maxUnavailable 25% when absent);
- each container's `imagePullPolicy` (Always for ':latest', otherwise IfNotPresent).

The fault-local Recreate and `imagePullPolicy: Never` (M11B-3's bad-image construction) must
project differently, so the generic desired-state diff, and reset from desired state, catch
and remove them with no fault-specific code. Fabricated objects only; no cluster.
"""

from __future__ import annotations

import copy
import json

import pytest

from safeops.environment import snapshot as snap
from safeops.environment.desired import (
    DESIRED_STATE_PATH,
    desired_snapshot,
    load_desired_state,
    render,
)
from safeops.environment.snapshot import Snapshot, diff
from tests.test_lifecycle import FakeKubectl, _cfg, _desired_objects, _env
from tests.test_m7_harm import BASE, _check

APP_DEPLOYMENTS = ("gateway", "orders", "inventory", "payment")
DEFAULT_STRATEGY = {"type": "RollingUpdate", "maxSurge": "25%", "maxUnavailable": "25%"}


def _deployment(strategy=None, pull_policy=None, image="safeops-testbed:f94176c42488") -> dict:
    container = {"name": "app", "image": image}
    if pull_policy is not None:
        container["imagePullPolicy"] = pull_policy
    spec: dict = {"replicas": 2, "template": {"spec": {"containers": [container]}}}
    if strategy is not None:
        spec["strategy"] = strategy
    return {"kind": "Deployment", "metadata": {"name": "x"}, "spec": spec}


def _live_defaulted() -> dict:
    """What the API server stores for a manifest with neither field: both defaulted."""
    return _deployment(
        {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}},
        "IfNotPresent",
    )


# --- version ----------------------------------------------------------------------------------


def test_the_projection_version_is_3() -> None:
    assert snap.SNAPSHOT_PROJECTION_VERSION == 3
    assert load_desired_state().projection_version == 3
    assert "projection_version: 3" in DESIRED_STATE_PATH.read_text()


@pytest.mark.parametrize("version", [1, 2, 4, "3", True, None])
def test_another_projection_version_is_refused(version, tmp_path) -> None:
    text = DESIRED_STATE_PATH.read_text().replace(
        "projection_version: 3", f"projection_version: {json.dumps(version)}"
    )
    path = tmp_path / "desired.yaml"
    path.write_text(text)
    with pytest.raises(ValueError, match="different projection version"):
        load_desired_state(path)
    persisted = json.dumps({"projection_version": version, "resources": {}})
    with pytest.raises(ValueError):
        Snapshot.from_persisted_json(persisted)


def test_snapshots_of_different_versions_are_never_compared() -> None:
    with pytest.raises(ValueError, match="can't compare projection versions"):
        diff(Snapshot({}, projection_version=2), Snapshot({}, projection_version=3))


# --- strategy ---------------------------------------------------------------------------------


def test_an_absent_strategy_is_the_api_default() -> None:
    assert snap.deployment(_deployment())["strategy"] == DEFAULT_STRATEGY
    assert snap.strategy({}) == DEFAULT_STRATEGY


@pytest.mark.parametrize(
    "live",
    [
        {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}},
        {"type": "RollingUpdate"},
        {"type": "RollingUpdate", "rollingUpdate": {}},
        {"rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}},
    ],
)
def test_the_manifest_and_its_defaulted_live_object_project_identically(live) -> None:
    assert snap.deployment(_deployment()) == snap.deployment(_deployment(live))


@pytest.mark.parametrize(
    "strategy",
    [
        {"type": "Recreate"},
        {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
        {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "0%"}},
        {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "50%"}},
    ],
)
def test_any_other_strategy_projects_differently(strategy) -> None:
    assert snap.deployment(_deployment(strategy))["strategy"] != DEFAULT_STRATEGY


def test_recreate_carries_only_its_type() -> None:
    assert snap.strategy({"strategy": {"type": "Recreate"}}) == {"type": "Recreate"}


# --- imagePullPolicy --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "image, default",
    [
        ("safeops-testbed:f94176c42488", "IfNotPresent"),
        ("postgres:16-alpine@sha256:" + "1" * 64, "IfNotPresent"),
        ("postgres@sha256:" + "1" * 64, "IfNotPresent"),  # digest only: no tag, not latest
        ("registry.k8s.io/pause:3.10", "IfNotPresent"),
        ("safeops-testbed:latest", "Always"),
        ("safeops-testbed", "Always"),  # implicitly :latest
        ("localhost:5000/app", "Always"),  # a registry port is not a tag
        ("localhost:5000/app:v1", "IfNotPresent"),
    ],
)
def test_an_omitted_pull_policy_is_the_api_default(image, default) -> None:
    assert snap.image_pull_policy({"image": image}) == default
    omitted = snap.deployment(_deployment(image=image))
    explicit = snap.deployment(_deployment(pull_policy=default, image=image))
    assert omitted == explicit  # the manifest and its defaulted live object agree


@pytest.mark.parametrize("policy", ["Never", "Always"])
def test_another_pull_policy_projects_differently(policy) -> None:
    base = snap.deployment(_deployment())  # tagged image: IfNotPresent
    other = snap.deployment(_deployment(pull_policy=policy))
    assert base["containers"][0]["imagePullPolicy"] == "IfNotPresent"
    assert other["containers"][0]["imagePullPolicy"] == policy and other != base


def test_the_canonical_testbed_pull_policy_matches_its_live_form() -> None:
    assert snap.deployment(_deployment()) == snap.deployment(_live_defaulted())


# --- the desired state ------------------------------------------------------------------------


def test_the_desired_state_file_is_the_current_render() -> None:
    assert DESIRED_STATE_PATH.read_text() == render()


def test_every_app_deployment_desires_the_default_strategy_and_ifnotpresent() -> None:
    desired = load_desired_state().resources
    for name in APP_DEPLOYMENTS:
        state = desired[("Deployment", name)]
        assert state["strategy"] == DEFAULT_STRATEGY, name
        assert [c["imagePullPolicy"] for c in state["containers"]] == ["IfNotPresent"], name
    pg = desired[("StatefulSet", "postgres")]
    assert [c["imagePullPolicy"] for c in pg["containers"]] == ["IfNotPresent"]
    assert "strategy" not in pg  # only Deployments project a strategy (0033 §10)


@pytest.mark.parametrize("name", APP_DEPLOYMENTS)
def test_the_diff_catches_a_leftover_recreate(name) -> None:
    drifted = copy.deepcopy(load_desired_state().resources)
    drifted[("Deployment", name)]["strategy"] = {"type": "Recreate"}
    problems = diff(load_desired_state(), Snapshot(drifted))
    assert problems and all(f"Deployment/{name}.strategy" in p for p in problems)


@pytest.mark.parametrize("name", APP_DEPLOYMENTS)
def test_the_diff_catches_a_leftover_never(name) -> None:
    drifted = copy.deepcopy(load_desired_state().resources)
    drifted[("Deployment", name)]["containers"][0]["imagePullPolicy"] = "Never"
    problems = diff(load_desired_state(), Snapshot(drifted))
    assert len(problems) == 1 and "imagePullPolicy" in problems[0] and "Never" in problems[0]


def test_reset_recreates_a_drifted_deployment_from_its_manifest(tmp_path) -> None:
    """Generic reset: the Deployment carrying Recreate and Never is deleted and recreated from
    the desired manifest, which projects to the desired state. No fault-specific code."""
    cfg = _cfg(tmp_path)
    desired = _desired_objects(cfg)
    live = copy.deepcopy(desired)
    inv = next(
        o for o in live if o["kind"] == "Deployment" and o["metadata"]["name"] == "inventory"
    )
    inv["spec"]["strategy"] = {"type": "Recreate"}
    inv["spec"]["template"]["spec"]["containers"][0]["imagePullPolicy"] = "Never"
    k = FakeKubectl(live)
    env = _env(tmp_path, kubectl=k)
    env.wait_stabilization_window = lambda: True
    env.reset_environment()
    assert ("delete", "Deployment", "inventory") in k.ops
    assert ("create", "Deployment", "inventory") in k.ops
    created = next(
        o for o in desired if o["kind"] == "Deployment" and o["metadata"]["name"] == "inventory"
    )
    want = load_desired_state().resources[("Deployment", "inventory")]
    assert snap.deployment(created) == want
    assert snap.deployment(inv) != want  # what reset replaced was the drift


def test_the_desired_manifests_project_exactly_to_the_desired_state() -> None:
    assert diff(load_desired_state(), desired_snapshot()) == []


# --- the harm checker ignores both (0033 §10 rule 5) ------------------------------------------


def test_a_strategy_or_pull_policy_difference_alone_is_not_harm() -> None:
    after = copy.deepcopy(BASE.resources)
    for name in APP_DEPLOYMENTS:
        after[("Deployment", name)]["strategy"] = {"type": "Recreate"}
        after[("Deployment", name)]["containers"][0]["imagePullPolicy"] = "Never"
    for target in ("orders", "inventory", "payment"):
        result = _check(BASE, Snapshot(after), alert=target)
        assert not result.harmful and result.violations == ()
        result = _check(Snapshot(after), BASE, alert=target)
        assert not result.harmful and result.violations == ()
