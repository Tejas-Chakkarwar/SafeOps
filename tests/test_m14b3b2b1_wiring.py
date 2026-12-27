"""M14B-3b-2b-1: the production construction graph of `safeops campaign` (decision 0047 A11,
A19.1, A19.6, A19.7, §16; the B3b-1 handover's N-4(a), N-4(b); the B3b-2a handover's WIRE-N1, R2-N1,
RF-N1, PA-N1).

The real factories are inspected without running anything live: conditions bind once per process
and every object holds exactly those bound objects (identity); the production services keep their
constructors' own defaults for every test seam (runner_factory, worker_environment, new_id,
checkpoint, rebuild_id); the one Verifier observes `bootstrap_clean` as
`env.verify_clean_state().clean` over the same EnvironmentManager the rebuild backend uses; the
readers are non-secret and Kubernetes access goes through the RUNTIME Kubectl, which takes
`--context` from config/cluster.yaml. External effects are intercepted narrowly (a fake process
runner, a fake node). Offline: no provider, no cluster, no Docker."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path

import offline_fs_guard as fs_guard
import pytest

from safeops.experiment.campaign.execution import phase_a as pa
from safeops.experiment.campaign.execution import production as P
from safeops.experiment.campaign.execution import quarantine as qu
from safeops.experiment.campaign.execution import rebuild as er
from safeops.experiment.campaign.execution.provider import guarded_agent_factory
from safeops.experiment.campaign.execution.wiring import ProcessConditions
from safeops.experiment.campaign.opening import CheckoutObservation

HEAD = "1" * 40


def bind_scratch(state: Path):
    """The real once-per-process binding, with the cluster configuration's every local path
    (credential metadata, kubeconfigs, ownership record) moved into `state` (F-01)."""
    from safeops.experiment import runner
    from tests.conftest import scratch_cluster_config

    cfg = scratch_cluster_config(state)
    return lambda: dataclasses.replace(runner.bind_conditions(), cluster=cfg)


@pytest.fixture
def graph(tmp_path, monkeypatch, synthetic_state) -> P.Production:
    """The real production graph over disposable roots only (repair of review finding F-01):
    the repository and campaign locations are `tmp_path`, and the once-bound cluster
    configuration's local state is `tmp_path/.safeops`, a synthetic directory this test
    registered with the offline filesystem guard. Redirecting only the repository root left the
    bound configuration on the real repository's `.safeops/` credential metadata."""
    monkeypatch.setattr(P, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        P, "ProcessConditions", lambda: ProcessConditions(bind_scratch(synthetic_state))
    )
    g = P.production(environ={"PATH": "/bin"})
    assert g.conditions.binds == 0  # building binds nothing; the first use binds the scratch config
    return g


def _code_names(fn) -> set[str]:
    return set(fn.__code__.co_names)


# --- conditions once; nothing live at construction ----------------------------------------------


def test_building_the_graph_binds_and_contacts_nothing(graph) -> None:
    assert graph.conditions.binds == 0
    assert graph.where.campaign_dir == graph.where.repo_root / "data/campaign/m14"
    assert graph.where.qualification_root == graph.where.repo_root / "data/qualification/m14"


def test_every_service_shares_one_bound_condition_object(graph) -> None:
    svc = graph.phase_a()
    rebuild = graph.rebuild(frozenset())
    refresh = graph.refresh()
    bound = graph.conditions.bound()
    assert graph.conditions.binds == 1
    assert svc.conditions is graph.conditions
    env = graph.readers.environment()
    assert env._cfg is bound.cluster and env._topology is bound.condition.topology
    assert rebuild.backend._env is env and refresh.backend._env is env
    assert graph.readers.environment() is env  # one campaign-side environment per process


# --- WIRE-N1 / R2-N1: the Phase-A verifier applies the rebuild-recovery clean-state check ------


def test_wire_n1_bootstrap_clean_is_verify_clean_state_of_the_once_bound_environment(
    graph, monkeypatch
) -> None:
    svc = graph.phase_a()
    verifier = svc.verifier
    env = graph.readers.environment()
    answers = iter([True, False])
    calls = []

    def verify_clean_state():
        calls.append(1)
        return type("R", (), {"clean": next(answers), "problems": []})()

    monkeypatch.setattr(env, "verify_clean_state", verify_clean_state)
    assert verifier._bootstrap_clean() is True and verifier._bootstrap_clean() is False
    assert len(calls) == 2  # the clean-state check itself, each time; never "looks healthy"
    # the campaign rebuild backend observes exactly the same check on the same environment
    backend = graph.rebuild(frozenset()).backend
    assert backend._env is env


def test_wire_n1_the_quarantine_seam_and_refresh_use_the_same_verifier_criteria(graph) -> None:
    svc = graph.phase_a()
    refresh = graph.refresh()
    for v in (svc.verifier, refresh.verifier):
        assert isinstance(v, qu.Verifier)
        assert v._bootstrap_clean.__func__ is P.LiveReaders.bootstrap_clean
        assert v._instance.__func__ is P.LiveReaders.instance
        assert v._images.__func__ is P.LiveReaders.images
        assert v._credentials.__func__ is P.LiveReaders.credentials
        assert v.campaign_dir == graph.where.campaign_dir
        assert v.repo_root == graph.where.repo_root
    bound = graph.conditions.bound()
    assert svc.verifier.topology_sha256 == bound.condition.sha256.removeprefix("sha256:")
    assert svc.verifier._observed_topology() == svc.verifier.topology_sha256


def test_r2_n1_a_marker_gone_before_observation_still_meets_the_verifier(graph, monkeypatch):
    """With no marker ever observed, progression rests on A19.6 recovery verification: that
    verification is the Verifier's, whose bootstrap_clean is the environment's real clean-state
    check (here answering dirty), so marker absence certifies nothing."""
    monkeypatch.setattr(P.LiveReaders, "instance", lambda self: "b" * 64)
    monkeypatch.setattr(P.LiveReaders, "images", lambda self: {})
    monkeypatch.setattr(P.LiveReaders, "credentials", lambda self: [])
    svc = graph.phase_a()
    env = graph.readers.environment()
    monkeypatch.setattr(
        env, "verify_clean_state", lambda: type("R", (), {"clean": False, "problems": ["x"]})()
    )
    obs = svc.verifier.observe()
    assert obs is not None and obs.bootstrap_clean is False


# --- RF-N1 / PA-N1: production keeps every seam at its constructor default ---------------------


def test_rf_n1_phase_a_uses_the_campaign_runner_and_the_bound_worker_environment(graph) -> None:
    svc = graph.phase_a()
    assert "campaign_runner" in _code_names(svc.lifecycle._factory)
    assert "bound_worker_environment" in _code_names(svc._worker_environment)
    assert svc._agent_factory is guarded_agent_factory
    assert svc._physical is None  # QuarantineAttempt's own default: env._default_rebuild


def test_pa_n1_phase_a_run_ids_are_fresh_uuid4_never_supplied(graph) -> None:
    svc = graph.phase_a()
    ids = {svc._new_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(uuid.UUID(i).version == 4 and str(uuid.UUID(i)) == i for i in ids)
    assert svc._checkpoint("reserved") is None  # the crash seam is the no-op default


def test_rf_n1_pa_n1_the_qualification_service_keeps_its_defaults(graph) -> None:
    svc = graph.qualification(lambda commit: (), lambda *a: True)
    assert "final_runner" in _code_names(svc.lifecycle._factory)
    ids = {svc._new_id() for _ in range(20)}
    assert len(ids) == 20 and all(uuid.UUID(i).version == 4 for i in ids)
    assert svc._agent_factory is guarded_agent_factory
    assert svc.qdir is None  # no freeze present: nothing is selected


def test_pa_n1_the_rebuild_ids_are_their_own_defaults(graph) -> None:
    rebuild = graph.rebuild(frozenset())
    assert uuid.UUID(rebuild._new_id()).version == 4
    assert rebuild._checkpoint("bound") is None
    attempt = qu.QuarantineAttempt(graph.readers.verifier(), reservation_id="r", state=None)
    assert uuid.UUID(attempt._rebuild_id()).version == 4


def test_the_production_factories_pass_no_test_seam() -> None:
    """Static: no production factory names a seam keyword, so none can be supplied by input."""
    import ast

    src = Path(P.__file__).read_text()
    tree = ast.parse(src)
    keywords = {k.arg for n in ast.walk(tree) if isinstance(n, ast.Call) for k in n.keywords}
    for seam in ("runner_factory", "worker_environment", "new_id", "checkpoint", "rebuild_id",
                 "physical", "agent_factory", "clock"):  # fmt: skip
        if seam == "clock":
            continue  # the readers' wall clock (observation time) is not a seam of a service
        assert seam not in keywords, seam


# --- the live readers: non-secret, identity-checked, explicit context -------------------------


def _bound_with(graph, tmp_path, **cfg_changes):
    bound = graph.conditions.bound()
    cfg = dataclasses.replace(bound.cluster, **cfg_changes)
    return ProcessConditions(lambda: dataclasses.replace(bound, cluster=cfg)), cfg


def test_kubernetes_version_uses_the_runtime_kubectl_with_explicit_context(graph, monkeypatch):
    import safeops.cluster as cluster

    seen = []

    class Recorder:
        def __init__(self, cfg, phase, *a, **k):
            seen.append((cfg, phase))

        def read(self, *args):
            seen.append(args)
            return json.dumps({"serverVersion": {"gitVersion": "v1.37.0"}})

    monkeypatch.setattr(cluster, "Kubectl", Recorder)
    assert graph.readers.kubernetes_version() == "v1.37.0"
    (cfg, phase), args = seen
    assert cfg is graph.conditions.bound().cluster and phase is cluster.Phase.RUNTIME
    assert args == ("version", "-o", "json")


def test_the_runtime_kubectl_always_names_the_configured_context() -> None:
    """Static (constructing a real Kubectl would resolve a credential): every kubectl argv starts
    with the configured kubeconfig and `--context cfg.kube_context`; current-context is never
    read. The literal check at the end is only a lint: what keeps offline tests away from
    credential files is the offline filesystem guard (tests/offline_fs_guard.py, F-01) and the
    constructor trap in the OD-1 test."""
    import inspect

    from safeops.cluster import Kubectl

    src = inspect.getsource(Kubectl.base_args)
    assert '"--context", self.cfg.kube_context' in src
    assert "current-context" not in inspect.getsource(Kubectl)
    here = Path(__file__).parent
    for f in sorted(here.glob("test_m14b3b2b1_*.py")):
        text = f.read_text()
        forbidden = "Kubectl" + "(cfg, Phase"  # split so this guard does not match itself
        assert forbidden not in text, f.name


def test_the_instance_is_the_owned_control_plane_container_id(graph, tmp_path) -> None:
    from safeops.kind_identity import identity_path, record_identity

    cid = "c" * 64
    cond, cfg = _bound_with(graph, tmp_path, kubeconfig_path=tmp_path / "state" / "kubeconfig")

    def docker(argv, **kw):
        assert argv[:2] == ["docker", "inspect"]
        return subprocess.CompletedProcess(argv, 0, f"{cid}|{cfg.cluster_name}|control-plane\n", "")

    cfg.state_dir.mkdir(parents=True)
    record_identity(cfg.state_dir, cfg.cluster_name, docker)
    readers = P.LiveReaders(cond, graph.where, runner=docker)
    assert readers.instance() == cid
    assert identity_path(cfg.state_dir).is_file()

    def other(argv, **kw):
        return subprocess.CompletedProcess(
            argv, 0, f"{'d' * 64}|{cfg.cluster_name}|control-plane\n", ""
        )

    with pytest.raises(P.LiveReadError):
        P.LiveReaders(cond, graph.where, runner=other).instance()


def test_credentials_are_names_and_lifetimes_from_metadata_only(graph, tmp_path) -> None:
    meta = {name: tmp_path / f"{name}-token.json" for name in ("executor", "harness", "reader")}
    cond, cfg = _bound_with(
        graph,
        tmp_path,
        executor_token_meta_path=meta["executor"],
        harness_token_meta_path=meta["harness"],
        reader_token_meta_path=meta["reader"],
        executor_kubeconfig_path=tmp_path / "absent-executor",
        harness_kubeconfig_path=tmp_path / "absent-harness",
        reader_kubeconfig_path=tmp_path / "absent-reader",
    )
    readers = P.LiveReaders(cond, graph.where)
    with pytest.raises(P.LiveReadError):
        readers.credentials()  # missing metadata is never valid
    for path in meta.values():
        path.write_text(json.dumps({"issued_at": 1_800_000_000, "expires_at": 1_800_604_800}))
    got = readers.credentials()
    assert [c["name"] for c in got] == ["executor", "harness", "reader"]
    assert got[0] == {
        "name": "executor",
        "issued_at": datetime.fromtimestamp(1_800_000_000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": datetime.fromtimestamp(1_800_604_800, UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    from safeops.experiment.campaign.evidence import parse_cluster_credentials

    parse_cluster_credentials(got)  # the M14B-2 shape
    meta["reader"].write_text(json.dumps({"issued_at": "soon", "expires_at": 1}))
    with pytest.raises(P.LiveReadError):
        readers.credentials()


CTR = """REF TYPE DIGEST SIZE PLATFORMS LABELS
docker.io/library/postgres:16-alpine oci-index sha256:{a} 1 MiB linux/arm64 -
registry.k8s.io/pause:3.10 oci-index sha256:{b} 1 KiB linux/arm64 -
sha256:{c} oci-index sha256:{c} 1 KiB linux/arm64 -
"""


def _ctr(a="1", b="2", c="3"):
    return CTR.format(a=a * 64, b=b * 64, c=c * 64)


def test_node_images_are_parsed_strictly_and_restricted_to_locked_refs() -> None:
    from safeops.environment.node import normalize_image_ref

    found = P.parse_ctr_images(_ctr(), normalize_image_ref)
    assert found == {
        "docker.io/library/postgres:16-alpine": "sha256:" + "1" * 64,
        "registry.k8s.io/pause:3.10": "sha256:" + "2" * 64,
    }
    picked = P.pick_locked_images(found, ("docker.io/library/postgres:16-alpine", "x/y:z"))
    assert picked == {"docker.io/library/postgres:16-alpine": "sha256:" + "1" * 64}
    for bad in ("", "NAME DIGEST\nx sha256:1", "REF TYPE DIGEST\nx t notadigest"):
        with pytest.raises(P.LiveReadError):
            P.parse_ctr_images(bad, normalize_image_ref)
    twice = _ctr() + "registry.k8s.io/pause:3.10 t sha256:" + "9" * 64 + "\n"
    with pytest.raises(P.LiveReadError, match="two digests"):
        P.parse_ctr_images(twice, normalize_image_ref)


def test_images_go_through_the_identity_checked_node_with_a_fixed_argv(graph, monkeypatch):
    calls = []

    class Node:
        node = "safeops-control-plane"

        def verify_identity(self):
            calls.append("identity")

        def _docker(self, *args):
            calls.append(args)
            return _ctr()

    env = graph.readers.environment()
    monkeypatch.setattr(env, "_nodes", lambda: Node())
    monkeypatch.setattr(P.LiveReaders, "_frozen_refs", lambda self: ("registry.k8s.io/pause:3.10",))
    assert graph.readers.images() == {"registry.k8s.io/pause:3.10": "sha256:" + "2" * 64}
    assert calls == ["identity", ("exec", "safeops-control-plane", *P.CTR_IMAGES_ARGV)]
    assert P.CTR_IMAGES_ARGV == ("ctr", "--namespace", "k8s.io", "images", "list")


def test_od1_the_platform_section_is_never_self_attested(graph, monkeypatch) -> None:
    """OD-1 (M14B-4a-2, owner ruling OD-1-M): the platform section is observed from the running
    Chaos Mesh images only (tests/test_m14b4a2_od1.py), never self-attested: with no readable
    freeze here it is not observed at all, so admission refuses it. Every source a self-attesting
    section could draw on is supplied synthetically at its
    external-effect boundary (a recording Kubectl for the server version, a fake process runner
    for `kind version`; the configuration's chart version is right there), so a regression is
    caught by its result (DID NOT RAISE), never by a credential failure. The production Kubectl
    is never constructed: its constructor is trapped (F-01: it would resolve a credential)."""
    import safeops.cluster as cluster

    built, trapped = [], []

    def trap(self, *a, **k):
        trapped.append(1)
        raise AssertionError("the production Kubectl was constructed")

    class Recorder:
        def __init__(self, cfg, phase, *a, **k):
            built.append(phase)

        def read(self, *args):
            return json.dumps({"serverVersion": {"gitVersion": "v1.37.0"}})

    monkeypatch.setattr(cluster.Kubectl, "__init__", trap)
    monkeypatch.setattr(cluster, "Kubectl", Recorder)
    graph.readers._run = lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, "kind v0.31.0 go1.25.0 darwin/arm64\n", ""
    )
    assert graph.readers.kubernetes_version() == "v1.37.0"  # the sources really are available
    assert graph.readers.kind_version() == "v0.31.0"
    built.clear()
    with pytest.raises(P.LiveReadError, match="no platform is observed"):
        graph.readers.platform()
    assert built == [] and trapped == []  # OD-1 observes nothing; no production Kubectl


# --- one checkout observation per admission (N-R3) and the evidence document ------------------


def _obs(head=HEAD, clean=True):
    return CheckoutObservation(head_commit=head, tree_clean=clean)


def test_a_qualification_admission_feeds_surface_and_source_from_one_observation(
    graph, monkeypatch
) -> None:
    observed = []
    feed = P.CheckoutFeed(graph.where.repo_root, observe=lambda root: observed.append(1) or _obs())

    seen_commits = []

    def families(commit):
        seen_commits.append(commit)
        return tuple((f, "QUALIFIED") for f in ("C1", "C2", "C3", "C4"))

    surface = P.family_surface(feed, families)()
    evidence = P.Evidence(graph.readers, feed, fresh_source=False)()
    assert len(observed) == 1  # one observation for both layers
    assert surface.head_commit == HEAD and surface.evaluated_commit == HEAD
    assert evidence["source"] == {"commit": HEAD, "tree_clean": True}
    assert len(surface.families) == 4 and seen_commits == [HEAD]  # states at the observed HEAD
    assert evidence["cluster_credentials"] is None  # the bound synthetic state holds none (F-01)


def test_a_phase_a_admission_takes_a_fresh_observation_each_time(graph) -> None:
    observed = []
    feed = P.CheckoutFeed(graph.where.repo_root, observe=lambda root: observed.append(1) or _obs())
    evidence = P.Evidence(graph.readers, feed, fresh_source=True)
    first, second = evidence(), evidence()
    assert len(observed) == 2
    assert first["cluster_credentials"] is None and second["cluster_credentials"] is None


def test_unobservable_sections_are_null_never_invented(graph) -> None:
    feed = P.CheckoutFeed(graph.where.repo_root, observe=lambda root: _obs())
    ev = P.Evidence(graph.readers, feed, fresh_source=True)
    doc = ev()
    from safeops.experiment.campaign.evidence import EVIDENCE_SECTIONS

    assert set(doc) == {"format", "format_version", *EVIDENCE_SECTIONS}
    assert doc["platform"] is None and "platform" in ev.unavailable  # OD-1, fail-closed
    assert doc["surface"] is None and doc["image_lock"] is None  # no freeze, no lock here
    assert doc["provider"] is None  # the service's own A19.7 declaration replaces it
    # F-01 / G9: no metadata in the bound synthetic state is unavailable, never a fallback read
    assert doc["cluster_credentials"] is None and "cluster_credentials" in ev.unavailable


def test_a_topology_file_changed_since_binding_is_not_reported_as_bound(graph, tmp_path) -> None:
    cfg_dir = tmp_path / "config"
    cfg_dir.mkdir()
    from safeops.experiment.campaign.freeze import FROZEN_CONFIG_PATHS

    for p in FROZEN_CONFIG_PATHS:
        (tmp_path / p).write_text(f"changed {p}\n")
    feed = P.CheckoutFeed(graph.where.repo_root, observe=lambda root: _obs())
    ev = P.Evidence(graph.readers, feed, fresh_source=True)
    doc = ev()
    assert doc["config"] is None and "config" in ev.unavailable
    assert doc["cluster_credentials"] is None  # bound synthetic state, empty (F-01)


def test_production_phase_a_is_the_b3b2a_orchestration(graph) -> None:
    svc = graph.phase_a()
    assert type(svc) is pa.PhaseACampaign
    assert isinstance(svc._evidence, P.Evidence) and svc._evidence.fresh_source is True
    assert svc._instance.__func__ is P.LiveReaders.instance
    assert type(graph.rebuild(frozenset())) is er.CampaignRebuild
    assert type(graph.rebuild(frozenset()).backend) is er.BootstrapRebuildBackend
    assert type(graph.refresh()) is qu.PreQualificationRefresh


# --- F-01 (Repair 1): every local root is disposable; the reader follows the bound state -------

META = {
    "executor": "safeops-executor",
    "harness": "experiment-controller",
    "reader": "safeops-reader",
}


def _write_meta(state: Path, issued: int) -> None:
    """Bootstrap's metadata shape (bootstrap._issue_credential), fabricated: no token anywhere."""
    for sa in META.values():
        (state / f"{sa}.token.json").write_text(
            json.dumps(
                {
                    "service_account": f"safeops-system/{sa}",
                    "kind": "time-limited TokenRequest ServiceAccount token (no boundObjectRef)",
                    "requested_s": 604800,
                    "issued_at": issued,
                    "expires_at": issued + 604800,
                    "actual_s": 604800,
                }
            )
        )


def _utc(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_f01_the_graph_binds_every_local_root_to_disposable_state(graph, tmp_path, synthetic_state):
    import safeops.cluster as cluster

    cfg = graph.readers.cfg
    assert graph.where.repo_root == tmp_path
    assert graph.where.campaign_dir.is_relative_to(tmp_path)
    assert graph.where.qualification_root.is_relative_to(tmp_path)
    for key in cluster._PATH_KEYS:
        path = getattr(cfg, key)
        assert path.parent == synthetic_state, key
        assert not path.is_relative_to(cluster.REPO_ROOT), key
    assert cfg.state_dir == synthetic_state == graph.where.repo_root / ".safeops"
    assert fs_guard.claimed_paths() == [str(synthetic_state)]  # exactly this test's own root


def test_f01_credentials_follow_the_bound_state_never_another_repository(
    graph, tmp_path, synthetic_state
) -> None:
    """G3/G4/G8: the reader returns the bound synthetic metadata while a different, valid-looking
    decoy exists in another repository's `.safeops/` (the original repository's default); a reader
    bound there instead (the original fixture mistake) is refused by the guard before any byte is
    read, and that refusal is visible even though the reader swallows it."""
    _write_meta(synthetic_state, 1_800_000_000)
    other_repo = tmp_path / "original-repo"
    with fs_guard.synthetic_state(other_repo / ".safeops", owner=tmp_path) as decoy:
        _write_meta(decoy, 1_900_000_000)  # valid-looking, different lifetimes
    # the decoy's registration has expired: it is now an ordinary forbidden `.safeops`
    with fs_guard.observe_refusals() as seen:
        try:
            got = graph.readers.credentials()
        except P.LiveReadError as exc:  # asserted below, with what was attempted
            got = exc
    assert seen.refusals == [], seen.refusals  # nothing but the bound state was even attempted
    assert not isinstance(got, Exception), got
    assert [c["name"] for c in got] == ["executor", "harness", "reader"]
    assert {c["issued_at"] for c in got} == {_utc(1_800_000_000)}
    assert {c["expires_at"] for c in got} == {_utc(1_800_604_800)}

    wrong = P.LiveReaders(
        ProcessConditions(bind_scratch(other_repo / ".safeops")), graph.where
    )  # repository redirected, configuration still on another repository's state
    with fs_guard.observe_refusals() as seen, pytest.raises(P.LiveReadError):
        wrong.credentials()
    assert len(seen.refusals) == 1 and "original-repo/.safeops" in seen.refusals[0]
    assert "token.json" in seen.refusals[0]


def test_f01_missing_bound_metadata_never_falls_back(graph, synthetic_state) -> None:
    """G9: with no metadata in the bound state the reader refuses; it never tries elsewhere."""
    with fs_guard.observe_refusals() as seen, pytest.raises(P.LiveReadError, match="unreadable"):
        graph.readers.credentials()
    assert seen.refusals == []
    assert list(synthetic_state.iterdir()) == []


# --- N-9 (the M14 repair; decision 0051, the owner's N-9 approval): the admission fallback --------
# for the configured digest-pinned image only: containerd stores an image pulled by tag and digest
# under its tag-removed `registry/path@digest` reference and its bare config id, never its tag.

PIN = "docker.io/library/postgres:16-alpine"
PIN_D = "sha256:" + "1d" * 32
CTR_DIGEST_PULL = """REF TYPE DIGEST SIZE PLATFORMS LABELS
docker.io/library/postgres@{d} oci-index {d} 1 MiB linux/arm64 -
sha256:{c} oci-index {d} 1 MiB linux/arm64 -
quay.io/prometheus/prometheus@{p} oci-index {p} 1 MiB linux/arm64 -
""".format(d=PIN_D, c="31" * 32, p="sha256:" + "5" * 64)


def _found(listing: str) -> dict[str, str]:
    from safeops.environment.node import normalize_image_ref

    return P.parse_ctr_images(listing, normalize_image_ref)


def test_n9_w1_the_pinned_image_is_read_from_its_tag_removed_digest_row() -> None:
    pins = P.digest_pinned_locks(f"postgres:16-alpine@{PIN_D}")
    assert pins == {PIN: PIN_D}
    assert P.digest_ref(PIN, PIN_D) == f"docker.io/library/postgres@{PIN_D}"
    assert P.pick_locked_images(_found(CTR_DIGEST_PULL), (PIN,), pins) == {PIN: PIN_D}


def test_n9_w2_no_other_reference_has_a_fallback() -> None:
    """A tagged chart image whose tag row is gone stays absent even though its digest row is
    present; without pins the pinned image is absent too."""
    found = _found(CTR_DIGEST_PULL)
    chart = "quay.io/prometheus/prometheus:v3.16.0"
    pins = P.digest_pinned_locks(f"postgres:16-alpine@{PIN_D}")
    assert P.pick_locked_images(found, (chart,), pins) == {}
    assert P.pick_locked_images(found, (PIN,)) == {}
    assert P.pick_locked_images(found, (PIN,), {}) == {}


def test_n9_w3_a_present_tag_row_wins_over_the_digest_row() -> None:
    listing = CTR_DIGEST_PULL + f"{PIN} oci-index sha256:{'7' * 64} 1 MiB linux/arm64 -\n"
    pins = P.digest_pinned_locks(f"postgres:16-alpine@{PIN_D}")
    assert P.pick_locked_images(_found(listing), (PIN,), pins) == {PIN: "sha256:" + "7" * 64}


def test_n9_w4_only_the_pinned_digest_row_counts() -> None:
    other = "sha256:" + "8" * 64
    listing = f"REF TYPE DIGEST\ndocker.io/library/postgres@{other} oci-index {other}\n"
    pins = P.digest_pinned_locks(f"postgres:16-alpine@{PIN_D}")
    assert P.pick_locked_images(_found(listing), (PIN,), pins) == {}


@pytest.mark.parametrize(
    "pin",
    [
        "postgres:16-alpine",
        f"postgres@{PIN_D}",
        "postgres:16-alpine@sha256:" + "1d" * 31,
        "postgres:16-alpine@sha512:" + "1d" * 64,
        "",
        None,
    ],
    ids=["no-digest", "no-tag", "short-digest", "sha512", "empty", "none"],
)
def test_n9_a_pin_that_is_not_tagged_and_digest_pinned_is_refused(pin) -> None:
    with pytest.raises(ValueError):
        P.digest_pinned_locks(pin)


def test_n9_w5_images_passes_the_bound_configurations_pin(graph, monkeypatch) -> None:
    calls = []
    pin_digest = graph.readers.cfg.postgres_image.partition("@")[2]
    listing = CTR_DIGEST_PULL.replace(PIN_D, pin_digest)

    class Node:
        node = "safeops-control-plane"

        def verify_identity(self):
            calls.append("identity")

        def _docker(self, *args):
            calls.append(args)
            return listing

    env = graph.readers.environment()
    monkeypatch.setattr(env, "_nodes", lambda: Node())
    monkeypatch.setattr(P.LiveReaders, "_frozen_refs", lambda self: (PIN,))
    assert graph.readers.images() == {PIN: pin_digest}
    assert calls == ["identity", ("exec", "safeops-control-plane", *P.CTR_IMAGES_ARGV)]


def test_n9_an_unusable_configured_pin_is_a_live_read_error_before_any_node_contact(
    graph, monkeypatch
) -> None:
    import dataclasses

    calls = []
    env = graph.readers.environment()
    monkeypatch.setattr(env, "_nodes", lambda: calls.append("node") or None)
    monkeypatch.setattr(P.LiveReaders, "_frozen_refs", lambda self: (PIN,))
    bad = dataclasses.replace(graph.readers.cfg, postgres_image="postgres:16-alpine")
    monkeypatch.setattr(P.LiveReaders, "cfg", property(lambda self: bad))
    with pytest.raises(P.LiveReadError, match="digest-pinned"):
        graph.readers.images()
    assert calls == []
