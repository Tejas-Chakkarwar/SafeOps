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
from safeops.experiment.source_tree import git_argv

REPO = Path(__file__).resolve().parent.parent
IDENTITY = "anthropic-console-api-key-name:safeops-m14-synthetic"
T0 = datetime(2027, 1, 10, 9, 0, 0, tzinfo=UTC)
NOW = T0 + timedelta(hours=3)
D_PG = "sha256:" + "a1" * 32
D_TB = "sha256:" + "b2" * 32
D_CM = "sha256:" + "c3" * 32
D_DM = "sha256:" + "d4" * 32
# IMAGEFIX-1 (decision 0051): a built image's manifest digest, the index's one manifest, which the
# node's tag row carries and the lock records; its pods report the index digest (D_TB).
M_TB = "sha256:" + "7b" * 32
RUNNING = {
    "postgres:16-alpine": [f"docker.io/library/postgres@{D_PG}"],
    "docker.io/library/safeops-testbed:abc123": [f"docker.io/library/safeops-testbed@{D_TB}"],
    "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": [
        f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}",
        f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}",
    ],
    "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8": [f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}"],
}
BUILT = {
    "testbed": {"ref": "safeops-testbed:abc123", "index_digest": D_TB, "manifest_digest": M_TB}
}
LOCK = {
    "docker.io/library/postgres:16-alpine": D_PG,
    "docker.io/library/safeops-testbed:abc123": M_TB,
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
    # N-9 (decision 0051): image-lock reads the configured digest-pinned image through the
    # cluster configuration loader, so this one surface file is the repository's real one.
    (r / "config" / "cluster.yaml").write_bytes((REPO / "config" / "cluster.yaml").read_bytes())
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
        (
            _bad(**{"docker.io/library/safeops-testbed:abc123": [f"safeops-testbed@{M_TB}"]}),
            "built running at its manifest digest, not its index digest",
        ),
    ],
)
def test_an_ambiguous_or_contradictory_observation_is_refused(root, raw, why) -> None:
    (root / ".safeops" / "images.json").write_bytes(raw)
    assert run(root, "image-lock") == ff.INTEGRITY, why
    assert not (root / fz.IMAGE_LOCK_PATH).exists(), why


# --- IMAGEFIX-1 (decision 0051): each built image is locked at its manifest digest ---------------

_NO_MANIFEST = object()
MANIFEST_REFUSED = {
    "missing": _NO_MANIFEST,
    "null": None,
    "not-a-string": 7,
    "empty": "",
    "equal-to-the-index-digest": D_TB,
    "uppercase": "sha256:" + "7B" * 32,
    "short": "sha256:" + "7b" * 31 + "7",
    "long": "sha256:" + "7b" * 33,
    "no-algorithm": "7b" * 32,
    "another-algorithm": "sha512:" + "7b" * 64,
    "with-a-repository": f"docker.io/library/safeops-testbed@{M_TB}",
    "trailing-newline": M_TB + "\n",
}


def _built_manifest(value) -> dict:
    entry = {"ref": "safeops-testbed:abc123", "index_digest": D_TB}
    if value is not _NO_MANIFEST:
        entry["manifest_digest"] = value
    return {"testbed": entry}


@pytest.mark.parametrize("name", sorted(MANIFEST_REFUSED))
def test_a_built_image_without_a_manifest_digest_of_its_own_refuses_the_whole_lock(
    root, name
) -> None:
    raw = observation(built=_built_manifest(MANIFEST_REFUSED[name]))
    with pytest.raises(ff.Integrity, match="has no manifest digest of its own"):
        ff.lock_from_observation(raw, ff.configured_pins(REPO))
    (root / ".safeops" / "images.json").write_bytes(raw)
    assert run(root, "image-lock") == ff.INTEGRITY, name
    assert not (root / fz.IMAGE_LOCK_PATH).exists(), name


def test_a_built_image_is_checked_by_its_index_digest_and_locked_at_its_manifest_digest() -> None:
    lock = fz.parse_image_lock(ff.lock_from_observation(observation(), ff.configured_pins(REPO)))
    assert lock["docker.io/library/safeops-testbed:abc123"] == M_TB != D_TB
    assert D_TB not in lock.values()
    # the pods' index digest is still what R-A checks: a running image at another digest refuses
    other = _bad(**{"docker.io/library/safeops-testbed:abc123": [f"safeops-testbed@{D_PG}"]})
    with pytest.raises(ff.Integrity, match="not running at its built digest"):
        ff.lock_from_observation(other, ff.configured_pins(REPO))


def test_the_lock_normalizes_references_as_the_node_inspection_does() -> None:
    lock = fz.parse_image_lock(ff.lock_from_observation(observation(), ff.configured_pins(REPO)))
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
        if argv == list(git_argv(root, "rev-parse", "HEAD")):  # OQ-13: the isolated form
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
        sub = argv[len(git_argv(root)) :]  # OQ-13: after the isolated prefix, exactly
        if argv[: len(git_argv(root))] == list(git_argv(root)) and sub[:2] == ["cat-file", "blob"]:
            if not sub[2].endswith(":config/topology.yaml"):
                return git_only(argv, **kw)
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


# === the M14 repair (decision 0051) ===============================================================
# --- item 1, MF-1: the platform versions in the live readers' form --------------------------------


@pytest.mark.parametrize(
    ("k8s", "kind"),
    [("1.37.0", "v0.33.0"), ("v1.37.0", "0.33.0"), ("1.37.0", "0.33.0")],
)
def test_freeze_refuses_platform_versions_the_live_readers_never_report(root, k8s, kind) -> None:
    locked(root)
    argv = ["freeze", "--provider-identity", IDENTITY, "--kubernetes-version", k8s]
    argv += ["--kind-version", kind, "--chaos-mesh-version", "2.8.8"]
    assert run(root, *argv) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


@pytest.mark.parametrize(
    "value",
    ["v1.37.0", "v1.37.0+k3s1", "v1.34.0-rc.1", "v1.37.0-gke.100+abc"],
)
def test_the_kubernetes_reader_forms_are_accepted(value) -> None:
    assert ff.platform_section(value, "v0.33.0", "2.8.8")["kubernetes_version"] == value


@pytest.mark.parametrize("value", ["v0.33.0", "v0.34.0-alpha.1"])
def test_the_kind_reader_forms_are_accepted(value) -> None:
    assert ff.platform_section("v1.37.0", value, "2.8.8")["kind_version"] == value


@pytest.mark.parametrize(
    "value",
    ["v1.37.٠", "v١.37.0", " v1.37.0", "v1.37.0 ", "V1.37.0", "v1.37", "v1.37.0\n", "vv1.37.0"],
)
def test_unicode_digits_spaces_and_other_shapes_are_refused(value) -> None:
    with pytest.raises(ff.Refused):
        ff.platform_section(value, "v0.33.0", "2.8.8")
    with pytest.raises(ff.Refused):
        ff.platform_section("v1.37.0", value.replace("37", "33"), "2.8.8")


def _hand_placed(root: Path, monkeypatch, k8s: str = "1.37.0", kind: str = "0.33.0") -> None:
    """A freeze written as if by hand with platform values in another form (the reader-form
    guard bypassed only for this fabrication)."""
    import re

    locked(root)
    monkeypatch.setattr(ff, "KUBERNETES_VERSION", re.compile(r".+"))
    monkeypatch.setattr(ff, "KIND_VERSION", re.compile(r".+"))
    argv = ["freeze", "--provider-identity", IDENTITY, "--kubernetes-version", k8s]
    assert run(root, *argv, "--kind-version", kind, "--chaos-mesh-version", "2.8.8") == ff.OK
    monkeypatch.undo()


def test_check_refuses_a_hand_placed_freeze_without_reader_forms(root, monkeypatch) -> None:
    _hand_placed(root, monkeypatch)
    assert run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60") == 0
    assert run(root, "check", clock=lambda: NOW) == ff.INTEGRITY


# --- item 1, N-7: check and freeze ------------------------------------------------------------


def test_check_with_a_freeze_and_no_lock_is_integrity_not_outstanding(root) -> None:
    locked(root)
    assert run(root, *freeze_args()) == ff.OK
    (root / fz.IMAGE_LOCK_PATH).unlink()
    assert run(root, "check", clock=lambda: NOW) == ff.INTEGRITY


def test_check_with_nothing_yet_is_still_outstanding(root) -> None:
    assert run(root, "check") == ff.OPERATOR


@pytest.mark.parametrize("entry", ["file", "dir", "symlink-root", "file-root"])
def test_freeze_refuses_once_the_qualification_root_holds_anything(root, tmp_path, entry) -> None:
    locked(root)
    with (root / ".gitignore").open(
        "a"
    ) as f:  # ignored, as in the repository: the tree stays clean
        f.write("data/qualification/\n")
    git(root, "commit", "-q", "-am", "ignore the qualification root")
    qroot = root.joinpath(*prod.QUALIFICATION_SUBDIR)
    qroot.parent.mkdir(parents=True, exist_ok=True)
    if entry == "file":
        qroot.mkdir()
        (qroot / ("a" * 64)).write_text("x")
    elif entry == "dir":
        (qroot / ("a" * 64)).mkdir(parents=True)
    elif entry == "symlink-root":
        (tmp_path / "q").mkdir()
        qroot.symlink_to(tmp_path / "q")
    else:
        qroot.write_text("x")
    assert run(root, *freeze_args()) == ff.REFUSED
    assert not (cdir(root) / "freeze.json").exists()


def test_freeze_proceeds_with_an_empty_qualification_root(root) -> None:
    locked(root)
    root.joinpath(*prod.QUALIFICATION_SUBDIR).mkdir(parents=True)
    assert run(root, *freeze_args()) == ff.OK


# --- item 1, N-8: no intermediate symlink is ever followed ----------------------------------------


@pytest.mark.parametrize("link", ["data", "data/campaign"])
def test_a_symlinked_intermediate_directory_is_refused(root, tmp_path, link) -> None:
    locked(root)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (root / link).parent.mkdir(parents=True, exist_ok=True)
    (root / link).symlink_to(target)
    for argv in (
        freeze_args(),
        ["capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60.00"],
    ):
        assert run(root, *argv) == ff.REFUSED
    assert list(target.rglob("*")) == []


def test_the_walk_creates_plain_directories_and_writes_once(tmp_path) -> None:
    d = tmp_path / "data" / "campaign" / "m14"
    ff.write_once(d, "x.json", b"{}\n", create=True, root=tmp_path)
    assert (d / "x.json").read_bytes() == b"{}\n"
    for p in (tmp_path / "data", tmp_path / "data" / "campaign", d):
        assert p.is_dir() and not p.is_symlink()
    with pytest.raises(ff.Refused):
        ff.write_once(d, "x.json", b"other\n", create=True, root=tmp_path)
    with pytest.raises(ff.Refused):
        ff.write_once(tmp_path / "data", "y", b"", create=True)  # no root, no creation
    with pytest.raises(ff.Refused):
        ff.write_once(tmp_path.parent / "outside", "y", b"", create=True, root=tmp_path)


# --- OQ-13: the freeze's own git reads are isolated as the readers' are ---------------------------


def test_the_freezes_git_reads_are_fixed_to_the_repository(root, monkeypatch) -> None:
    from safeops.experiment import source_tree as st

    locked(root)
    seen = []

    def recording(argv, **kw):
        seen.append((list(argv), kw.get("env")))
        return git_only(argv, **kw)

    monkeypatch.setenv("GIT_DIR", str(root / "nowhere"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(root / "nowhere-index"))
    assert run(root, *freeze_args(), runner=recording) == ff.OK
    reads = [(a, env) for a, env in seen if a[0] == "git"]
    assert any("cat-file" in a for a, _ in reads) and any("rev-parse" in a for a, _ in reads)
    for argv, env in reads:
        assert argv[: len(git_argv(root))] == list(git_argv(root)), argv
        assert env is not None and not set(env) & set(st.LOCATION_VARIABLES), argv


# --- N-9 (the owner's approval, readings R-A and R-B) ---------------------------------------------

PIN_KEY, PIN_DIGEST = next(iter(ff.configured_pins(REPO).items()))  # the real postgres_image
D_LG = "sha256:" + "e5" * 32
BARE = "sha256:" + "31" * 32  # postgres's local config id (not its manifest digest)
IMPORT = "docker.io/library/import-2026-12-05"
M11D_RUNNING = {  # the recorded M11D observation's shape, with synthetic digests
    "docker.io/library/safeops-loadgen:f293f5994357": [f"{IMPORT}@{D_LG}"],
    "docker.io/library/safeops-testbed:abc123": [f"{IMPORT}@{D_TB}"],
    "ghcr.io/chaos-mesh/chaos-coredns:v0.2.8": [f"ghcr.io/chaos-mesh/chaos-coredns@{D_PG}"],
    "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8": [f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}"],
    "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": [f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}"],
    BARE: [f"docker.io/library/postgres@{PIN_DIGEST}"],
}
M_LG = "sha256:" + "8c" * 32  # loadgen's manifest digest (IMAGEFIX-1)
CFG_LG = "sha256:" + "9d" * 32  # the built images' local config ids (bare rows on the node)
CFG_TB = "sha256:" + "0e" * 32
M11D_BUILT = {
    "loadgen": {
        "ref": "safeops-loadgen:f293f5994357",
        "index_digest": D_LG,
        "manifest_digest": M_LG,
    },
    "testbed": {"ref": "safeops-testbed:abc123", "index_digest": D_TB, "manifest_digest": M_TB},
}
M11D_LOCK = {
    "docker.io/library/safeops-loadgen:f293f5994357": M_LG,
    "docker.io/library/safeops-testbed:abc123": M_TB,
    "ghcr.io/chaos-mesh/chaos-coredns:v0.2.8": D_PG,
    "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8": D_DM,
    "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": D_CM,
    PIN_KEY: PIN_DIGEST,
}


def m11d(**change) -> bytes:
    running = json.loads(json.dumps(M11D_RUNNING))
    built = json.loads(json.dumps(M11D_BUILT))
    for key, value in change.items():
        if key == "built":
            built = value
        elif value is None:
            running.pop(key)
        else:
            running[key] = value
    return observation(running, built)


def test_the_pin_is_the_configured_digest_pinned_postgres() -> None:
    assert PIN_KEY == "docker.io/library/postgres:16-alpine"
    assert PIN_DIGEST.startswith("sha256:") and len(PIN_DIGEST) == 71


def test_the_recorded_m11d_observation_shape_locks_every_running_image(root) -> None:
    (root / ".safeops" / "images.json").write_bytes(m11d())
    assert run(root, "image-lock") == ff.OK
    raw = (root / fz.IMAGE_LOCK_PATH).read_bytes()
    assert fz.parse_image_lock(raw) == M11D_LOCK
    assert raw == fz.canonical_bytes({"images": M11D_LOCK, "schema_version": 1})


def test_the_bare_id_is_not_required_to_equal_the_manifest_digest() -> None:
    assert BARE != PIN_DIGEST
    lock = fz.parse_image_lock(ff.lock_from_observation(m11d(), {PIN_KEY: PIN_DIGEST}))
    assert lock[PIN_KEY] == PIN_DIGEST and BARE not in lock


N9_REFUSED = {
    # R-A
    "built-third-repository": m11d(
        **{"docker.io/library/safeops-testbed:abc123": [f"docker.io/library/other@{D_TB}"]}
    ),
    "built-import-wrong-digest": m11d(
        **{"docker.io/library/safeops-testbed:abc123": [f"{IMPORT}@{D_LG}"]}
    ),
    "built-import-and-own-two-digests": m11d(
        **{
            "docker.io/library/safeops-testbed:abc123": [
                f"{IMPORT}@{D_TB}",
                f"docker.io/library/safeops-testbed@{D_LG}",
            ]
        }
    ),
    "non-built-import-form": m11d(**{"ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": [f"{IMPORT}@{D_CM}"]}),
    "import-latest": m11d(
        **{"docker.io/library/safeops-testbed:abc123": [f"docker.io/library/import-latest@{D_TB}"]}
    ),
    "import-month-13": m11d(
        **{
            "docker.io/library/safeops-testbed:abc123": [
                f"docker.io/library/import-2026-13-05@{D_TB}"
            ]
        }
    ),
    "import-one-digit-day": m11d(
        **{
            "docker.io/library/safeops-testbed:abc123": [
                f"docker.io/library/import-2026-12-5@{D_TB}"
            ]
        }
    ),
    "import-other-registry": m11d(
        **{
            "docker.io/library/safeops-testbed:abc123": [
                f"quay.io/library/import-2026-12-05@{D_TB}"
            ]
        }
    ),
    # R-B
    "bare-wrong-digest": m11d(**{BARE: [f"docker.io/library/postgres@{D_PG}"]}),
    "bare-zero-matches-repository": m11d(**{BARE: [f"docker.io/library/mysql@{PIN_DIGEST}"]}),
    "bare-two-digests": m11d(
        **{BARE: [f"docker.io/library/postgres@{PIN_DIGEST}", f"docker.io/library/postgres@{D_PG}"]}
    ),
    "bare-one-digest-conflicting-repositories": m11d(
        **{BARE: [f"docker.io/library/postgres@{PIN_DIGEST}", f"docker.io/library/pg@{PIN_DIGEST}"]}
    ),
    "bare-no-image-id": m11d(**{BARE: []}),
    "bare-unreadable-image-id": m11d(**{BARE: ["docker.io/library/postgres"]}),
    "bare-short": m11d(**{"sha256:" + "31" * 31: [f"docker.io/library/postgres@{PIN_DIGEST}"]}),
    "bare-and-tagged-same-key": m11d(
        **{"postgres:16-alpine": [f"docker.io/library/postgres@{PIN_DIGEST}"]}
    ),
    "bare-uppercase": m11d(**{"sha256:" + "AB" * 32: [f"docker.io/library/postgres@{PIN_DIGEST}"]}),
}


@pytest.mark.parametrize("name", sorted(N9_REFUSED))
def test_every_n9_contradiction_refuses_the_whole_lock(root, name) -> None:
    (root / ".safeops" / "images.json").write_bytes(N9_REFUSED[name])
    assert run(root, "image-lock") == ff.INTEGRITY, name
    assert not (root / fz.IMAGE_LOCK_PATH).exists(), name


def test_every_existing_chart_image_refusal_still_holds_on_the_m11d_shape(root) -> None:
    """The chart images keep their repository protection exactly (R-A applies to built images
    only): another repository, a digest-pinned key, two digests, an unreadable id."""
    chart = "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8"
    for running in (
        {chart: [f"ghcr.io/chaos-mesh/chaos-mesh@{D_DM}"]},
        {chart: [f"docker.io/library/chaos-daemon@{D_DM}"]},
        {f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}": [f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}"]},
        {
            chart: [
                f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}",
                f"ghcr.io/chaos-mesh/chaos-daemon@{D_CM}",
            ]
        },
        {chart: ["ghcr.io/chaos-mesh/chaos-daemon"]},
        {chart: []},
        {"quay.io/prometheus/prometheus:v3.16.0": [f"quay.io/prometheus/alertmanager@{D_PG}"]},
    ):
        (root / ".safeops" / "images.json").write_bytes(m11d(**running))
        assert run(root, "image-lock") == ff.INTEGRITY, running
        assert not (root / fz.IMAGE_LOCK_PATH).exists(), running


def test_several_matching_pins_refuse_the_whole_lock() -> None:
    pins = {PIN_KEY: PIN_DIGEST, "docker.io/library/postgres:16": PIN_DIGEST}
    with pytest.raises(ff.Integrity, match="matches 2 configured"):
        ff.lock_from_observation(m11d(), pins)
    with pytest.raises(ff.Integrity, match="no configured digest-pinned image"):
        ff.lock_from_observation(m11d(), {})


@pytest.mark.parametrize(
    "pin",
    [
        "postgres:16-alpine",  # not digest-pinned
        "postgres@" + "sha256:" + "1d" * 32,  # no tag
        "postgres:16-alpine@sha512:" + "1d" * 64,
        "postgres:16-alpine@sha256:" + "1d" * 31,
        "",
    ],
)
def test_a_pin_that_is_not_tagged_and_digest_pinned_refuses_the_whole_lock(root, pin) -> None:
    text = (root / "config" / "cluster.yaml").read_text()
    lines = [
        f"postgres_image: {pin!r}" if line.startswith("postgres_image:") else line
        for line in text.splitlines()
    ]
    (root / "config" / "cluster.yaml").write_text("\n".join(lines) + "\n")
    (root / ".safeops" / "images.json").write_bytes(m11d())
    assert run(root, "image-lock") == ff.INTEGRITY
    assert not (root / fz.IMAGE_LOCK_PATH).exists()


@pytest.mark.parametrize("damage", ["missing", "unreadable", "no-key"])
def test_a_missing_or_unreadable_pin_refuses_the_whole_lock(root, damage) -> None:
    path = root / "config" / "cluster.yaml"
    if damage == "missing":
        path.unlink()
    elif damage == "unreadable":
        path.write_text(":\n  - [unbalanced\n")
    else:
        text = path.read_text()
        path.write_text("".join(ln for ln in text.splitlines(True) if "postgres_image" not in ln))
    (root / ".safeops" / "images.json").write_bytes(observation())  # needs no pin, still refused
    assert run(root, "image-lock") == ff.INTEGRITY
    assert not (root / fz.IMAGE_LOCK_PATH).exists()


def test_two_pins_sharing_a_lock_key_are_refused() -> None:
    with pytest.raises(ValueError, match="share a lock key"):
        prod.digest_pinned_locks(
            f"postgres:16@{PIN_DIGEST}", f"docker.io/library/postgres:16@{D_PG}"
        )


# --- N-12 and N-9 together: the tool's outputs through campaign admission, with the real readers'
# output forms (S4-N1) and containerd's digest-pull listing ---------------------------------------

_INDEX = "application/vnd.oci.image.index.v1+json"
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def ctr_row(ref: str, digest: str, kind: str = _INDEX) -> str:
    """One `ctr images list` row: REF TYPE DIGEST SIZE PLATFORMS LABELS."""
    return f"{ref} {kind} {digest} 1 MiB linux/arm64 -\n"


# A kind-loaded archive, as live step 2 listed it (IMAGEFIX-1): kind's import row carries the
# index digest the pods report; the tag row and the bare config-id row carry the index's manifest.
CTR_DIGEST_PULL = "REF TYPE DIGEST SIZE PLATFORMS LABELS\n" + "".join(
    ctr_row(*row)
    for row in (
        (f"{IMPORT}@{D_LG}", D_LG),
        ("docker.io/library/safeops-loadgen:f293f5994357", M_LG, _MANIFEST),
        (CFG_LG, M_LG, _MANIFEST),
        (f"{IMPORT}@{D_TB}", D_TB),
        ("docker.io/library/safeops-testbed:abc123", M_TB, _MANIFEST),
        (CFG_TB, M_TB, _MANIFEST),
        ("ghcr.io/chaos-mesh/chaos-coredns:v0.2.8", D_PG),
        (f"ghcr.io/chaos-mesh/chaos-coredns@{D_PG}", D_PG),
        ("ghcr.io/chaos-mesh/chaos-daemon:v2.8.8", D_DM),
        ("ghcr.io/chaos-mesh/chaos-mesh:v2.8.8", D_CM),
        (f"docker.io/library/postgres@{PIN_DIGEST}", PIN_DIGEST),  # tag-removed (digest pull)
        (BARE, PIN_DIGEST),  # the local config id
    )
)
CTR_CONTAINERS = """CONTAINER IMAGE RUNTIME
{a} ghcr.io/chaos-mesh/chaos-mesh:v2.8.8 io.containerd.runc.v2
{b} ghcr.io/chaos-mesh/chaos-daemon:v2.8.8 io.containerd.runc.v2
""".format(a="a" * 64, b="b" * 64)
CTR_TASKS = """TASK PID STATUS
{a} 101 RUNNING
{b} 102 RUNNING
""".format(a="a" * 64, b="b" * 64)


def _reader_platform(monkeypatch) -> dict[str, str]:
    """The platform section exactly as the live readers parse it (fake process outputs only)."""
    import safeops.cluster as cluster

    class FakeKubectl:
        def __init__(self, cfg, phase, *a, **k):
            pass

        def read(self, *args):
            assert args == ("version", "-o", "json")
            return json.dumps({"serverVersion": {"gitVersion": "v1.37.0"}})

    monkeypatch.setattr(cluster, "Kubectl", FakeKubectl)

    class Stub:
        cfg = None

        @staticmethod
        def _run(argv, **kw):
            assert argv == ["kind", "version"]
            return subprocess.CompletedProcess(argv, 0, "kind v0.33.0 go1.27.0 darwin/arm64\n", "")

    from safeops.environment.node import normalize_image_ref

    containers = prod.parse_ctr_containers(CTR_CONTAINERS, normalize_image_ref)
    return {
        "kubernetes_version": prod.LiveReaders.kubernetes_version(Stub()),
        "kind_version": prod.LiveReaders.kind_version(Stub()),
        "chaos_mesh_version": prod.running_chaos_mesh_version(
            containers, prod.parse_ctr_tasks(CTR_TASKS)
        ),
    }


def _node_images(listing: str, refs) -> dict[str, str]:
    from safeops.environment.node import normalize_image_ref

    found = prod.parse_ctr_images(listing, normalize_image_ref)
    return prod.pick_locked_images(found, tuple(sorted(refs)), prod.digest_pinned_locks(
        f"postgres:16-alpine@{PIN_DIGEST}"
    ))  # fmt: skip


def _campaign_decision(root: Path, platform: dict, images: dict):
    from m14b2_fakes import AnchoredLog

    read = fz.read_freeze(cdir(root))
    freeze = fz.parse_freeze(read.raw)
    head = git(root, "rev-parse", "HEAD").strip()
    log = AnchoredLog(read.sha256, commit=head)
    rid = log.reserve()
    proofs = read_capacity_proofs(cdir(root))
    evidence = {
        "format": "safeops-m14-admission-evidence",
        "format_version": 1,
        "source": observe_checkout(root, runner=git_only).source_section(),
        "surface": observe_files(root, tuple(sorted(freeze.surface))),
        "image_lock": fz.parse_image_lock((root / fz.IMAGE_LOCK_PATH).read_bytes()),
        "images": images,
        "platform": platform,
        "config": observe_files(root, fz.FROZEN_CONFIG_PATHS),
        "cluster_credentials": credentials(now=NOW),
        "provider": current_provider_section(proofs, {"ANTHROPIC_API_KEY": "synthetic"}),
    }
    return ad.evaluate_campaign_admission(
        log.state(),
        rid,
        campaign_dir=cdir(root),
        evidence=evidence,
        capacity_proofs=proofs,
        now=NOW,
    )


def _m11d_frozen(root: Path, monkeypatch, *, hand_placed: bool = False) -> None:
    (root / ".safeops" / "images.json").write_bytes(m11d())
    if hand_placed:
        _hand_placed(root, monkeypatch)
    else:
        locked(root)
    assert run(root, "capacity-proof", "--provider-identity", IDENTITY, "--capacity-usd", "60") == 0
    if not hand_placed:
        assert run(root, *freeze_args()) == ff.OK


def test_n12_the_tools_outputs_pass_campaign_admission_with_the_real_reader_forms(
    root, monkeypatch
) -> None:
    _m11d_frozen(root, monkeypatch)
    platform = _reader_platform(monkeypatch)
    assert platform == {
        "kubernetes_version": "v1.37.0",
        "kind_version": "v0.33.0",
        "chaos_mesh_version": "2.8.8",
    }
    images = _node_images(CTR_DIGEST_PULL, M11D_LOCK)
    assert images == M11D_LOCK  # N-9: postgres found through its tag-removed digest row
    assert _campaign_decision(root, platform, images).failures == ()


def test_n12_a_hand_placed_freeze_in_another_form_fails_the_platform_condition(
    root, monkeypatch
) -> None:
    _m11d_frozen(root, monkeypatch, hand_placed=True)
    platform = _reader_platform(monkeypatch)
    decision = _campaign_decision(root, platform, _node_images(CTR_DIGEST_PULL, M11D_LOCK))
    reasons = {(f.check, f.reason) for f in decision.failures}
    assert reasons == {(ad.Check.PLATFORM, ad.Reason.PLATFORM_VERSION_MISMATCH)}


def test_n9_a_node_without_the_pinned_digest_row_is_image_evidence_missing(
    root, monkeypatch
) -> None:
    _m11d_frozen(root, monkeypatch)
    listing = "".join(
        ln
        for ln in CTR_DIGEST_PULL.splitlines(True)
        if not ln.startswith("docker.io/library/postgres@")
    )
    images = _node_images(listing, M11D_LOCK)
    assert PIN_KEY not in images
    decision = _campaign_decision(root, _reader_platform(monkeypatch), images)
    assert {(f.check, f.reason, f.item) for f in decision.failures} == {
        (ad.Check.IMAGES, ad.Reason.IMAGE_EVIDENCE_MISSING, PIN_KEY)
    }


def test_n9_a_pinned_digest_row_reporting_another_digest_is_a_mismatch(root, monkeypatch) -> None:
    _m11d_frozen(root, monkeypatch)
    listing = CTR_DIGEST_PULL.replace(
        ctr_row(f"docker.io/library/postgres@{PIN_DIGEST}", PIN_DIGEST),
        ctr_row(f"docker.io/library/postgres@{PIN_DIGEST}", D_PG),
    )
    decision = _campaign_decision(
        root, _reader_platform(monkeypatch), _node_images(listing, M11D_LOCK)
    )
    assert {(f.check, f.reason, f.item) for f in decision.failures} == {
        (ad.Check.IMAGES, ad.Reason.IMAGE_DIGEST_MISMATCH, PIN_KEY)
    }


# --- IMAGEFIX-1: the live step-3 shape (decision 0051) --------------------------------------------
# Live step 2's node listing, row for row in its shape (types, sizes, platforms, labels; kind's own
# import rows without a registry), with synthetic digests, and the observation bootstrap wrote
# beside it: seven running images. The old lock (index digests) matched 5 of 7 of them.

D_PR = "sha256:" + "f7" * 32  # prometheus, an OCI index pulled by tag
D_KN = "sha256:" + "a8" * 32  # kind's own images
D_KP = "sha256:" + "b9" * 32
D_PA = "sha256:" + "ca" * 32
D_NODE = "sha256:" + "db" * 32  # one of the node image's own import rows
LIVE_IMPORT = "docker.io/library/import-2026-12-28"
LG = "docker.io/library/safeops-loadgen:f293f5994357"
TB = "docker.io/library/safeops-testbed:abc123"
LIVE_RUNNING = {
    LG: [f"{LIVE_IMPORT}@{D_LG}"],
    TB: [f"{LIVE_IMPORT}@{D_TB}"],
    "ghcr.io/chaos-mesh/chaos-coredns:v0.2.8": [f"ghcr.io/chaos-mesh/chaos-coredns@{D_PG}"],
    "ghcr.io/chaos-mesh/chaos-daemon:v2.8.8": [f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}"],
    "ghcr.io/chaos-mesh/chaos-mesh:v2.8.8": [f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}"],
    "quay.io/prometheus/prometheus:v3.16.0": [f"quay.io/prometheus/prometheus@{D_PR}"],
    BARE: [f"docker.io/library/postgres@{PIN_DIGEST}"],
}
_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
_V2 = "application/vnd.docker.distribution.manifest.v2+json"
_MANAGED = "io.cri-containerd.image=managed"
_PINNED = _MANAGED + ",io.cri-containerd.pinned=pinned"
_MULTI = "linux/amd64,linux/arm64"
_ARM = "linux/arm64"
_KINDNET = "docker.io/kindest/kindnetd:v20260820-69b56db7"


def _live_row(ref: str, kind: str, digest: str, size: str, platforms: str, labels: str) -> str:
    return f"{ref} {kind} {digest} {size} {platforms} {labels}\n"


CTR_LIVE_STEP_2 = "REF TYPE DIGEST SIZE PLATFORMS LABELS\n" + "".join(
    _live_row(*row)
    for row in (
        (_KINDNET, _INDEX, D_KN, "34.0 MiB", _MULTI, _MANAGED),
        (
            f"docker.io/library/postgres@{PIN_DIGEST}",
            _INDEX,
            PIN_DIGEST,
            "108.8 MiB",
            _MULTI,
            _MANAGED,
        ),
        (LG, _MANIFEST, M_LG, "41.7 MiB", _ARM, _MANAGED),
        (TB, _MANIFEST, M_TB, "46.5 MiB", _ARM, _MANAGED),
        ("ghcr.io/chaos-mesh/chaos-coredns:v0.2.8", _LIST, D_PG, "12.4 MiB", _MULTI, _MANAGED),
        (f"ghcr.io/chaos-mesh/chaos-coredns@{D_PG}", _LIST, D_PG, "12.4 MiB", _MULTI, _MANAGED),
        ("ghcr.io/chaos-mesh/chaos-daemon:v2.8.8", _LIST, D_DM, "179.0 MiB", _MULTI, _MANAGED),
        (f"ghcr.io/chaos-mesh/chaos-daemon@{D_DM}", _LIST, D_DM, "179.0 MiB", _MULTI, _MANAGED),
        ("ghcr.io/chaos-mesh/chaos-mesh:v2.8.8", _LIST, D_CM, "24.8 MiB", _MULTI, _MANAGED),
        (f"ghcr.io/chaos-mesh/chaos-mesh@{D_CM}", _LIST, D_CM, "24.8 MiB", _MULTI, _MANAGED),
        (f"import-2026-08-26@{D_NODE}", _INDEX, D_NODE, "56.4 MiB", "linux/arm64", _PINNED),
        (f"import-2026-12-28@{D_TB}", _INDEX, D_TB, "46.5 MiB", "linux/arm64", _MANAGED),
        (f"import-2026-12-28@{D_LG}", _INDEX, D_LG, "41.7 MiB", "linux/arm64", _MANAGED),
        ("quay.io/prometheus/prometheus:v3.16.0", _INDEX, D_PR, "101.8 MiB", _MULTI, _MANAGED),
        (f"quay.io/prometheus/prometheus@{D_PR}", _INDEX, D_PR, "101.8 MiB", _MULTI, _MANAGED),
        ("registry.k8s.io/kube-proxy:v1.37.0", _V2, D_KP, "80.6 MiB", "linux/arm64", _MANAGED),
        ("registry.k8s.io/pause:3.10", _LIST, D_PA, "261.7 KiB", _MULTI, _PINNED),
        (CFG_LG, _MANIFEST, M_LG, "41.7 MiB", "linux/arm64", _MANAGED),
        (BARE, _INDEX, PIN_DIGEST, "108.8 MiB", _MULTI, _MANAGED),
        (CFG_TB, _MANIFEST, M_TB, "46.5 MiB", "linux/arm64", _MANAGED),
    )
)


def test_the_live_step_3_shape_finds_all_seven_locked_images_at_their_lock_digests() -> None:
    raw = observation(LIVE_RUNNING, M11D_BUILT)
    lock = fz.parse_image_lock(ff.lock_from_observation(raw, {PIN_KEY: PIN_DIGEST}))
    assert len(lock) == 7
    picked = _node_images(CTR_LIVE_STEP_2, lock)
    assert picked == lock  # 7 of 7: what admission, the rebuild check and quarantine compare
    assert (picked[LG], picked[TB]) == (M_LG, M_TB)
    # the index digests the pods report (the old lock value) are not what the tag rows carry
    index_lock = {**lock, LG: D_LG, TB: D_TB}
    found = _node_images(CTR_LIVE_STEP_2, index_lock)
    assert {k for k in lock if found[k] != index_lock[k]} == {LG, TB}  # the old 5 of 7
