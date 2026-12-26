"""The final-freeze tooling (decision 0047 A19.8; M14B-4b; docs/decisions/0049 §3-§6), offline
only: fabricated checkouts under tmp_path, real git as the only process, no provider, no cluster,
no Docker. No value here is a real digest, a real identity, a real proof or the authoritative
freeze; the real `config/campaign-images.json` and `data/campaign/m14/` are never written.

The happy path runs every writer, then the existing readers and the unchanged B2 admission
evaluator over the written artifacts: the tooling's output is exactly what admission consumes."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from m14b2_fakes import credentials

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign.evidence import (
    CAPACITY_FILENAME,
    observe_files,
    parse_capacity_proof,
    read_capacity_proofs,
)
from safeops.experiment.campaign.execution import final_freeze as ff
from safeops.experiment.campaign.execution import production as prod
from safeops.experiment.campaign.execution.checkout import observe_checkout
from safeops.experiment.campaign.execution.commands import Code
from safeops.experiment.campaign.execution.identity import current_provider_section

REPO = Path(__file__).resolve().parent.parent
IDENTITY = "anthropic-console-api-key-name:safeops-m14-synthetic"
T0 = datetime(2027, 1, 10, 9, 0, 0, tzinfo=UTC)
NOW = T0 + timedelta(hours=3)
D_PG = "sha256:" + "a1" * 32
D_TB = "sha256:" + "b2" * 32
D_CM = "sha256:" + "c3" * 32
D_DM = "sha256:" + "d4" * 32
RUNNING = {
    "postgres:16-alpine": [f"docker.io/library/postgres@{D_PG}"],
    "docker.io/library/safeops-testbed:abc123": [f"docker.io/library/safeops-testbed@{D_TB}"],
    "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": [
        f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}",
        f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}",
    ],
    "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8": [f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}"],
}
BUILT = {"testbed": {"ref": "safeops-testbed:abc123", "index_digest": D_TB}}
LOCK = {
    "docker.io/library/postgres:16-alpine": D_PG,
    "docker.io/library/safeops-testbed:abc123": D_TB,
    "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": D_CM,
    "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8": D_DM,
}
PLATFORM = ["--kubernetes-version", "v1.37.0", "--kind-version", "v0.33.0"]


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", "-c", "commit.gpgsign=false"]
        + list(args),
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout


def git_only(argv, **kw):
    if not argv or argv[0] != "git":
        raise OSError("offline: only git may run here")
    return subprocess.run(argv, **kw)


@pytest.fixture(autouse=True)
def _isolated_git(tmp_path, monkeypatch):
    for name in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_WORK_TREE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "gitconfig").write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def observation(running=None, built=None) -> bytes:
    doc = {
        "built": BUILT if built is None else built,
        "running": RUNNING if running is None else running,
    }
    return json.dumps(doc, indent=2).encode()


@pytest.fixture
def root(tmp_path) -> Path:
    """A fabricated checkout: every required surface file but the lock, committed; .safeops/ and
    data/campaign/ ignored, as in the repository."""
    r = tmp_path / "checkout"
    r.mkdir()
    git(r, "init", "-q")
    (r / ".gitignore").write_text(".safeops/\ndata/campaign/\n")
    for path in fz.REQUIRED_SURFACE_PATHS:
        if path == fz.IMAGE_LOCK_PATH:
            continue
        p = r / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"synthetic {path} (Revision 6 stand-in)\n")
    git(r, "add", "-A")
    git(r, "commit", "-q", "-m", "surface")
    (r / ".safeops").mkdir()
    (r / ".safeops" / "images.json").write_bytes(observation())
    return r


def run(root: Path, *argv: str, clock=lambda: T0, runner=git_only) -> int:
    return ff.main(list(argv), repo_root=root, runner=runner, clock=clock)


def locked(root: Path) -> Path:
    """The image lock written and committed, as the operator does at the final-freeze stage."""
    assert run(root, "image-lock") == ff.OK
    git(root, "add", fz.IMAGE_LOCK_PATH)
    git(root, "commit", "-q", "-m", "lock")
    return root


def freeze_args(identity: str = IDENTITY, chaos: str = "2.8.8") -> list[str]:
    return ["freeze", "--provider-identity", identity, *PLATFORM, "--chaos-mesh-version", chaos]


def cdir(root: Path) -> Path:
    return root / "data" / "campaign" / "m14"


def snapshot(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        if ".git" in p.relative_to(root).parts or not p.is_file():
            continue
        out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


# --- conventions pinned to the existing readers ---------------------------------------------------


def test_exit_codes_follow_the_campaign_command_convention() -> None:
    assert (ff.OK, ff.REFUSED, ff.OPERATOR, ff.INTEGRITY) == (
        Code.OK,
        Code.REFUSED,
        Code.OPERATOR,
        Code.INTEGRITY,
    )


def test_the_chaos_mesh_form_is_the_live_readers() -> None:
    assert ff.CHAOS_MESH_VERSION.pattern == prod._CHAOS_VERSION.pattern


def test_locations_are_the_readers_fixed_locations(tmp_path) -> None:
    assert ff.campaign_dir(tmp_path) == tmp_path.joinpath(*prod.CAMPAIGN_SUBDIR)
    assert ff.CAPACITY_FILENAME == CAPACITY_FILENAME == "provider-capacity.json"
    assert (ff.OBSERVATION_DIR, ff.OBSERVATION_NAME) == (".safeops", "images.json")


def test_the_revision_5_1_blob_is_the_one_decision_0047_records() -> None:
    text = (REPO / "docs/decisions/0047-m14a-final-campaign-freeze.md").read_text()
    assert f"Blob `{ff.REVISION_5_1_DESIGN_BLOB}`" in text


def test_the_tooling_is_not_part_of_the_campaign_command_surface() -> None:
    """A19.9: the final-freeze commands are a module entry point of their own; NB-2: never the
    legacy freeze.open_campaign."""
    assert "final_freeze" not in (REPO / "safeops/cli.py").read_text()
    for rel in ("commands.py", "production.py", "phase_a.py", "do_nothing.py", "qualify.py"):
        assert (
            "final_freeze" not in (REPO / "safeops/experiment/campaign/execution" / rel).read_text()
        )
    source = (REPO / "safeops/experiment/campaign/execution/final_freeze.py").read_text()
    assert "open_campaign" not in source and "environ" not in source


# --- the whole final-freeze sequence, then the unchanged readers and admission --------------------


def test_the_written_artifacts_are_exactly_what_the_readers_and_admission_consume(
    root, capsys
) -> None:
    locked(root)
    lock_raw = (root / fz.IMAGE_LOCK_PATH).read_bytes()
    assert fz.parse_image_lock(lock_raw) == LOCK
    assert lock_raw == fz.canonical_bytes({"images": LOCK, "schema_version": 1})

    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60.00") == 0
    )
    (proof_raw,) = read_capacity_proofs(cdir(root))
    proof = parse_capacity_proof(proof_raw)
    assert dict(proof.provider) == {"name": "anthropic", "identity": IDENTITY}
    assert str(proof.capacity_usd) == "60.00" and proof.established_at == T0

    capsys.readouterr()
    assert run(root, *freeze_args()) == 0
    printed = capsys.readouterr().out
    read = fz.read_freeze(cdir(root))
    assert f"freeze_sha256 {read.sha256}" in printed
    freeze = fz.parse_freeze(read.raw)
    head = git(root, "rev-parse", "HEAD").strip()
    assert freeze.campaign_commit == head
    assert dict(freeze.surface) == observe_files(root, fz.REQUIRED_SURFACE_PATHS)
    assert dict(freeze.images) == LOCK
    assert dict(freeze.platform) == {
        "kubernetes_version": "v1.37.0",
        "kind_version": "v0.33.0",
        "chaos_mesh_version": "2.8.8",
    }
    assert dict(freeze.provider) == {"name": "anthropic", "identity": IDENTITY}
    assert fz.opening_fields(cdir(root), cluster_instance="f" * 64)["freeze_sha256"] == read.sha256

    obs = observe_checkout(root, runner=git_only)
    proofs = read_capacity_proofs(cdir(root))
    evidence = {
        "format": "safeops-m14-admission-evidence",
        "format_version": 1,
        "source": obs.source_section(),
        "surface": observe_files(root, tuple(sorted(freeze.surface))),
        "image_lock": fz.parse_image_lock(lock_raw),
        "images": dict(LOCK),  # what a matching node reports (A7's proof stays live)
        "platform": dict(freeze.platform),
        "config": observe_files(root, fz.FROZEN_CONFIG_PATHS),
        "cluster_credentials": credentials(now=NOW),
        "provider": current_provider_section(proofs, {"ANTHROPIC_API_KEY": "synthetic"}),
    }
    decision = ad.evaluate_qualification_admission(
        attempt_id=str(uuid.uuid4()),
        unit=ad.QUALIFICATION_UNIT,
        qualification_anchor=read.sha256,
        campaign_dir=cdir(root),
        evidence=evidence,
        capacity_proofs=proofs,
        ledger_entries=[],
        now=NOW,
    )
    assert decision.failures == ()
    assert run(root, "check", clock=lambda: NOW) == ff.OK


def test_every_writer_writes_once_and_never_replaces(root) -> None:
    locked(root)
    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "61.5") == 0
    )
    assert run(root, *freeze_args()) == 0
    before = snapshot(root)
    assert run(root, "image-lock") == ff.REFUSED
    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "70.00")
        == 12
    )
    assert run(root, *freeze_args()) == ff.REFUSED
    assert snapshot(root) == before


def test_the_freeze_may_precede_the_capacity_proof(root) -> None:
    locked(root)
    assert run(root, *freeze_args()) == 0
    assert run(root, "check", clock=lambda: NOW) == ff.OPERATOR  # the proof is still outstanding
    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60.00") == 0
    )
    assert run(root, "check", clock=lambda: NOW) == ff.OK


# --- image-lock refusals --------------------------------------------------------------------------


def test_no_bootstrap_observation_is_refused(root) -> None:
    (root / ".safeops" / "images.json").unlink()
    assert run(root, "image-lock") == ff.REFUSED
    assert not (root / fz.IMAGE_LOCK_PATH).exists()


def test_an_existing_lock_is_never_regenerated(root) -> None:
    (root / fz.IMAGE_LOCK_PATH).write_bytes(b"operator's\n")
    assert run(root, "image-lock") == ff.REFUSED
    assert (root / fz.IMAGE_LOCK_PATH).read_bytes() == b"operator's\n"


def test_a_symlinked_observation_is_refused(root, tmp_path) -> None:
    target = tmp_path / "elsewhere.json"
    target.write_bytes(observation())
    (root / ".safeops" / "images.json").unlink()
    (root / ".safeops" / "images.json").symlink_to(target)
    assert run(root, "image-lock") == ff.INTEGRITY
    assert not (root / fz.IMAGE_LOCK_PATH).exists()


def _bad(**change) -> bytes:
    running = json.loads(json.dumps(RUNNING))
    built = json.loads(json.dumps(BUILT))
    for key, value in change.items():
        if key == "running":
            running = value
        elif key == "built":
            built = value
        elif value is None:
            running.pop(key)
        else:
            running[key] = value
    return observation(running, built)


@pytest.mark.parametrize(
    ("raw", "why"),
    [
        (b"not json", "unreadable"),
        (b'{"built": {}, "built": {}, "running": {}}', "repeated key"),
        (b'{"built": {"t": {"ref": "x:1", "index_digest": NaN}}, "running": {"a:1": []}}', "NaN"),
        (_bad(running={}), "no running images"),
        (_bad(built={}), "no built images"),
        (_bad(**{"postgres:16-alpine": []}), "no digest"),
        (_bad(**{"postgres:16-alpine": [""]}), "an empty image id"),
        (
            _bad(
                **{"postgres:16-alpine": [f"docker.io/library/postgres@{D_PG}", f"postgres@{D_TB}"]}
            ),
            "two digests",
        ),
        (_bad(**{"postgres:16-alpine": [f"docker.io/library/mysql@{D_PG}"]}), "another repository"),
        (_bad(**{"postgres:16-alpine": [f"docker.io/library/postgres:16@{D_PG[:-1]}"]}), "short"),
        (
            _bad(**{f"docker.io/library/postgres@{D_PG}": [f"docker.io/library/postgres@{D_PG}"]}),
            "pinned",
        ),
        (_bad(**{"docker.io/library/postgres:16-alpine": [f"postgres@{D_PG}"]}), "two spellings"),
        (_bad(**{"docker.io/library/safeops-testbed:abc123": None}), "built not running"),
        (
            _bad(**{"docker.io/library/safeops-testbed:abc123": [f"safeops-testbed@{D_PG}"]}),
            "built at another digest",
        ),
        (_bad(built={"testbed": {"index_digest": D_TB}}), "built without a ref"),
    ],
)
def test_an_ambiguous_or_contradictory_observation_is_refused(root, raw, why) -> None:
    (root / ".safeops" / "images.json").write_bytes(raw)
    assert run(root, "image-lock") == ff.INTEGRITY, why
    assert not (root / fz.IMAGE_LOCK_PATH).exists(), why


def test_the_lock_normalizes_references_as_the_node_inspection_does() -> None:
    lock = fz.parse_image_lock(ff.lock_from_observation(observation()))
    assert lock == LOCK
    assert set(lock) == {fz.normalize_reference(ref) for ref in RUNNING}


# --- capacity-proof refusals ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "amount", ["59.99", "59.999999999999", "0", "1e2", "-60.00", "60.00 ", "", "060.00", "sixty"]
)
def test_an_insufficient_or_malformed_capacity_is_refused(root, amount) -> None:
    code = run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", amount)
    assert code == ff.REFUSED
    assert not (cdir(root) / CAPACITY_FILENAME).exists()


@pytest.mark.parametrize("amount", ["60.00", "60", "60.000000000000", "1000.5"])
def test_sixty_dollars_or_more_in_the_b2_grammar_suffices(root, amount) -> None:
    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", amount) == 0
    )
    (raw,) = read_capacity_proofs(cdir(root))
    assert json.loads(raw)["capacity_usd"] == amount


@pytest.mark.parametrize(
    "identity",
    [
        "sk-ant-api03-SYNTHETICNOTAKEY",
        "Bearer SYNTHETIC",
        "x token=abc",
        "",
        "has space",
        "a" * 300,
    ],
)
def test_a_secret_shaped_or_malformed_identity_is_refused_and_never_echoed(
    root, identity, capsys
) -> None:
    assert (
        run(root, "capacity-proof", "--provider-identity", identity, "--capacity-usd", "60.00")
        == 12
    )
    assert run(root, *freeze_args(identity=identity)) == ff.REFUSED
    err = capsys.readouterr().err
    assert identity not in err or identity == ""
    assert not cdir(root).exists()


def test_a_proof_of_another_identity_than_the_retained_freeze_is_refused(root) -> None:
    locked(root)
    assert run(root, *freeze_args()) == 0
    other = "anthropic-console-api-key-name:some-other-key"
    assert (
        run(root, "capacity-proof", "--provider-identity", other, "--capacity-usd", "60.00") == 12
    )
    assert not (cdir(root) / CAPACITY_FILENAME).exists()


def test_a_proof_beside_an_invalid_retained_freeze_is_refused_as_integrity(root) -> None:
    cdir(root).mkdir(parents=True)
    (cdir(root) / "freeze.json").write_bytes(b"{}\n")
    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60.00")
        == 16
    )
    assert not (cdir(root) / CAPACITY_FILENAME).exists()


def test_a_naive_clock_is_refused(root) -> None:
    naive = lambda: datetime(2027, 1, 10, 9, 0, 0)  # noqa: E731
    code = run(
        root,
        "capacity-proof",
        "--provider-identity",
        IDENTITY,
        "--capacity-usd",
        "60.00",
        clock=naive,
    )
    assert code == ff.REFUSED


def test_the_proof_records_the_clock_in_utc(root) -> None:
    pacific = lambda: datetime(2027, 1, 9, 17, 0, 0, tzinfo=timezone(timedelta(hours=-8)))  # noqa: E731
    assert (
        run(
            root,
            "capacity-proof",
            "--provider-identity",
            IDENTITY,
            "--capacity-usd",
            "75.25",
            clock=pacific,
        )
        == 0
    )
    doc = json.loads((cdir(root) / CAPACITY_FILENAME).read_bytes())
    assert doc["established_at"] == "2027-01-10T01:00:00Z" and doc["capacity_usd"] == "75.25"


# --- freeze refusals ------------------------------------------------------------------------------


def test_an_untracked_file_refuses_the_freeze_even_when_git_config_hides_it(root) -> None:
    locked(root)
    (root / "stray.txt").write_text("x\n")
    git(root, "config", "status.showUntrackedFiles", "no")
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_a_staged_or_unstaged_change_refuses_the_freeze(root) -> None:
    locked(root)
    (root / "config/pricing.yaml").write_text("changed\n")
    assert run(root, *freeze_args()) == ff.REFUSED
    git(root, "add", "config/pricing.yaml")
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_an_uncommitted_lock_refuses_the_freeze(root) -> None:
    assert run(root, "image-lock") == 0  # written, not committed: the tree is dirty
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_a_missing_lock_refuses_the_freeze(root) -> None:
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_not_a_repository_refuses_the_freeze(tmp_path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert run(plain, *freeze_args()) == ff.REFUSED
    assert not (plain / "data").exists()


def test_the_revision_5_1_design_refuses_the_freeze(root, monkeypatch) -> None:
    locked(root)
    blob = git(root, "rev-parse", "HEAD:docs/safeops-design.md").strip()
    monkeypatch.setattr(ff, "REVISION_5_1_DESIGN_BLOB", blob)
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


@pytest.mark.parametrize("chaos", ["v2.8.8", "2.8", "2.8.8-rc1", "2.8.8 ", "", "V2.8.8"])
def test_a_chaos_mesh_version_not_in_the_readers_form_is_refused(root, chaos) -> None:
    locked(root)
    assert run(root, *freeze_args(chaos=chaos)) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_a_malformed_platform_version_is_refused(root) -> None:
    locked(root)
    argv = ["freeze", "--provider-identity", IDENTITY, "--kubernetes-version", "v1 37",
            "--kind-version", "v0.33.0", "--chaos-mesh-version", "2.8.8"]  # fmt: skip
    assert run(root, *argv) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_an_existing_campaign_manifest_refuses_the_freeze(root) -> None:
    locked(root)
    cdir(root).mkdir(parents=True)
    (cdir(root) / "manifest.jsonl").write_bytes(b"")
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_a_capacity_proof_of_another_identity_refuses_the_freeze(root) -> None:
    locked(root)
    other = "anthropic-console-api-key-name:some-other-key"
    assert run(root, "capacity-proof", "--provider-identity", other, "--capacity-usd", "60.00") == 0
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_an_invalid_retained_proof_refuses_the_freeze_as_integrity(root) -> None:
    locked(root)
    cdir(root).mkdir(parents=True)
    (cdir(root) / CAPACITY_FILENAME).write_bytes(b"{}\n")
    assert run(root, *freeze_args()) == ff.INTEGRITY
    assert not (cdir(root) / "freeze.json").exists()


def test_a_malformed_committed_lock_refuses_the_freeze_as_integrity(root) -> None:
    (root / fz.IMAGE_LOCK_PATH).write_bytes(b'{"images": {}, "schema_version": 1}\n')
    git(root, "add", fz.IMAGE_LOCK_PATH)
    git(root, "commit", "-q", "-m", "bad lock")
    assert run(root, *freeze_args()) == ff.INTEGRITY
    assert not (cdir(root) / "freeze.json").exists()


def test_head_moving_while_the_freeze_is_built_refuses_it(root) -> None:
    locked(root)
    seen = {"rev": 0}

    def moving(argv, **kw):
        if argv[1:] == ["rev-parse", "HEAD"]:
            seen["rev"] += 1
            if seen["rev"] == 2:  # the second observation: another commit
                return subprocess.CompletedProcess(argv, 0, "e" * 40 + "\n", "")
        return git_only(argv, **kw)

    assert run(root, *freeze_args(), runner=moving) == ff.REFUSED
    assert seen["rev"] == 2
    assert not (cdir(root) / "freeze.json").exists()


def test_a_surface_file_unlike_its_committed_bytes_is_refused(root) -> None:
    locked(root)
    head = git(root, "rev-parse", "HEAD").strip()

    def other_bytes(argv, **kw):
        if argv[1:3] == ["cat-file", "blob"] and argv[3].endswith(":config/topology.yaml"):
            return subprocess.CompletedProcess(argv, 0, b"another topology\n", b"")
        return git_only(argv, **kw)

    with pytest.raises(ff.Refused, match="differs between the checkout and commit"):
        ff.committed_surface(root, head, other_bytes)
    assert ff.committed_surface(root, head, git_only) == observe_files(
        root, fz.REQUIRED_SURFACE_PATHS
    )


def test_a_symlinked_campaign_directory_is_never_written_through(root, tmp_path) -> None:
    locked(root)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (root / "data" / "campaign").mkdir(parents=True)
    (root / "data" / "campaign" / "m14").symlink_to(target)
    assert run(root, *freeze_args()) in (ff.REFUSED, ff.INTEGRITY)
    assert list(target.iterdir()) == []


# --- check ----------------------------------------------------------------------------------------


def test_check_reports_outstanding_artifacts(root) -> None:
    assert run(root, "check") == ff.OPERATOR


def test_check_refuses_inconsistent_artifacts(root) -> None:
    locked(root)
    assert run(root, *freeze_args()) == 0
    assert (
        run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60.00") == 0
    )
    assert run(root, "check", clock=lambda: NOW) == ff.OK
    assert run(root, "check", clock=lambda: T0 - timedelta(seconds=1)) == ff.INTEGRITY  # future
    lock = dict(LOCK)
    lock["docker.io/library/postgres:16-alpine"] = D_TB
    (root / fz.IMAGE_LOCK_PATH).write_bytes(
        fz.canonical_bytes({"images": lock, "schema_version": 1})
    )
    assert run(root, "check", clock=lambda: NOW) == ff.INTEGRITY


def test_check_refuses_a_proof_of_another_identity_than_the_freeze(root) -> None:
    locked(root)
    assert run(root, *freeze_args()) == 0
    raw = (cdir(root) / "freeze.json").read_bytes()
    os.unlink(cdir(root) / "freeze.json")
    other = "anthropic-console-api-key-name:some-other-key"
    assert run(root, "capacity-proof", "--provider-identity", other, "--capacity-usd", "60.00") == 0
    (cdir(root) / "freeze.json").write_bytes(raw)
    assert run(root, "check", clock=lambda: NOW) == ff.INTEGRITY


def test_check_refuses_a_malformed_artifact(root) -> None:
    cdir(root).mkdir(parents=True)
    (cdir(root) / "freeze.json").write_bytes(b"{}\n")
    assert run(root, "check") == ff.INTEGRITY


# --- usage ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv", [[], ["unknown"], ["freeze"], ["capacity-proof", "--provider-identity", IDENTITY]]
)
def test_usage_errors_exit_2_and_write_nothing(root, argv) -> None:
    before = snapshot(root)
    assert run(root, *argv) == ff.USAGE
    assert snapshot(root) == before


def test_help_exits_0(root, capsys) -> None:
    assert run(root, "--help") == ff.OK
    assert "image-lock" in capsys.readouterr().out


# --- writing once ---------------------------------------------------------------------------------


def test_write_once_never_replaces_or_follows_a_symlink(tmp_path) -> None:
    ff.write_once(tmp_path, "artifact.json", b"first\n")
    with pytest.raises(ff.Refused, match="written once"):
        ff.write_once(tmp_path, "artifact.json", b"second\n")
    assert (tmp_path / "artifact.json").read_bytes() == b"first\n"
    (tmp_path / "target").write_bytes(b"elsewhere\n")
    (tmp_path / "link.json").symlink_to(tmp_path / "target")
    with pytest.raises(ff.Refused):
        ff.write_once(tmp_path, "link.json", b"x\n")
    assert (tmp_path / "target").read_bytes() == b"elsewhere\n"
