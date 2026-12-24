"""M14B-3b-2b-1: `safeops campaign open` through the production path (the B3b-1 handover's N-4(b)
and NB-2; decision 0047 A19.1, §9, §19; B3a's owner ruling for Repair 1).

Every case runs the real CLI over the real production graph against a disposable git repository
(ProdWorld): the real B3b-1 `observe_checkout` reads it, the real `opening.open_campaign` decides,
the real `require_qualification_success` reads the qualification built only through B3a's own
recording operations. Only the cluster-instance reader (Docker) is replaced. A refusal must leave
no campaign manifest (so no campaign_opened, reservation, attempt_started, attempt, denominator or
progression) and must not touch retained evidence. Offline: no provider, no cluster."""

from __future__ import annotations

import json

import pytest
from m14b3b2b1_fakes import ProdWorld, git, invoke

from safeops.experiment.campaign import opening as op
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import checkout as co
from safeops.experiment.campaign.execution import production as prod_mod

REFUSED = 12


@pytest.fixture
def world(tmp_path, monkeypatch) -> ProdWorld:
    return ProdWorld(tmp_path, monkeypatch)


@pytest.fixture
def calls(monkeypatch) -> dict:
    """Spies that call straight through to the real functions (nothing is replaced)."""
    seen = {"observe": [], "open": 0, "require": 0}
    real_observe, real_open, real_require = (
        co.observe_checkout,
        op.open_campaign,
        (q.require_qualification_success),
    )

    def observe(repo_root, **kw):
        obs = real_observe(repo_root, **kw)
        seen["observe"].append((repo_root, obs))
        return obs

    def open_(**kw):
        seen["open"] += 1
        return real_open(**kw)

    def require(root, anchor):
        seen["require"] += 1
        return real_require(root, anchor)

    monkeypatch.setattr(prod_mod, "observe_checkout", observe)
    monkeypatch.setattr(prod_mod, "open_campaign", open_)
    monkeypatch.setattr(op, "require_qualification_success", require)
    return seen


def assert_refused(world: ProdWorld, before: dict, result, *words: str) -> None:
    assert result.exit_code == REFUSED, result.output
    assert not world.manifest.exists() and not world.manifest.is_symlink()
    assert world.snapshot() == before  # nothing retained was created or replaced
    for w in words:
        assert w in result.output


def opened_events(world: ProdWorld) -> list[dict]:
    return [e for e in world.events() if e["kind"] == "campaign_opened"]


# --- QO-1 .. QO-10 ---------------------------------------------------------------------------


def test_qo1_valid_checkout_no_qualification_refuses(world, calls) -> None:
    before = world.snapshot()
    r = invoke("campaign", "open")
    assert_refused(world, before, r, "no qualification authority")
    assert calls["open"] == 1 and calls["require"] == 1  # reached through the real authority


def test_qo2_valid_checkout_failed_qualification_refuses(world, calls) -> None:
    world.qualification_failed()
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "no qualification authority")


def test_qo2_valid_checkout_terminated_qualification_refuses(world, calls) -> None:
    world.qualification_terminated()
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "no qualification authority")


def test_qo3_valid_checkout_incomplete_qualification_refuses(world, calls) -> None:
    world.qualification_incomplete()
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "no qualification authority")


def test_qo4_success_with_reconciliation_incomplete_refuses(world, calls) -> None:
    loaded = world.qualification_unreconciled()
    assert loaded.state.succeeded_attempt is not None  # a successful-looking qualification
    assert loaded.state.closed is None  # B3a never closes it while UNRECONCILED
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "no qualification authority")


def test_qo5_contradictory_qualification_evidence_refuses(world, calls) -> None:
    """ADVERSE INTEGRITY FIXTURE (not a reachable history): a closed successful qualification
    whose manifest gains a hand-appended event that contradicts it."""
    world.qualification_success()
    path = q.qualification_dir(world.root, world.anchor) / q.MANIFEST_NAME
    lines = path.read_bytes().splitlines()
    forged = json.loads(lines[-1])
    forged["seq"] = len(lines)
    path.write_bytes(path.read_bytes() + json.dumps(forged).encode() + b"\n")
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"))


def test_qo6_reconciled_success_under_another_freeze_refuses(world, calls) -> None:
    """A reconciled, closed success tied to a different freeze anchor is no authority for this
    freeze (A19.1: the campaign binds to the qualification directory equal to its anchor)."""
    world.qualification_success()
    world.write_freeze(
        world.freeze_bytes(
            platform={**json.loads(world.freeze_raw)["platform"], "kind_version": "v0.0.1"}
        )
    )
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "no qualification authority")


def test_qo7_valid_qualification_and_checkout_opens_through_the_real_path(world, calls) -> None:
    world.qualification_success()
    r = invoke("campaign", "open")
    assert r.exit_code == 0, r.output
    (opened,) = opened_events(world)
    assert opened["campaign_commit"] == world.head
    assert opened["cluster_instance"] == world.instance
    assert opened["freeze_sha256"] == world.anchor
    # the actual production checkout observation of this repository, taken at open time
    (root, obs) = calls["observe"][-1]
    assert root == world.repo and obs.head_commit == world.head and obs.tree_clean is True
    assert calls["open"] == 1 and calls["require"] == 1 and world.instance_reads == 1
    kinds = [e["kind"] for e in world.events()]
    assert kinds == ["campaign_opened"]  # no reservation, attempt or anything else


def test_qo8_valid_qualification_dirty_tracked_checkout_refuses(world, calls) -> None:
    world.qualification_success()
    (world.repo / "config" / "topology.yaml").write_text("changed\n")
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "tree_not_clean")


def test_qo8_valid_qualification_untracked_file_refuses(world, calls) -> None:
    world.qualification_success()
    (world.repo / "stray.txt").write_text("untracked\n")
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "tree_not_clean")


def test_qo8_valid_qualification_unexpected_commit_refuses(world, calls) -> None:
    world.qualification_success()
    (world.repo / "later.txt").write_text("a later commit\n")
    git(world.repo, "add", "later.txt")
    git(world.repo, "commit", "-q", "-m", "later")
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "head_is_not_the_frozen_commit")


def test_qo8_unavailable_checkout_evidence_refuses(world, calls, monkeypatch) -> None:
    """A reader failure (git unavailable) reads as an unreadable HEAD and a dirty tree, which is
    not valid source evidence: opening refuses."""
    world.qualification_success()

    def broken(args, **kw):
        raise OSError("git unavailable")

    real = co.observe_checkout
    monkeypatch.setattr(prod_mod, "observe_checkout", lambda root: real(root, runner=broken))
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "not valid source evidence")


def test_qo9_a_schedule_digest_mismatch_refuses(world, calls) -> None:
    """ADVERSE INTEGRITY FIXTURE: a freeze whose phase-A schedule hash differs from the committed
    safeops-m14-primary-order-v1 hash in its last hex character. Opening refuses it (the freeze is
    invalid); no schedule is regenerated anywhere."""
    world.qualification_success()
    doc = json.loads(world.freeze_raw)
    good = doc["phase_a_schedule_sha256"]
    assert good == "ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc"
    doc["phase_a_schedule_sha256"] = good[:-1] + ("0" if good[-1] != "0" else "1")
    from safeops.experiment.campaign.freeze import canonical_bytes

    (world.campaign / "freeze.json").write_bytes(canonical_bytes(doc))
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "freeze is unreadable or invalid")


def test_qo10_a_repeated_open_writes_nothing(world, calls) -> None:
    world.qualification_success()
    assert invoke("campaign", "open").exit_code == 0
    raw = world.manifest.read_bytes()
    r = invoke("campaign", "open")
    assert r.exit_code == 0 and "already opened identically (nothing written)" in r.output
    assert world.manifest.read_bytes() == raw


def test_qo10_a_conflicting_repeat_open_fails_closed(world, calls) -> None:
    world.qualification_success()
    assert invoke("campaign", "open").exit_code == 0
    raw = world.manifest.read_bytes()
    world.instance = "b" * 64  # the cluster is now another instance
    r = invoke("campaign", "open")
    assert r.exit_code == REFUSED and "a different campaign is already opened here" in r.output
    assert world.manifest.read_bytes() == raw


# --- N-4(b): the observation is live, taken at open time, never supplied -------------------------


def test_the_observation_is_taken_at_open_time_not_cached(world, calls) -> None:
    """A checkout that changes after the production graph is built is seen by the open."""
    world.qualification_success()
    from safeops.experiment.campaign.execution.production import production

    graph = production()
    (world.repo / "stray.txt").write_text("appears after wiring\n")
    with pytest.raises(op.OpeningRefused, match="tree_not_clean"):
        graph.open(at="2027-01-10T00:00:00Z")
    assert not world.manifest.exists()


def test_open_has_no_observation_commit_or_hash_input() -> None:
    import inspect

    from safeops.experiment.campaign.execution.production import Production

    assert list(inspect.signature(Production.open).parameters) == ["self", "at"]
    r = invoke("campaign", "open", "--commit", "1" * 40)
    assert r.exit_code == 2


def test_the_qualification_gate_is_reached_before_the_checkout_is_judged(world, calls) -> None:
    """With an invalid checkout AND no qualification, the refusal names the qualification: the
    authority runs first (B3b-1's frozen order), so a clean checkout alone never opens."""
    (world.repo / "stray.txt").write_text("untracked\n")
    before = world.snapshot()
    assert_refused(world, before, invoke("campaign", "open"), "no qualification authority")


def test_the_legacy_opening_primitive_is_never_reached(world, calls, monkeypatch) -> None:
    """NB-2 on the production path: the legacy freeze.open_campaign is booby-trapped; a valid open
    still succeeds, so it is not on the path."""
    from safeops.experiment.campaign import freeze as fz

    def trap(*a, **k):
        raise AssertionError("freeze.open_campaign reached")

    monkeypatch.setattr(fz, "open_campaign", trap)
    world.qualification_success()
    assert invoke("campaign", "open").exit_code == 0
    assert len(opened_events(world)) == 1
