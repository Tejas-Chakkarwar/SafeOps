"""M14B-3b-2b-1 Repair 1 (review finding F-01): canaries for the offline filesystem guard
(tests/offline_fs_guard.py) and its exact-root registration.

Every path here is synthetic and lives under this test's own tmp_path, except HR-3's, which names
a file that does not exist inside this repository's own `.safeops/` and is refused before the
operating system is asked. The guard's effect is exercised by real opens (builtin `open`,
`pathlib`, `os.open` with and without `dir_fd`, bytes paths), never by inspecting its tables only.
Child-process canaries run tests/offline_guard_probes.py in a separate `python -m pytest`, so a
failure the guard must cause is observed as that child's failure.

No canary here is ever skipped (Repair 2, F-R1): this module can only be collected by an offline
run (the live selector is honored for tests/cluster only), and an offline run needs an active
guard, so an inactive guard fails these canaries instead of hiding them."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import offline_fs_guard as fs_guard
import pytest

from safeops.cluster import Phase, kubeconfig_for, reader_credential

REPO_ROOT = Path(__file__).resolve().parent.parent
PROBES = Path(__file__).resolve().with_name("offline_guard_probes.py")
META = json.dumps({"issued_at": 1_800_000_000, "expires_at": 1_800_604_800, "synthetic": True})


def _refused(path, mode: str = "r") -> list[str]:
    """Open `path`; return the guard refusals it caused (and require that it raised)."""
    with fs_guard.observe_refusals() as seen, pytest.raises(fs_guard.GuardRefusal):
        open(path, mode).close()
    return seen.refusals


def _decoy(tmp_path: Path, where: str, name: str = "decoy.token.json") -> Path:
    """A synthetic credential-named file in an UNREGISTERED `.safeops` directory (written while
    briefly registered, so the guard itself is never bypassed)."""
    state = tmp_path / where / ".safeops"
    with fs_guard.synthetic_state(state, owner=tmp_path):
        (state / name).write_text(META)
    return state / name


def _child(tmp_path: Path, *nodes: str, **env: str) -> subprocess.CompletedProcess:
    run_env = {k: v for k, v in os.environ.items() if k != "SAFEOPS_CLUSTER_TESTS"}
    run_env.update(env, PYTHONDONTWRITEBYTECODE="1")
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly"]
    cmd += [f"--basetemp={tmp_path / 'child-basetemp'}"]
    cmd += [f"{PROBES}::{n}" for n in nodes]
    return subprocess.run(
        cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=300, env=run_env, check=False
    )


# --- 8D: active before SafeOps is imported ------------------------------------------------------


def test_the_guard_is_installed_before_any_safeops_module() -> None:
    s = fs_guard.state()
    assert s.installed and s.active
    assert fs_guard.inactive_reason() is None and s.failure is None and not s.live_selector
    assert s.mode == "offline"  # decided from this run's selection before collection
    assert s.preloaded == ()  # no SafeOps module existed when conftest installed it
    assert os.open.__wrapped__ is not None and os.open in os.supports_dir_fd


@pytest.mark.parametrize("at", ["collect", "setup"])
def test_an_attempt_during_collection_or_fixture_setup_fails_the_run(tmp_path, at) -> None:
    decoy = _decoy(tmp_path, "disposable-repo")
    result = tmp_path / "result.txt"
    proc = _child(
        tmp_path,
        "test_probe_swallowed_attempt",
        SAFEOPS_FS_GUARD_PROBE=str(decoy),
        SAFEOPS_FS_GUARD_PROBE_AT=at,
        SAFEOPS_FS_GUARD_RESULT=str(result),
    )
    assert result.read_text() == f"{at}:refused\n"  # refused, and no content returned
    assert proc.returncode == 1, proc.stdout[-2000:]
    assert "unobserved 1" in proc.stdout
    assert decoy.stat().st_size == len(META)  # unchanged (stat only)


# --- 8A / 8C: the negative canary; a swallowed refusal still fails ------------------------------


def test_negative_canary_a_swallowed_read_is_refused_and_fails_the_test(tmp_path) -> None:
    decoy = _decoy(tmp_path, "disposable-repo", "safeops-reader.token.json")
    result = tmp_path / "result.txt"
    proc = _child(
        tmp_path,
        "test_probe_swallowed_attempt",
        SAFEOPS_FS_GUARD_PROBE=str(decoy),
        SAFEOPS_FS_GUARD_RESULT=str(result),
    )
    assert result.read_text() == "call:refused\n"
    assert proc.returncode == 1, proc.stdout[-2000:]
    assert "offline filesystem guard: refused (not observed by the test)" in proc.stdout
    assert "disposable-repo/.safeops/safeops-reader.token.json" in proc.stdout
    assert "1 passed, 1 error" in proc.stdout  # the body "passed"; the guard failed the test


def test_the_same_probe_without_an_attempt_passes(tmp_path) -> None:
    proc = _child(tmp_path, "test_probe_swallowed_attempt")
    assert proc.returncode == 0, proc.stdout[-2000:]


# --- 8B / HR-1 / HR-12: an explicitly registered synthetic root works ---------------------------


def test_hr1_a_registered_synthetic_state_is_permitted(tmp_path, synthetic_state) -> None:
    with fs_guard.observe_refusals() as seen:
        (synthetic_state / "x.token.json").write_text(META)
        assert Path(synthetic_state / "x.token.json").read_text() == META
        fd = os.open(synthetic_state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.close(os.open("x.token.json", os.O_RDONLY, dir_fd=fd))
        finally:
            os.close(fd)
        with open(os.fsencode(synthetic_state / "x.token.json"), "rb") as f:
            assert f.read() == META.encode()
    assert seen.refusals == []


def test_hr12_the_production_credential_reader_consumes_the_registered_root(
    tmp_path, synthetic_state
) -> None:
    from tests.conftest import scratch_cluster_config

    cfg = scratch_cluster_config(synthetic_state)
    cfg.reader_kubeconfig_path.write_text("synthetic, not a credential")
    cfg.reader_token_meta_path.write_text(json.dumps({"expires_at": 2**40}))
    sibling = _decoy(tmp_path, "sibling", cfg.reader_token_meta_path.name)
    with fs_guard.observe_refusals() as seen:
        assert reader_credential(cfg) == cfg.reader_kubeconfig_path
        assert kubeconfig_for(cfg, Phase.READER) == cfg.reader_kubeconfig_path
    assert seen.refusals == []  # only the registered root was touched; never the sibling
    assert sibling.stat().st_size == len(META)  # untouched (stat only; reading it is HR-2's)


# --- HR-2 / HR-3 / HR-11: unregistered `.safeops` directories are refused everywhere ------------


def test_hr2_an_unregistered_sibling_under_the_same_parent_is_refused(
    tmp_path, synthetic_state
) -> None:
    sibling = tmp_path / "sibling" / ".safeops"
    sibling.mkdir(parents=True)
    (synthetic_state / "x.token.json").write_text(META)
    assert len(_refused(sibling / "x.token.json", "w")) == 1
    assert not (sibling / "x.token.json").exists()  # refused before the OS created anything
    assert len(_refused(_decoy(tmp_path, "other"))) == 1


def test_hr3_the_repository_local_state_is_refused_and_cannot_be_claimed(tmp_path) -> None:
    canary = REPO_ROOT / ".safeops" / "repair1-hr3-canary-does-not-exist.token.json"
    refusals = _refused(canary)
    assert len(refusals) == 1 and "repair1-hr3-canary" in refusals[0]
    with pytest.raises(ValueError):
        fs_guard.claim_synthetic_state(REPO_ROOT / ".safeops", owner=REPO_ROOT)
    # a disposable "clone" inside a temporary directory is no exemption either
    assert len(_refused(_decoy(tmp_path, "clone-under-tmp"))) == 1


def test_hr11_there_is_no_blanket_temporary_directory_exemption(tmp_path) -> None:
    unclaimed = tmp_path / ".safeops"  # directly under this test's own tmp_path, not claimed
    unclaimed.mkdir()
    assert len(_refused(unclaimed / "x.token.json", "w")) == 1
    assert len(_refused(unclaimed / "kubeconfig", "w")) == 1
    basetemp = tmp_path.parent
    for state, owner in (
        (tmp_path / "state", tmp_path),  # not named .safeops
        (tmp_path, tmp_path.parent),  # the owner itself is no claim
        (basetemp / ".safeops", basetemp),  # basetemp is no owner
        (tmp_path / "a" / ".safeops", tmp_path / "a"),  # owner must be the test's tmp_path
    ):
        with pytest.raises(ValueError):
            fs_guard.claim_synthetic_state(state, owner=owner)
    assert fs_guard.claimed_paths() == []


# --- HR-4 / HR-5 / HR-10: spellings, prefixes and symlinks cannot borrow a registration ---------


def test_hr4_a_similarly_named_sibling_cannot_use_string_prefix_matching(tmp_path) -> None:
    fs_guard.claim_synthetic_state(tmp_path / "a" / ".safeops", owner=tmp_path)
    for prefixed in ("ab", "a.bak", "a-"):
        assert len(_refused(_decoy(tmp_path, prefixed))) == 1
    # a `.safeops` whose path string starts with the registered one (nested below it) is another
    # directory: identity, not prefix, decides
    assert len(_refused(_decoy(tmp_path, "a/.safeops/nested"))) == 1


def test_hr5_relative_and_normalized_spellings_stay_inside_their_boundary(
    tmp_path, synthetic_state, monkeypatch
) -> None:
    (synthetic_state / "x.token.json").write_text(META)
    decoy = _decoy(tmp_path, "sib")
    monkeypatch.chdir(tmp_path)
    with fs_guard.observe_refusals() as seen:
        open(".safeops/x.token.json").close()
        open("./sib/../.safeops//x.token.json").close()
    assert seen.refusals == []
    for spelling in (
        "sib/.safeops/decoy.token.json",
        ".safeops/../sib/.safeops/decoy.token.json",
        "./sib/./.safeops//decoy.token.json",
        str(tmp_path / ".safeops" / ".." / "sib" / ".safeops" / "decoy.token.json"),
        os.fsencode("sib/.safeops/decoy.token.json"),
        Path("sib") / ".safeops" / "decoy.token.json",
    ):
        assert len(_refused(spelling)) == 1, spelling
    if (tmp_path / "SIB" / ".SAFEOPS").exists():  # a case-insensitive filesystem: same directory
        assert len(_refused("SIB/.SAFEOPS/DECOY.TOKEN.JSON")) == 1
    fd = os.open(decoy.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with fs_guard.observe_refusals() as seen, pytest.raises(fs_guard.GuardRefusal):
            os.open("decoy.token.json", os.O_RDONLY, dir_fd=fd)
    finally:
        os.close(fd)
    assert len(seen.refusals) == 1 and "os.open(dir_fd)" in seen.refusals[0]


def test_hr10_symlink_aliases_cannot_become_an_exemption(tmp_path, synthetic_state) -> None:
    decoy = _decoy(tmp_path, "sib")
    (synthetic_state / "alias.token.json").symlink_to(decoy)  # file alias inside a claimed root
    assert len(_refused(synthetic_state / "alias.token.json")) == 1
    (tmp_path / "dirlink").symlink_to(decoy.parent)  # a directory alias of an unclaimed root
    assert len(_refused(tmp_path / "dirlink" / "decoy.token.json")) == 1
    (tmp_path / "linked-owner").symlink_to(tmp_path / "sib", target_is_directory=True)
    with pytest.raises(ValueError):
        fs_guard.claim_synthetic_state(tmp_path / "linked-owner" / ".safeops", owner=tmp_path)
    assert decoy.stat().st_size == len(META)  # the target was never opened


# --- HR-6 / HR-7 / HR-9: registration lifetime --------------------------------------------------


def test_hr6_a_released_registration_no_longer_permits_access(tmp_path) -> None:
    state = tmp_path / ".safeops"
    with fs_guard.synthetic_state(state, owner=tmp_path):
        (state / "x.token.json").write_text(META)
        assert (state / "x.token.json").read_text() == META
    assert len(_refused(state / "x.token.json")) == 1
    assert fs_guard.claimed_paths() == []


def test_hr7_a_registration_is_removed_after_an_exception(tmp_path) -> None:
    state = tmp_path / ".safeops"
    with pytest.raises(RuntimeError), fs_guard.synthetic_state(state, owner=tmp_path):
        (state / "x.token.json").write_text(META)
        raise RuntimeError("the owning fixture failed")
    assert fs_guard.claimed_paths() == []
    assert len(_refused(state / "x.token.json")) == 1


def test_hr9_nested_registrations_keep_the_outer_one_and_expire_the_inner(tmp_path) -> None:
    state = tmp_path / ".safeops"
    with fs_guard.synthetic_state(state, owner=tmp_path):
        with fs_guard.synthetic_state(state, owner=tmp_path):
            (state / "x.token.json").write_text(META)
        assert (state / "x.token.json").read_text() == META  # the outer claim is still active
    assert len(_refused(state / "x.token.json")) == 1  # both expired
    claimed = fs_guard.claim_synthetic_state(state, owner=tmp_path)  # a test-long claim ...
    with fs_guard.synthetic_state(state, owner=tmp_path):
        pass
    assert (claimed / "x.token.json").read_text() == META  # ... survives an inner release


# --- HR-8: no claim leaks from one test into the next (two tests of one child session) ---------


def test_hr8_a_claim_never_leaks_into_the_next_test(tmp_path) -> None:
    handoff = tmp_path / "handoff.txt"
    proc = _child(
        tmp_path,
        "test_probe_claim_and_hand_off",
        "test_probe_handed_off_path_is_refused",
        SAFEOPS_FS_GUARD_HANDOFF=str(handoff),
    )
    assert proc.returncode == 0, proc.stdout[-2000:]
    assert "2 passed" in proc.stdout and handoff.read_text().endswith("handoff.token.json")


# --- scope: test-only, unavailable to production -----------------------------------------------


def test_the_guard_is_test_infrastructure_only() -> None:
    for path in (REPO_ROOT / "safeops").rglob("*.py"):
        text = path.read_text()
        assert "offline_fs_guard" not in text and "claim_synthetic_state" not in text, path
