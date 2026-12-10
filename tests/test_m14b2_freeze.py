"""M14B-2: the freeze model, its canonical bytes, actual-file reading and the campaign anchor
(0047 §9, §16; A7; A18.2). Offline; every freeze is a fake under tmp_path, never the
authoritative final freeze."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path

import pytest
from m14b2_fakes import IMAGES, NOW, PLATFORM, PROVIDER_ID, World, lock_bytes, stamp

from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign.manifest import parse_manifest
from safeops.experiment.campaign.schedule import Role, schedule_sha256
from safeops.experiment.campaign.state import load

PHASE_A = "ee54c947881bf4c67e647bfb76035f2792d0134a01736e34ba88734a4eda73dc"
DO_NOTHING = "e924f9b88f3c6d834759c94c7fcc6f5a07e28adab50fed476dce193b24a02581"


def _doc(world: World) -> dict:
    return json.loads(world.freeze_raw)


def _raw(doc: dict) -> bytes:
    return fz.canonical_bytes(doc)


# --- the model --------------------------------------------------------------------------------


def test_a_built_freeze_has_exactly_the_frozen_model(tmp_path) -> None:
    w = World(tmp_path)
    d = _doc(w)
    assert sorted(d) == sorted(fz.FIELDS)
    assert d["format"] == "safeops-m14-freeze" and d["format_version"] == 1
    assert d["model_id"] == "claude-sonnet-5-5" and d["gate_feature_version"] == 1
    assert d["tree_clean"] is True
    assert d["phase_a_schedule_sha256"] == PHASE_A
    assert d["do_nothing_schedule_sha256"] == DO_NOTHING
    assert d["budgets_usd"] == {
        "qualification": "1.00",
        "phase_a": "50.00",
        "reservation": "0.25",
        "provider_capacity_min": "60.00",
    }
    assert d["provider"] == {"name": "anthropic", "identity": PROVIDER_ID}
    assert d["images"] == IMAGES and d["platform"] == PLATFORM
    assert set(fz.REQUIRED_SURFACE_PATHS) <= set(d["surface"])
    f = fz.parse_freeze(w.freeze_raw)
    assert f.campaign_commit == "1" * 40 and dict(f.images) == IMAGES


def test_the_frozen_schedule_hashes_are_the_pinned_b1_hashes() -> None:
    assert schedule_sha256(Role.PHASE_A) == PHASE_A
    assert schedule_sha256(Role.DO_NOTHING) == DO_NOTHING


def test_no_secret_host_or_time_field_exists(tmp_path) -> None:
    text = World(tmp_path).freeze_raw.decode()
    for forbidden in ("token", "kubeconfig", "secret", "hostname", "pid", str(tmp_path), "sk-"):
        assert forbidden not in text.lower()
    assert stamp(NOW)[:10] not in text  # no timestamp at all


@pytest.mark.parametrize(
    "identity",
    ["sk-ant-api03-abcdef", "x:sk-ant-123", "bearer-abc", "my-secret-key", "key=abc", "token=1"],
)
def test_a_secret_shaped_provider_identity_is_refused(tmp_path, identity) -> None:
    w = World(tmp_path)
    with pytest.raises(fz.FreezeError):
        fz.build_freeze(
            campaign_commit="1" * 40,
            provider_identity=identity,
            surface=w.surface,
            image_lock=lock_bytes(),
            platform=dict(PLATFORM),
        )


# --- canonicalization -------------------------------------------------------------------------


def test_same_logical_inputs_give_the_same_bytes(tmp_path) -> None:
    w = World(tmp_path)
    reordered_surface = dict(reversed(list(w.surface.items())))
    reordered_platform = dict(reversed(list(PLATFORM.items())))
    again = fz.build_freeze(
        campaign_commit="1" * 40,
        provider_identity=PROVIDER_ID,
        surface=reordered_surface,
        image_lock=lock_bytes(),
        platform=reordered_platform,
    )
    assert again == w.freeze_raw
    assert w.freeze_raw.endswith(b"}\n") and w.freeze_raw.count(b"\n") == 1
    assert b" " not in w.freeze_raw and w.freeze_raw.isascii()


def test_building_depends_on_no_cwd_or_environment(tmp_path, monkeypatch) -> None:
    w = World(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TZ", "Asia/Kolkata")
    monkeypatch.setenv("LANG", "tr_TR.UTF-8")
    monkeypatch.setenv("HOSTNAME", "elsewhere")
    again = fz.build_freeze(
        campaign_commit="1" * 40,
        provider_identity=PROVIDER_ID,
        surface=w.surface,
        image_lock=lock_bytes(),
        platform=dict(PLATFORM),
    )
    assert again == w.freeze_raw


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw.replace(b",", b", ", 1),  # whitespace
        lambda raw: raw[:-1],  # no final newline
        lambda raw: raw + b"\n",  # two newlines
        lambda raw: json.dumps(json.loads(raw), indent=1).encode() + b"\n",
        lambda raw: json.dumps(json.loads(raw), sort_keys=False).encode() + b"\n",
        lambda raw: raw.replace(b'"tree_clean":true', b'"tree_clean":true,"tree_clean":true'),
        lambda raw: raw.replace(b"claude-sonnet-5-5", b"claude-sonnet-5-5\\u0000"),
    ],
)
def test_non_canonical_bytes_of_the_same_freeze_are_refused(tmp_path, mutate) -> None:
    raw = mutate(World(tmp_path).freeze_raw)
    with pytest.raises(fz.FreezeError):
        fz.parse_freeze(raw)


# --- hostile content --------------------------------------------------------------------------


def _change(path, value):
    def apply(d):
        node = d
        for key in path[:-1]:
            node = node[key]
        if value is _DELETE:
            del node[path[-1]]
        else:
            node[path[-1]] = value

    return apply


_DELETE = object()


@pytest.mark.parametrize(
    "change",
    [
        _change(("format",), "safeops-m14-freezer"),
        _change(("format_version",), 2),
        _change(("format_version",), "1"),
        _change(("format_version",), True),
        _change(("campaign_commit",), "1" * 39),
        _change(("campaign_commit",), "G" * 40),
        _change(("tree_clean",), False),
        _change(("tree_clean",), 1),
        _change(("model_id",), "claude-opus-5-5"),
        _change(("gate_feature_version",), 0),
        _change(("gate_feature_version",), 1.0),
        _change(("phase_a_schedule_sha256",), "0" * 64),
        _change(("do_nothing_schedule_sha256",), PHASE_A),
        _change(("provider", "name"), "openai"),
        _change(("provider", "identity"), ""),
        _change(("provider", "extra"), 1),
        _change(("surface", "config/topology.yaml"), _DELETE),
        _change(("surface", "config/topology.yaml"), "z" * 64),
        _change(("surface", "../etc/passwd"), "0" * 64),
        _change(("surface", "/abs"), "0" * 64),
        _change(("surface", "a//b"), "0" * 64),
        _change(("images",), {}),
        _change(("images", "postgres:16-alpine"), "sha256:" + "1" * 64),  # not normalized
        _change(("images", "docker.io/library/x:1@sha256:" + "1" * 64), "sha256:" + "1" * 64),
        _change(("images", "docker.io/library/postgres:16-alpine"), "16-alpine"),  # tag only
        _change(("images", "docker.io/library/postgres:16-alpine"), "sha256:" + "1" * 63),
        _change(("images", "docker.io/library/postgres:16-alpine"), "md5:" + "1" * 64),
        _change(("platform", "kind_version"), _DELETE),
        _change(("platform", "kind_version"), "v 0.33"),
        _change(("budgets_usd", "phase_a"), "50"),
        _change(("budgets_usd", "reservation"), "0.30"),
        _change(("budgets_usd", "qualification"), 1.0),
        _change(("budgets_usd", "provider_capacity_min"), "59.99"),
        _change(("extra_scientific_field",), 1),
        _change(("model_id",), _DELETE),
    ],
)
def test_hostile_freeze_content_fails_closed(tmp_path, change) -> None:
    d = _doc(World(tmp_path))
    change(d)
    with pytest.raises(fz.FreezeError):
        fz.parse_freeze(_raw(d))


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\n",
        b"{",
        b"[]\n",
        b"null\n",
        b'{"a":NaN}\n',
        b'{"a":Infinity}\n',
        b'{"a":-Infinity}\n',
        b"\xff\xfe\n",
        b"[" * 100000 + b"\n",
    ],
)
def test_malformed_or_truncated_json_fails_closed(raw) -> None:
    with pytest.raises(fz.FreezeError):
        fz.parse_freeze(raw)


def test_a_truncated_real_freeze_fails_closed(tmp_path) -> None:
    raw = World(tmp_path).freeze_raw
    for cut in (1, len(raw) // 2, len(raw) - 1):
        with pytest.raises(fz.FreezeError):
            fz.parse_freeze(raw[:cut])


def test_a_freeze_whose_lock_hash_contradicts_the_lock_is_not_built(tmp_path) -> None:
    w = World(tmp_path)
    surface = {**w.surface, fz.IMAGE_LOCK_PATH: "0" * 64}
    with pytest.raises(fz.FreezeError, match="image lock's SHA-256"):
        fz.build_freeze(
            campaign_commit="1" * 40,
            provider_identity=PROVIDER_ID,
            surface=surface,
            image_lock=lock_bytes(),
            platform=dict(PLATFORM),
        )


@pytest.mark.parametrize(
    "lock",
    [
        b"",
        fz.canonical_bytes({"schema_version": 2, "images": IMAGES}),
        fz.canonical_bytes({"schema_version": 1, "images": {}}),
        fz.canonical_bytes({"schema_version": 1, "images": IMAGES, "extra": 1}),
        fz.canonical_bytes({"schema_version": 1, "images": {"postgres:16": "sha256:" + "1" * 64}}),
        fz.canonical_bytes({"schema_version": 1, "images": {"docker.io/library/p:1": "latest"}}),
        json.dumps({"schema_version": 1, "images": IMAGES}, indent=2).encode(),
    ],
)
def test_a_missing_malformed_or_incomplete_image_lock_is_an_error(lock) -> None:
    with pytest.raises(fz.FreezeError):
        fz.parse_image_lock(lock)


# --- reading the actual file ------------------------------------------------------------------


def test_read_freeze_hashes_exactly_the_bytes_it_reads(tmp_path) -> None:
    w = World(tmp_path)
    read = fz.read_freeze(w.campaign)
    assert read.raw == w.freeze_raw
    assert read.sha256 == hashlib.sha256(w.freeze_raw).hexdigest() == w.anchor


def test_read_freeze_opens_the_file_once(tmp_path, monkeypatch) -> None:
    w = World(tmp_path)
    opened = []
    real = os.open

    def spy(path, flags, *args, **kw):
        opened.append(path)
        return real(path, flags, *args, **kw)

    monkeypatch.setattr(fz.os, "open", spy)
    fz.read_freeze(w.campaign)
    assert opened.count("freeze.json") == 1


def test_a_missing_freeze_is_unavailable(tmp_path) -> None:
    with pytest.raises(fz.FreezeUnavailable):
        fz.read_freeze(tmp_path)
    with pytest.raises(fz.FreezeUnavailable):
        fz.read_freeze(tmp_path / "nonexistent")


def test_a_directory_named_freeze_json_is_refused(tmp_path) -> None:
    (tmp_path / "freeze.json").mkdir()
    with pytest.raises(fz.FreezeUnavailable):
        fz.read_freeze(tmp_path)


def test_a_symlinked_freeze_is_refused(tmp_path) -> None:
    w = World(tmp_path)
    real = tmp_path / "elsewhere.json"
    real.write_bytes(w.freeze_raw)
    (w.campaign / "freeze.json").unlink()
    (w.campaign / "freeze.json").symlink_to(real)
    with pytest.raises(fz.FreezeUnavailable, match="symlink"):
        fz.read_freeze(w.campaign)


def test_a_fifo_is_refused_without_blocking(tmp_path) -> None:
    os.mkfifo(tmp_path / "freeze.json")
    with pytest.raises(fz.FreezeUnavailable, match="not a regular file"):
        fz.read_freeze(tmp_path)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable files")
def test_an_unreadable_freeze_is_unavailable(tmp_path) -> None:
    w = World(tmp_path)
    path = w.campaign / "freeze.json"
    path.chmod(0)
    try:
        with pytest.raises(fz.FreezeUnavailable, match="unreadable"):
            fz.read_freeze(w.campaign)
    finally:
        path.chmod(0o644)


@pytest.mark.parametrize("name", ["../freeze.json", "a/freeze.json", "", ".", ".."])
def test_a_file_name_is_one_component(tmp_path, name) -> None:
    with pytest.raises(fz.FreezeUnavailable):
        fz.read_regular_file(tmp_path, name, limit=10)


def test_an_oversized_freeze_is_refused(tmp_path) -> None:
    (tmp_path / "freeze.json").write_bytes(b" " * (fz.MAX_FREEZE_BYTES + 1))
    with pytest.raises(fz.FreezeUnavailable, match="larger"):
        fz.read_freeze(tmp_path)


def test_a_file_changing_while_read_is_refused(tmp_path, monkeypatch) -> None:
    w = World(tmp_path)
    real = os.fstat
    calls = []

    def growing(fd):
        result = real(fd)
        calls.append(1)
        if len(calls) == 2:  # the second fstat, after reading: simulate concurrent growth
            os.write(os.open(w.campaign / "freeze.json", os.O_WRONLY | os.O_APPEND), b"x")
            return real(fd)
        return result

    monkeypatch.setattr(fz.os, "fstat", growing)
    with pytest.raises(fz.FreezeUnavailable, match="changed while it was read"):
        fz.read_freeze(w.campaign)


# --- the opening anchor (A18.2) ---------------------------------------------------------------


def test_open_campaign_anchors_the_actual_freeze_bytes(tmp_path) -> None:
    w = World(tmp_path)
    raw = fz.open_campaign(
        w.manifest, w.campaign, cluster_instance="a" * 64, at="2027-01-01T00:00:00Z"
    )
    (opened,) = parse_manifest(raw)
    assert opened["freeze_sha256"] == hashlib.sha256(w.freeze_raw).hexdigest()
    assert opened["campaign_commit"] == "1" * 40 and opened["model_id"] == "claude-sonnet-5-5"
    assert opened["phase_a_schedule_sha256"] == PHASE_A
    s = load(raw, qualification_run_ids=frozenset())
    assert s.anchored and s.freeze_sha256 == w.anchor
    assert w.manifest.read_bytes() == raw


def test_open_campaign_refuses_an_invalid_or_absent_freeze_and_an_existing_manifest(tmp_path):
    w = World(tmp_path)
    fz.open_campaign(w.manifest, w.campaign, cluster_instance="a" * 64, at="2027-01-01T00:00:00Z")
    with pytest.raises(ValueError):  # a manifest already exists
        fz.open_campaign(
            w.manifest, w.campaign, cluster_instance="a" * 64, at="2027-01-01T00:00:00Z"
        )
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(fz.FreezeUnavailable):
        fz.open_campaign(other / "m", other, cluster_instance="a" * 64, at="2027-01-01T00:00:00Z")
    (other / "freeze.json").write_bytes(w.freeze_raw.replace(b",", b", ", 1))
    with pytest.raises(fz.FreezeError):
        fz.open_campaign(other / "m", other, cluster_instance="a" * 64, at="2027-01-01T00:00:00Z")
    assert not (other / "m").exists()


def test_opening_fields_hash_exactly_the_actual_file_bytes(tmp_path) -> None:
    """M14B-2 repair 1: the opening anchor is computed from the bytes of freeze.json as read now,
    never taken from a caller."""
    w = World(tmp_path)
    fields = fz.opening_fields(w.campaign, cluster_instance="a" * 64)
    assert fields["freeze_sha256"] == hashlib.sha256(w.freeze_raw).hexdigest() == w.anchor
    assert fields["campaign_commit"] == "1" * 40 and fields["cluster_instance"] == "a" * 64


def test_the_opening_hash_cannot_be_supplied_by_a_caller(tmp_path) -> None:
    w = World(tmp_path)
    forged = "e" * 64
    params = inspect.signature(fz.opening_fields).parameters
    assert list(params) == ["campaign_dir", "cluster_instance"]  # no digest, no bytes+digest pair
    with pytest.raises(TypeError):
        fz.opening_fields(w.campaign, cluster_instance="a" * 64, freeze_sha256=forged)
    with pytest.raises(TypeError):  # a hand-built read with a forged digest is not accepted
        fz.opening_fields(fz.ReadFreeze(w.freeze_raw, forged), cluster_instance="a" * 64)
    with pytest.raises(TypeError):
        fz.open_campaign(
            w.manifest, w.campaign, cluster_instance="a" * 64, at=stamp(NOW), freeze_sha256=forged
        )
    raw = fz.open_campaign(w.manifest, w.campaign, cluster_instance="a" * 64, at=stamp(NOW))
    (opened,) = parse_manifest(raw)
    assert opened["freeze_sha256"] == w.anchor != forged
    assert forged.encode() not in raw


def test_changed_freeze_bytes_change_the_opening_hash(tmp_path) -> None:
    w = World(tmp_path)
    first = fz.opening_fields(w.campaign, cluster_instance="a" * 64)["freeze_sha256"]
    changed = w.freeze_raw.replace(b"v1.37.0", b"v1.37.1")  # another valid freeze
    (w.campaign / "freeze.json").write_bytes(changed)
    second = fz.opening_fields(w.campaign, cluster_instance="a" * 64)["freeze_sha256"]
    assert first == w.anchor and second == hashlib.sha256(changed).hexdigest() != first


def test_opening_fields_read_the_freeze_once_through_the_admission_read(
    tmp_path, monkeypatch
) -> None:
    w = World(tmp_path)
    calls, opened, real_read, real_open = [], [], fz.read_freeze, os.open

    def read_spy(directory):
        calls.append(Path(directory))
        return real_read(directory)

    def open_spy(path, flags, *args, **kw):
        opened.append(path)
        return real_open(path, flags, *args, **kw)

    monkeypatch.setattr(fz, "read_freeze", read_spy)
    monkeypatch.setattr(fz.os, "open", open_spy)
    fz.opening_fields(w.campaign, cluster_instance="a" * 64)
    assert calls == [w.campaign] and opened.count("freeze.json") == 1


def test_opening_fields_keep_the_admission_file_read_rules(tmp_path) -> None:
    w = World(tmp_path)
    path = w.campaign / "freeze.json"
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(w.freeze_raw)
    path.unlink()
    path.symlink_to(elsewhere)  # the right bytes, through a symlink
    with pytest.raises(fz.FreezeUnavailable, match="symlink"):
        fz.opening_fields(w.campaign, cluster_instance="a" * 64)
    path.unlink()
    path.mkdir()
    with pytest.raises(fz.FreezeUnavailable, match="not a regular file"):
        fz.opening_fields(w.campaign, cluster_instance="a" * 64)
    path.rmdir()
    path.write_bytes(b" " * (fz.MAX_FREEZE_BYTES + 1))
    with pytest.raises(fz.FreezeUnavailable, match="larger"):
        fz.opening_fields(w.campaign, cluster_instance="a" * 64)
    path.unlink()
    with pytest.raises(fz.FreezeUnavailable):
        fz.opening_fields(w.campaign, cluster_instance="a" * 64)
    path.write_bytes(w.freeze_raw.replace(b",", b", ", 1))  # not canonical: never anchored
    with pytest.raises(fz.FreezeError):
        fz.opening_fields(w.campaign, cluster_instance="a" * 64)


def test_opening_never_writes_the_freeze(tmp_path) -> None:
    w = World(tmp_path)
    before = (w.campaign / "freeze.json").stat()
    fz.open_campaign(w.manifest, w.campaign, cluster_instance="a" * 64, at="2027-01-01T00:00:00Z")
    after = (w.campaign / "freeze.json").stat()
    assert (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size)
    assert (w.campaign / "freeze.json").read_bytes() == w.freeze_raw


def test_no_authoritative_freeze_is_in_the_repository() -> None:
    repo = Path(__file__).resolve().parent.parent
    assert not (repo / "data/campaign/m14/freeze.json").exists()
    assert not (repo / fz.IMAGE_LOCK_PATH).exists()  # the lock is written at the freeze, later


@pytest.mark.parametrize(
    "ref",
    [
        "postgres:16-alpine",
        "postgres",
        "library/postgres:16",
        "docker.io/library/postgres:16-alpine",
        "registry.k8s.io/pause:3.10",
        "localhost/x",
        "localhost:5000/team/app:1",
        "ghcr.io/o/r@sha256:" + "a" * 64,
        "kindest/node:v1.37.0@sha256:" + "b" * 64,
        "safeops-testbed:abc123",
    ],
)
def test_reference_normalization_is_exactly_the_node_inspections(ref) -> None:
    from safeops.environment.node import normalize_image_ref

    assert fz.normalize_reference(ref) == normalize_image_ref(ref)


@pytest.mark.parametrize("bad", ["", " x", "a b", None, 5, ["x"]])
def test_a_non_reference_is_refused_like_the_node_inspection(bad) -> None:
    from safeops.environment.node import NodeCheckError, normalize_image_ref

    with pytest.raises(fz.FreezeError):
        fz.normalize_reference(bad)
    with pytest.raises(NodeCheckError):
        normalize_image_ref(bad)


def test_a_hard_link_alias_is_judged_by_its_bytes(tmp_path) -> None:
    """An alias of the freeze (a hard link elsewhere) gives no way around the anchor: identity is
    the bytes read through freeze.json, so a change made through the alias is a new identity."""
    w = World(tmp_path)
    alias = tmp_path / "alias.json"
    os.link(w.campaign / "freeze.json", alias)
    assert fz.read_freeze(w.campaign).sha256 == w.anchor
    alias.write_bytes(w.freeze_raw.replace(b"v0.33.0", b"v0.33.1"))  # same inode
    changed = fz.read_freeze(w.campaign)
    assert changed.raw == alias.read_bytes() and changed.sha256 != w.anchor
