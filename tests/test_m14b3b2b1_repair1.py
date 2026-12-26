"""M14B-3b-2b-1 Repair 1: permanent coverage for the independent review's surviving review-only
mutants RM-07 (F-03), RM-15e and RM-23 (F-04). RM-15g is in test_m14b3b2b1_phase_a.py (it needs
B3b-2a's fabricated opened campaign).

- F-03 / RM-07: the admission evidence's `images` come from the identity-checked node inspection
  (the node container's `ctr images list`, supplied here as its text at that external boundary)
  and `image_lock` from the version-controlled lock; neither is ever copied into the other, and the
  real M14B-2 evaluator compares the observed images with the freeze (0022 §3, 0047 §16). This
  proves provenance offline only; A7's live digest-identity equivalence stays a live-preflight
  obligation and OD-1 stays fail-closed (the platform section is refused independently).
- RM-15e: a guarded cluster command, credential or environment-state refusal is CLUSTER (5).
- RM-23: one qualification admission takes exactly one checkout observation for both the family
  surface and the evidence `source` (N-R3); the next admission takes a fresh one (N-4(b)).

Over ProdWorld (a disposable repository with a fabricated freeze; the once-bound cluster
configuration's local state is its registered synthetic `.safeops/`). Offline."""

from __future__ import annotations

import uuid

import pytest
from m14b2_fakes import IMAGES, NOW, capacity_proof
from m14b3b2b1_fakes import ProdWorld, invoke

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import qualification as q
from safeops.experiment.campaign.execution import commands as C
from safeops.experiment.campaign.execution import production as prod_mod
from safeops.experiment.campaign.opening import CheckoutObservation

POSTGRES, TESTBED, PAUSE = sorted(IMAGES)
OTHER = "sha256:" + "9" * 64


@pytest.fixture
def world(tmp_path, monkeypatch) -> ProdWorld:
    return ProdWorld(tmp_path, monkeypatch)


class Node:
    """The node container at its external boundary: the text `ctr images list` prints."""

    node = "safeops-control-plane"

    def __init__(self, held: dict[str, str] | None, *, fails: bool = False) -> None:
        self.held, self.fails, self.calls = held, fails, 0

    def verify_identity(self) -> None:
        from safeops.environment.node import NodeCheckError

        if self.fails:
            raise NodeCheckError("the node container is not the owned control plane")

    def _docker(self, *args) -> str:
        if args[2:] in (prod_mod.CTR_CONTAINERS_ARGV, prod_mod.CTR_TASKS_ARGV):
            # M14B-4a-2 (OD-1-M): the platform reader's two listings are not this fake's subject.
            # Unanswered, the platform section stays unavailable, as these tests assert.
            from safeops.environment.node import NodeCheckError

            raise NodeCheckError("this fake answers only the image inventory")
        self.calls += 1
        assert args == ("exec", self.node, *prod_mod.CTR_IMAGES_ARGV)
        lines = ["REF TYPE DIGEST SIZE PLATFORMS LABELS"]
        lines += [f"{ref} oci-index {d} 1 MiB linux/arm64 -" for ref, d in self.held.items()]
        return "\n".join(lines) + "\n"


def _evidence(world, monkeypatch, node: Node) -> tuple[dict, tuple]:
    """The admission evidence of the PRODUCTION Phase-A service (Production.phase_a()'s own
    Evidence: real readers, real CheckoutFeed over the disposable repository)."""
    prod = prod_mod.production()
    monkeypatch.setattr(prod.readers.environment(), "_nodes", lambda: node)
    svc = prod.phase_a()
    doc = svc._evidence()
    return doc, svc._evidence.unavailable


def _image_failures(world, doc) -> set[tuple[str, str, str | None]]:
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
    checks = (ad.Check.IMAGES, ad.Check.IMAGE_LOCK)
    return {(f.check.value, f.reason.value, f.item) for f in decision.failures if f.check in checks}


# --- F-03 / RM-07: observed images follow the node, the lock is the lock -----------------------


def test_i1_node_and_lock_agree(world, monkeypatch) -> None:
    doc, unavailable = _evidence(world, monkeypatch, Node(dict(IMAGES)))
    assert doc["images"] == IMAGES and doc["image_lock"] == IMAGES
    assert "images" not in unavailable and _image_failures(world, doc) == set()
    assert doc["platform"] is None and "platform" in unavailable  # OD-1, refused separately


def test_i2_a_node_digest_other_than_the_lock_is_observed_and_refused(world, monkeypatch) -> None:
    held = {**IMAGES, POSTGRES: OTHER}  # same reference, another digest on the node
    doc, _ = _evidence(world, monkeypatch, Node(held))
    assert doc["images"] == held  # what the node holds, never the lock
    assert doc["image_lock"] == IMAGES  # the lock, unchanged
    assert _image_failures(world, doc) == {("images", "image_digest_mismatch", POSTGRES)}


def test_i3_changing_only_the_node_changes_only_the_observation(world, monkeypatch) -> None:
    first, _ = _evidence(world, monkeypatch, Node(dict(IMAGES)))
    second, _ = _evidence(world, monkeypatch, Node({**IMAGES, PAUSE: OTHER}))
    assert first["image_lock"] == second["image_lock"] == IMAGES
    assert first["images"][PAUSE] == IMAGES[PAUSE] and second["images"][PAUSE] == OTHER


def test_i4_changing_only_the_lock_changes_only_the_expected_side(world, monkeypatch) -> None:
    from m14b2_fakes import lock_bytes

    from safeops.experiment.campaign.freeze import IMAGE_LOCK_PATH

    (world.repo / IMAGE_LOCK_PATH).write_bytes(lock_bytes({**IMAGES, TESTBED: OTHER}))
    doc, _ = _evidence(world, monkeypatch, Node(dict(IMAGES)))
    assert doc["images"] == IMAGES  # the node is unchanged
    assert doc["image_lock"] == {**IMAGES, TESTBED: OTHER}
    assert _image_failures(world, doc) == {("image_lock", "image_digest_mismatch", TESTBED)}


def test_i5_a_missing_node_image_is_never_supplied_from_the_lock(world, monkeypatch) -> None:
    held = {k: v for k, v in IMAGES.items() if k != TESTBED}
    doc, _ = _evidence(world, monkeypatch, Node(held))
    assert doc["images"] == held and TESTBED not in doc["images"]
    assert _image_failures(world, doc) == {("images", "image_evidence_missing", TESTBED)}


def test_i6_a_failed_node_inspection_is_unavailable_never_the_lock(world, monkeypatch) -> None:
    node = Node(dict(IMAGES), fails=True)
    doc, unavailable = _evidence(world, monkeypatch, node)
    assert doc["images"] is None and "images" in unavailable and node.calls == 0
    assert doc["image_lock"] == IMAGES
    assert ("images", "invalid_evidence", None) in _image_failures(world, doc)


def test_i7_ambiguous_node_evidence_is_unavailable(world, monkeypatch) -> None:
    class Twice(Node):
        def _docker(self, *args) -> str:
            return super()._docker(*args) + f"{POSTGRES} oci-index {OTHER} 1 MiB linux/arm64 -\n"

    doc, unavailable = _evidence(world, monkeypatch, Twice(dict(IMAGES)))
    assert doc["images"] is None and "images" in unavailable
    assert ("images", "invalid_evidence", None) in _image_failures(world, doc)


# --- RM-15e: cluster refusals are CLUSTER (5), never success ----------------------------------


@pytest.mark.parametrize("name", ["CredentialError", "GuardError", "CommandError", "EnvState"])
def test_rm15e_each_cluster_refusal_class_is_cluster(name) -> None:
    import safeops.cluster as cluster
    from safeops.environment.manager import EnvironmentStateError

    exc = {"EnvState": EnvironmentStateError}.get(name) or getattr(cluster, name)
    out = C.guarded(lambda: (_ for _ in ()).throw(exc("harness token has expired")))
    assert out.code is C.Code.CLUSTER and out.code is not C.Code.OK
    assert out.lines == (f"{exc.__name__}: harness token has expired",)


def test_rm15e_a_cluster_refusal_through_the_cli_exits_5_and_writes_nothing(
    world, monkeypatch
) -> None:
    from safeops.cluster import CredentialError

    calls = []

    class Refresh:
        def run(self):
            calls.append("refresh")
            raise CredentialError("harness token has expired")

    monkeypatch.setattr(prod_mod.Production, "refresh", lambda self: Refresh())
    before = world.snapshot()
    r = invoke("campaign", "qualify")
    assert r.exit_code == 5, r.output
    assert "CredentialError: harness token has expired" in r.output
    assert calls == ["refresh"] and world.snapshot() == before  # nothing written
    assert not prod_mod.present_qualification_dir(world.where).exists()  # no qualification


# --- RM-23: one checkout observation per qualification admission --------------------------------


def test_rm23_one_qualification_admission_observes_the_checkout_once(world, monkeypatch) -> None:
    heads = iter(["a" * 40, "b" * 40, "c" * 40])
    taken: list[str] = []

    class RecordingFeed(prod_mod.CheckoutFeed):
        def __init__(self, repo_root, **_):
            def observe(root):
                taken.append(next(heads))
                return CheckoutObservation(head_commit=taken[-1], tree_clean=True)

            super().__init__(repo_root, observe=observe)

    monkeypatch.setattr(prod_mod, "CheckoutFeed", RecordingFeed)
    monkeypatch.setattr(prod_mod.LiveReaders, "images", lambda self: dict(IMAGES))
    families = []

    def family_states(commit):
        families.append(commit)
        return tuple((f, "QUALIFIED") for f in ("C1", "C2", "C3", "C4"))

    svc = prod_mod.production().qualification(family_states, lambda *a: True)
    # one admission, in the service's own order: the family surface, then its evidence
    surface = svc._surface()
    evidence, _proofs = svc._admission_inputs()
    assert taken == ["a" * 40]  # exactly one observation fed both layers
    assert surface.head_commit == evidence["source"]["commit"] == "a" * 40
    assert families == ["a" * 40]
    # a later admission takes its own fresh observation (no global caching)
    surface = svc._surface()
    evidence, _proofs = svc._admission_inputs()
    assert taken == ["a" * 40, "b" * 40]
    assert surface.head_commit == evidence["source"]["commit"] == "b" * 40
