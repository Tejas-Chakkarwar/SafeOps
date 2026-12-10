"""M14B-2 repair 1: the retained-detail rule (owner ruling).

Retained admission-refusal and STOP details contain only stable check/reason information and,
where useful, authoritative frozen expected values; supplied values, transformations of supplied
values, and host paths are never retained.

The permanent sweep injects six fabricated marker families into every externally supplied B2
evidence field that can reach a refusal or STOP detail, forces the admission to fail through the
real `admit()` (or, for the qualification's own inputs, `evaluate_qualification_admission`,
whose `detail()` M14B-3 retains), and searches the retained evidence for each marker and the
supplied value it was injected as, verbatim and in four transformed forms:

- SHA-256, lowercase hexadecimal, of the value's UTF-8 bytes;
- standard Base64 (`base64.b64encode`, with its normal `=` padding) of the UTF-8 bytes;
- URL-safe Base64 (`base64.urlsafe_b64encode`, with padding) of the UTF-8 bytes;
- percent-encoding by `urllib.parse.quote(value, safe="")` (UTF-8, every reserved character
  encoded, the one canonical routine used throughout).

"Verbatim" covers the UTF-8 bytes and the JSON `ensure_ascii` escaped form, the form in which the
manifest stores non-ASCII text. Every marker here is fabricated; none is a real secret.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import pytest
from m14b2_fakes import IMAGES, NOW, AnchoredLog, World, capacity_proof, credentials, stamp

from safeops.experiment.campaign import admission as ad
from safeops.experiment.campaign import freeze as fz
from safeops.experiment.campaign.manifest import parse_manifest

NOQ = frozenset()
TAG = "QZXRETAINMARK"  # the core of every marker; never a real value
MARKERS = {
    "api_key": "sk-ant-api03-" + TAG + "1AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "bearer": "Bearer " + TAG + "2.eyJhbGciOiJIUzI1NiJ9.c2lnbmF0dXJl",
    "base64": TAG + "3+abc/def+ghi/JKL+mno==",
    "password": "password=" + TAG + "4hunter2!Pa$$",
    "opaque": TAG + "5Zq8RkW3mN7pX2vL9tY4bH6cJ1fD0sGaEuQ",  # passes every name/version grammar
    "unicode": TAG + "6-éß☃​\U0001f511-x",
}
PAUSE = "registry.k8s.io/pause:3.10"
OTHER_DIGEST = "sha256:" + "9" * 64
QA_ID = "0a000000-0000-4000-8000-000000000009"
EARLIER_QA_ID = "0a000000-0000-4000-8000-000000000008"  # an earlier, accounted attempt
DETAIL_SHAPE = re.compile(
    r"(phase_a|do_nothing|qualification) admission refused: \[[a-z_]+\] [a-z0-9_]+.*"
)


def h40(marker: str) -> str:
    """A 40-hex value derived from the marker: well-formed, so it reaches the mismatch path."""
    return hashlib.sha1(("hex40:" + marker).encode()).hexdigest()


def h64(marker: str) -> str:
    return hashlib.sha256(("hex64:" + marker).encode()).hexdigest()


def forms(value: str) -> dict[str, bytes]:
    """The forms of a supplied value that must never be retained."""
    raw = value.encode("utf-8")
    return {
        "verbatim": raw,
        "verbatim_json_escaped": json.dumps(value)[1:-1].encode("ascii"),
        "sha256_hex": hashlib.sha256(raw).hexdigest().encode("ascii"),
        "base64": base64.b64encode(raw),
        "base64_urlsafe": base64.urlsafe_b64encode(raw),
        "url_encoded": quote(value, safe="").encode("ascii"),
    }


# --- the injection points ---------------------------------------------------------------------


@dataclass(frozen=True)
class Field:
    name: str
    kind: str  # evidence | proof | freeze | qualification
    inject: object  # see _attack


def _set(*path):
    def inject(ev, m):
        cur = ev
        for key in path[:-1]:
            cur = cur[key]
        cur[path[-1]] = m
        return m

    return inject


def _surface_key(ev, m):
    ev["surface"][m] = "0" * 64
    return m


def _config_key(ev, m):
    ev["config"][m] = "0" * 64
    return m


def _image(section, how):
    def inject(ev, m):
        if how == "ref_normalized":
            ref = f"registry.example.invalid/{m}:v1"
            ev[section][ref] = OTHER_DIGEST
            return ref
        if how == "ref_raw":
            ev[section][m] = OTHER_DIGEST
            return m
        if how == "digest_raw":
            ev[section][PAUSE] = m
            return m
        if how == "digest_prefixed":
            ev[section][PAUSE] = "sha256:" + m
            return "sha256:" + m
        value = "sha256:" + h64(m)  # a well-formed digest that is not the frozen one
        ev[section][PAUSE] = value
        return value

    return inject


def _cred(field):
    def inject(ev, m):
        if field == "extra_key":
            ev["cluster_credentials"][0][m] = "x"
        elif field == "extra_value":
            ev["cluster_credentials"][0]["token"] = m
        else:
            ev["cluster_credentials"][0][field] = m
        return m

    return inject


def _extra(section):
    def inject(ev, m):
        ev[section][m] = True
        return m

    return inject


def _extra_value(section, key):
    def inject(ev, m):
        ev[section][key] = m
        return m

    return inject


def _top_extra(ev, m):
    ev[m] = "x"
    return m


def _source_hex(ev, m):
    v = h40(m)
    ev["source"]["commit"] = v
    return v


def _hash_value(section):
    def inject(ev, m):
        ev[section]["config/pricing.yaml"] = m
        return m

    return inject


def _hash_value_hex(section):
    def inject(ev, m):
        v = h64(m)
        ev[section]["config/pricing.yaml"] = v
        return v

    return inject


def _proof(field):
    def inject(m):
        doc = json.loads(capacity_proof())
        if field == "identity":
            doc["provider"]["identity"] = m
        elif field == "name":
            doc["provider"]["name"] = m
        elif field == "extra":
            doc["api_key"] = m
        elif field == "raw_not_json":
            return (f'{{"capacity_usd": "{m}'.encode(),), m
        elif field == "noncanonical":
            return (json.dumps({"capacity_usd": m}, indent=1).encode(),), m
        else:
            doc[field] = m
        return (fz.canonical_bytes(doc),), m

    return inject


def _freeze(anchored: bool):
    def inject(w, m):
        if anchored:  # anchored bytes that are not a valid freeze (the marker is the model)
            doc = json.loads(w.freeze_raw)
            doc["model_id"] = m
            raw = fz.canonical_bytes(doc)
            return raw, hashlib.sha256(raw).hexdigest(), m
        return fz.canonical_bytes({"model_id": m}), w.anchor, m  # not the anchored bytes

    return inject


def _ledger(field):
    def inject(m):
        entry = {"attempt_id": EARLIER_QA_ID, "accounting": "reconciled", "cost_usd": "0.05"}
        if field == "extra":
            entry[m] = "x"
        else:
            entry[field] = m
        return {"ledger_entries": [entry]}, m

    return inject


def _qualification_unit(m):
    return {"unit": ("bad-deployment-config", m, 0)}, m


FIELDS = (
    Field("evidence.format", "evidence", _set("format")),
    Field("evidence.format_version", "evidence", _set("format_version")),
    Field("evidence.extra_section_key", "evidence", _top_extra),
    Field("source.commit", "evidence", _set("source", "commit")),
    Field("source.commit_hex_shaped", "evidence", _source_hex),
    Field("source.tree_clean", "evidence", _set("source", "tree_clean")),
    Field("source.extra_key", "evidence", _extra("source")),
    Field("surface.key", "evidence", _surface_key),
    Field("surface.value", "evidence", _hash_value("surface")),
    Field("surface.value_hex_shaped", "evidence", _hash_value_hex("surface")),
    Field("config.key", "evidence", _config_key),
    Field("config.value", "evidence", _hash_value("config")),
    Field("config.value_hex_shaped", "evidence", _hash_value_hex("config")),
    *(
        Field(f"{section}.{how}", "evidence", _image(section, how))
        for section in ("image_lock", "images")
        for how in (
            "ref_normalized",
            "ref_raw",
            "digest_raw",
            "digest_prefixed",
            "digest_hex_shaped",
        )
    ),
    Field("platform.kubernetes_version", "evidence", _set("platform", "kubernetes_version")),
    Field("platform.kind_version", "evidence", _set("platform", "kind_version")),
    Field("platform.chaos_mesh_version", "evidence", _set("platform", "chaos_mesh_version")),
    Field("platform.extra_key", "evidence", _extra("platform")),
    Field("cluster_credentials.name", "evidence", _cred("name")),
    Field("cluster_credentials.issued_at", "evidence", _cred("issued_at")),
    Field("cluster_credentials.expires_at", "evidence", _cred("expires_at")),
    Field("cluster_credentials.extra_key", "evidence", _cred("extra_key")),
    Field("cluster_credentials.extra_value", "evidence", _cred("extra_value")),
    Field("provider.identity", "evidence", _set("provider", "identity")),
    Field("provider.name", "evidence", _set("provider", "name")),
    Field("provider.extra_value", "evidence", _extra_value("provider", "api_key")),
    Field("capacity_proof.provider_identity", "proof", _proof("identity")),
    Field("capacity_proof.provider_name", "proof", _proof("name")),
    Field("capacity_proof.capacity_usd", "proof", _proof("capacity_usd")),
    Field("capacity_proof.established_at", "proof", _proof("established_at")),
    Field("capacity_proof.format", "proof", _proof("format")),
    Field("capacity_proof.format_version", "proof", _proof("format_version")),
    Field("capacity_proof.extra_value", "proof", _proof("extra")),
    Field("capacity_proof.raw_not_json", "proof", _proof("raw_not_json")),
    Field("capacity_proof.noncanonical_json", "proof", _proof("noncanonical")),
    Field("freeze.mismatching_bytes", "freeze", _freeze(anchored=False)),
    Field("freeze.anchored_invalid_bytes", "freeze", _freeze(anchored=True)),
    Field("qualification_ledger.attempt_id", "qualification", _ledger("attempt_id")),
    Field("qualification_ledger.accounting", "qualification", _ledger("accounting")),
    Field("qualification_ledger.cost_usd", "qualification", _ledger("cost_usd")),
    Field("qualification_ledger.extra_key", "qualification", _ledger("extra")),
    Field("qualification.unit", "qualification", _qualification_unit),
)
FIELD_IDS = [f.name for f in FIELDS]


@dataclass(frozen=True)
class Retained:
    """What one attack left in retained evidence."""

    decision: ad.AdmissionDecision
    injected: str
    manifest: bytes  # the full manifest bytes (b"" for a qualification decision)
    stop_detail: str  # the retained campaign_stopped.detail (or the qualification's detail())
    refusal: bytes  # the retained admission_refused event, serialized


def attack(tmp: Path, field: Field, marker: str) -> Retained:
    """Inject `marker` through `field`, force the admission to fail, and return what is
    retained."""
    w = World(tmp)
    if field.kind == "qualification":
        kwargs, injected = field.inject(marker)
        args = dict(
            attempt_id=QA_ID,
            unit=("bad-deployment-config", 0, 0),
            qualification_anchor=w.anchor,
            campaign_dir=w.campaign,
            evidence=w.evidence(),
            capacity_proofs=(w.proof,),
            ledger_entries=[],
            now=NOW,
        )
        args.update(kwargs)
        d = ad.evaluate_qualification_admission(**args)
        return Retained(d, injected, b"", d.detail(), b"")
    evidence, proofs, anchor = w.evidence(), (w.proof,), w.anchor
    if field.kind == "evidence":
        injected = field.inject(evidence, marker)
    elif field.kind == "proof":
        proofs, injected = field.inject(marker)
    else:
        raw, anchor, injected = field.inject(w, marker)
        (w.campaign / "freeze.json").write_bytes(raw)
    log = AnchoredLog(anchor)
    rid = log.reserve()
    old = log.write(w.manifest)
    result = ad.admit(
        w.manifest,
        old,
        rid,
        campaign_dir=w.campaign,
        evidence=evidence,
        capacity_proofs=proofs,
        now=NOW,
        qualification_run_ids=NOQ,
    )
    raw = w.manifest.read_bytes()
    events = parse_manifest(raw)
    refusal = next(e for e in events if e["kind"] == "admission_refused")
    stop = next(e for e in events if e["kind"] == "campaign_stopped")
    assert stop["trigger_seq"] == refusal["seq"]  # normal semantics: the refusal's own STOP
    serialized = json.dumps(refusal, sort_keys=True).encode()
    return Retained(result.decision, injected, raw, stop["detail"], serialized)


def searches(r: Retained, marker: str) -> list[tuple[str, str, str, bytes]]:
    """(value label, form, haystack, needle) for every search an attack makes."""
    values = {"marker": marker, "injected": r.injected}
    haystacks = {
        "manifest": r.manifest,
        "stop_detail": r.stop_detail.encode("utf-8"),
        "refusal": r.refusal,
    }
    out = []
    for label, value in values.items():
        if label == "injected" and value == marker:
            continue
        for form, needle in forms(value).items():
            for where, hay in haystacks.items():
                if hay:
                    out.append((label, form, where, needle))
    return out


def _check(r: Retained, marker: str) -> list[tuple]:
    assert not r.decision.accepted, "the injected value must force a refusal"
    assert DETAIL_SHAPE.fullmatch(r.stop_detail), r.stop_detail
    found = []
    haystacks = {
        "manifest": r.manifest,
        "stop_detail": r.stop_detail.encode("utf-8"),
        "refusal": r.refusal,
    }
    for label, form, where, needle in searches(r, marker):
        if needle in haystacks[where]:
            found.append((label, form, where))
    assert TAG.encode() not in r.manifest and TAG not in r.stop_detail
    return found


@pytest.mark.parametrize("family", sorted(MARKERS))
@pytest.mark.parametrize("field", FIELDS, ids=FIELD_IDS)
def test_retained_detail_never_holds_a_supplied_value(tmp_path, field, family) -> None:
    marker = MARKERS[family]
    r = attack(tmp_path, field, marker)
    assert _check(r, marker) == []


def test_the_sweep_covers_every_external_evidence_section_and_proof_field() -> None:
    from safeops.experiment.campaign.evidence import EVIDENCE_SECTIONS

    names = set(FIELD_IDS)
    sections = {n.split(".")[0] for n in names}
    assert set(EVIDENCE_SECTIONS) <= sections | {"image_lock", "images"}
    for field in ("format", "format_version", "capacity_usd", "established_at"):
        assert f"capacity_proof.{field}" in names
    assert {"evidence.format", "evidence.format_version", "freeze.anchored_invalid_bytes"} <= names
    assert len(FIELDS) == 51 and len(MARKERS) == 6


# --- host paths -------------------------------------------------------------------------------

HOST_MARK = "QZXHOSTPATHMARK-7f3a9c"


def _admit_with_campaign_dir(w: World, campaign_dir: Path) -> bytes:
    log = AnchoredLog(w.anchor)
    rid = log.reserve()
    old = log.write(w.manifest)
    result = ad.admit(
        w.manifest,
        old,
        rid,
        campaign_dir=campaign_dir,
        evidence=w.evidence(),
        capacity_proofs=(w.proof,),
        now=NOW,
        qualification_run_ids=NOQ,
    )
    assert [(f.check, f.reason) for f in result.decision.failures] == [
        (ad.Check.FREEZE, ad.Reason.FREEZE_UNAVAILABLE)
    ]
    return w.manifest.read_bytes()


def _no_host_path(raw: bytes, *paths) -> None:
    events = parse_manifest(raw)
    detail = next(e for e in events if e["kind"] == "campaign_stopped")["detail"]
    assert detail == "phase_a admission refused: [freeze_identity] freeze_unavailable"
    for p in (*paths, HOST_MARK, str(Path.home()), os.sep + "tmp", "/private/", "/var/", "/Users"):
        for needle in forms(str(p)).values():
            assert needle not in raw


def test_a_nonexistent_campaign_directory_path_is_never_retained(tmp_path) -> None:
    w = World(tmp_path)
    missing = tmp_path / HOST_MARK / "campaign-elsewhere"
    with pytest.raises(fz.FreezeUnavailable, match=HOST_MARK):  # local exceptions may name it
        fz.read_freeze(missing)
    raw = _admit_with_campaign_dir(w, missing)
    _no_host_path(raw, missing, tmp_path)


def test_an_unopenable_campaign_directory_path_is_never_retained(tmp_path) -> None:
    w = World(tmp_path)
    locked = tmp_path / HOST_MARK
    locked.mkdir()
    (locked / "freeze.json").write_bytes(w.freeze_raw)
    locked.chmod(0)
    try:
        raw = _admit_with_campaign_dir(w, locked)
    finally:
        locked.chmod(0o700)
    _no_host_path(raw, locked, tmp_path)


def test_a_relative_campaign_directory_path_is_never_retained(tmp_path, monkeypatch) -> None:
    w = World(tmp_path)
    monkeypatch.chdir(tmp_path)
    relative = Path(HOST_MARK) / "relative-campaign"
    raw = _admit_with_campaign_dir(w, relative)
    _no_host_path(raw, relative)


def test_a_symlinked_freeze_target_path_is_never_retained(tmp_path) -> None:
    w = World(tmp_path)
    target = tmp_path / HOST_MARK / "real-freeze.json"
    target.parent.mkdir()
    target.write_bytes(w.freeze_raw)
    (w.campaign / "freeze.json").unlink()
    (w.campaign / "freeze.json").symlink_to(target)
    raw = _admit_with_campaign_dir(w, w.campaign)
    _no_host_path(raw, target, tmp_path)


# --- focused companions: values derived from supplied evidence --------------------------------


def _admitted(tmp_path, **kw):
    w = World(tmp_path)
    log = AnchoredLog(kw.pop("anchor", w.anchor))
    if "freeze" in kw:
        (w.campaign / "freeze.json").write_bytes(kw.pop("freeze"))
    rid = log.reserve()
    old = log.write(w.manifest)
    result = ad.admit(
        w.manifest,
        old,
        rid,
        campaign_dir=w.campaign,
        evidence=kw.pop("evidence", None) or w.evidence(),
        capacity_proofs=kw.pop("proofs", (w.proof,)),
        now=NOW,
        qualification_run_ids=NOQ,
    )
    raw = w.manifest.read_bytes()
    stop = next(e for e in parse_manifest(raw) if e["kind"] == "campaign_stopped")
    return w, result.decision, raw, stop["detail"]


def test_a_tampered_freeze_hash_is_never_retained_only_the_frozen_anchor(tmp_path) -> None:
    w = World(tmp_path)
    tampered = w.freeze_raw.replace(b"v1.37.0", b"v1.37.7")
    _, d, raw, detail = _admitted(tmp_path / "x", freeze=tampered)
    assert d.observed_freeze_sha256 == hashlib.sha256(tampered).hexdigest()  # local only
    for needle in forms(d.observed_freeze_sha256).values():
        assert needle not in raw
    assert hashlib.sha256(tampered).hexdigest().encode() not in raw
    assert detail == (
        f"phase_a admission refused: [freeze_identity] freeze_hash_mismatch expected={d.anchor}"
    )


def test_an_insufficient_capacity_amount_is_never_retained_only_the_frozen_minimum(
    tmp_path,
) -> None:
    amount = "59.987654321"
    _, d, raw, detail = _admitted(tmp_path, proofs=(capacity_proof(amount=amount),))
    assert d.reasons == (ad.CONDITION_5,)
    assert amount.encode() not in raw and amount not in detail
    assert detail == (
        "phase_a admission refused: [provider_capacity] provider_capacity_insufficient"
        " expected=60.00"
    )


def test_credential_lifetimes_and_time_left_are_never_retained(tmp_path) -> None:
    w = World(tmp_path)
    creds = credentials(hours_left=24 * 3)
    creds[1]["expires_at"] = stamp(NOW + timedelta(hours=20, minutes=31, seconds=7))
    _, d, raw, detail = _admitted(tmp_path / "x", evidence=w.evidence(cluster_credentials=creds))
    assert [(f.reason, f.item) for f in d.failures] == [
        (ad.Reason.CREDENTIAL_UNDER_24_HOURS, creds[1]["name"])
    ]
    for text in ("20:31:07", "20:31", creds[1]["expires_at"], creds[1]["issued_at"]):
        assert text not in detail and text.encode() not in raw
    assert detail.endswith("cluster_credential_under_24_hours item=reader expected=24h")


def test_an_expired_credentials_timestamps_are_never_retained(tmp_path) -> None:
    w = World(tmp_path)
    creds = credentials(hours_left=24 * 3)
    creds[2]["expires_at"] = stamp(NOW - timedelta(hours=3, minutes=17, seconds=41))
    _, d, raw, detail = _admitted(tmp_path / "x", evidence=w.evidence(cluster_credentials=creds))
    assert [(f.reason, f.item) for f in d.failures] == [
        (ad.Reason.CREDENTIAL_EXPIRED, creds[2]["name"])
    ]
    for text in (creds[2]["expires_at"], creds[2]["issued_at"], "03:17:41", "3:17:41"):
        assert text not in detail and text.encode() not in raw
    assert detail.endswith(f"cluster_credential_expired item={creds[2]['name']}")


def test_the_safe_shape_keeps_check_reason_item_and_frozen_expected_value(tmp_path) -> None:
    w = World(tmp_path)
    ev = w.evidence(source={"commit": "2" * 40, "tree_clean": False})
    ev["images"][PAUSE] = OTHER_DIGEST
    ev["platform"]["kind_version"] = "v0.99.0"
    _, d, raw, detail = _admitted(tmp_path / "x", evidence=ev)
    assert detail == (
        "phase_a admission refused:"
        f" [source] source_commit_mismatch expected={w.commit};"
        " [source] tree_not_clean;"
        f" [images] image_digest_mismatch item={PAUSE};"
        " [platform] platform_version_mismatch item=kind_version"
    )
    for supplied in ("2" * 40, OTHER_DIGEST, "v0.99.0"):
        assert supplied.encode() not in raw
    assert IMAGES[PAUSE] not in detail  # the frozen digest is not needed to audit the mismatch


def test_every_failure_is_a_typed_check_and_reason() -> None:
    with pytest.raises(TypeError):
        ad.Failure(ad.Check.SOURCE, "source.commit 'x' is not a 40-hex commit")
    with pytest.raises(TypeError):
        ad.Failure(ad.Check.SOURCE, ad.Reason.SOURCE_COMMIT_MISMATCH, item=5)
    assert {r.value for r in ad.Reason} == {
        r.value for r in ad.Reason if re.fullmatch(r"[a-z0-9_]+", r.value)
    }


# --- the STOP detail is built by B2, never supplied ------------------------------------------


def test_record_required_stop_takes_no_free_text_detail() -> None:
    params = inspect.signature(ad.record_required_stop).parameters
    assert "detail" not in params and "decision" in params


def test_an_overrun_stop_detail_is_fixed_and_never_quotes_the_cost(tmp_path) -> None:
    w = World(tmp_path)
    log = AnchoredLog(w.anchor)
    rid = log.reserve()
    log.add(ad.EventKind.ADMISSION_ACCEPTED, reservation_id=rid)
    log.start(rid)
    log.complete(rid)
    log.accounted(rid, "reconciled", "0.31415926")
    seq = log.events[-1]["seq"]
    old = log.write(w.manifest)
    with pytest.raises(ad.AdmissionError, match="only an admission refusal"):
        ad.record_required_stop(
            w.manifest,
            old,
            at=stamp(NOW),
            qualification_run_ids=NOQ,
            decision=ad.evaluate_qualification_admission(
                attempt_id=QA_ID,
                unit=("bad-deployment-config", 0, 0),
                qualification_anchor=w.anchor,
                campaign_dir=w.campaign,
                evidence=w.evidence(),
                capacity_proofs=(),
                ledger_entries=[],
                now=NOW,
            ),
        )
    raw = ad.record_required_stop(w.manifest, old, at=stamp(NOW), qualification_run_ids=NOQ)
    stop = parse_manifest(raw)[-1]
    assert stop["detail"] == (
        f"required STOP (admission_or_budget) at attempt_accounted {seq}:"
        " cost_overrun expected<=0.25"
    )
    assert stop["reasons"] == ["admission_or_budget"] and stop["trigger_seq"] == seq


def test_a_refusal_stop_needs_its_own_decision(tmp_path) -> None:
    w = World(tmp_path)
    log = AnchoredLog(w.anchor)
    rid = log.reserve()
    log.add(ad.EventKind.ADMISSION_REFUSED, reservation_id=rid, check="c6-freeze-or-provenance")
    old = log.write(w.manifest)
    with pytest.raises(ad.AdmissionError, match="its own decision"):
        ad.record_required_stop(w.manifest, old, at=stamp(NOW), qualification_run_ids=NOQ)
    state = _fresh_state(w)
    budget_only = ad.evaluate_campaign_admission(
        state,
        state.pending().reservation_id,
        campaign_dir=w.campaign,
        evidence=w.evidence(),
        capacity_proofs=(),
        now=NOW,
    )
    assert budget_only.refusal_code.value == "c5-admission-or-budget"
    with pytest.raises(ad.AdmissionError, match="its own decision"):  # another refusal's code
        ad.record_required_stop(
            w.manifest, old, at=stamp(NOW), qualification_run_ids=NOQ, decision=budget_only
        )
    assert w.manifest.read_bytes() == old


def _fresh_state(w: World):
    log = AnchoredLog(w.anchor)
    log.reserve()
    return log.state()


# --- repair 2: supplied timestamps and duplicate/conflicting proof material -------------------
#
# Three diagnostic paths whose supplied value is not a marker-bearing string: a future-dated
# capacity proof's `established_at`, a not-yet-issued credential's `issued_at`, and the bytes of
# duplicate or conflicting capacity proofs. For a timestamp, each marker family derives a
# distinctive valid instant, and every rendering of it is prohibited (the supplied string, its
# `isoformat()` and `str()` forms, its date, time and microsecond components and its epoch
# seconds), each verbatim and in the four transformed forms. For proof bytes, the full bytes in
# every form, the marker itself and its tag are prohibited, and so is every 20-character window of
# the supplied proof text, except a window that a control admission with no proof at all (same
# world, same instant) also retains: such text is structural or authoritative, not supplied. The
# retained-detail assertions run before the classification assertions, so a retention regression
# fails on retention.

WINDOW = 20


def _instant(marker: str, *, after: datetime) -> datetime:
    """A valid UTC instant derived from the marker, strictly after `after`, with a nonzero
    six-digit microsecond component."""
    n = int(hashlib.sha256(("instant:" + marker).encode()).hexdigest(), 16)
    t = datetime(2031, 1, 1, tzinfo=UTC) + timedelta(
        seconds=n % (40 * 365 * 86400), microseconds=100_001 + (n >> 64) % 899_998
    )
    assert t > after and t.microsecond >= 100_000
    return t


def _instant_renderings(supplied: str) -> dict[str, str]:
    t = datetime.fromisoformat(supplied[:-1]).replace(tzinfo=UTC)
    return {
        "supplied": supplied,
        "isoformat": t.isoformat(),
        "str": str(t),
        "naive_isoformat": t.replace(tzinfo=None).isoformat(),
        "date": t.strftime("%Y-%m-%d"),
        "time": t.strftime("%H:%M:%S"),
        "microsecond": f"{t.microsecond:06d}",
        "epoch_seconds": str(int(t.timestamp())),
        "epoch_float": repr(t.timestamp()),
    }


def _byte_forms(raw: bytes) -> dict[str, bytes]:
    return {
        "verbatim": raw,
        "sha256_hex": hashlib.sha256(raw).hexdigest().encode("ascii"),
        "base64": base64.b64encode(raw),
        "base64_urlsafe": base64.urlsafe_b64encode(raw),
        "url_encoded": quote(raw, safe="").encode("ascii"),
    }


def _refused(tmp: Path, make) -> Retained:
    """`make(world) -> (evidence, proofs, injected)`; admit through the real `admit()` and return
    what the refusal and its own STOP retained."""
    w = World(tmp)
    evidence, proofs, injected = make(w)
    log = AnchoredLog(w.anchor)
    rid = log.reserve()
    old = log.write(w.manifest)
    result = ad.admit(
        w.manifest,
        old,
        rid,
        campaign_dir=w.campaign,
        evidence=evidence,
        capacity_proofs=proofs,
        now=NOW,
        qualification_run_ids=NOQ,
    )
    raw = w.manifest.read_bytes()
    events = parse_manifest(raw)
    refusal = next(e for e in events if e["kind"] == "admission_refused")
    stop = next(e for e in events if e["kind"] == "campaign_stopped")
    assert stop["trigger_seq"] == refusal["seq"]
    serialized = json.dumps(refusal, sort_keys=True).encode()
    return Retained(result.decision, injected, raw, stop["detail"], serialized)


def _hits(r: Retained, values: dict[str, str], raws: dict[str, bytes] | None = None) -> list:
    haystacks = {
        "manifest": r.manifest,
        "stop_detail": r.stop_detail.encode("utf-8"),
        "refusal": r.refusal,
    }
    needles = [(label, form, n) for label, v in values.items() for form, n in forms(v).items()]
    for label, v in (raws or {}).items():
        needles += [(label, form, n) for form, n in _byte_forms(v).items()]
    return [
        (label, form, where)
        for label, form, needle in needles
        for where, hay in haystacks.items()
        if needle in hay
    ]


def _windows(raw: bytes, control: Retained) -> dict[str, str]:
    """Every WINDOW-character window of the supplied proof text that the control does not
    retain."""
    text = raw.decode("utf-8", "replace")
    out = {}
    for i in range(max(1, len(text) - WINDOW + 1)):
        window = text[i : i + WINDOW]
        if not _hits(control, {"w": window}):
            out[f"window@{i}"] = window
    return out


@pytest.mark.parametrize("family", sorted(MARKERS))
def test_a_future_dated_capacity_proofs_supplied_established_at_is_never_retained(
    tmp_path, family
) -> None:
    marker = MARKERS[family]
    supplied = stamp(_instant(marker, after=NOW))
    proof = capacity_proof(at=supplied)

    r = _refused(tmp_path, lambda w: (w.evidence(), (proof,), supplied))

    assert _check(r, marker) == []
    assert _hits(r, _instant_renderings(supplied), {"proof": proof}) == []
    assert [(f.check, f.reason, f.item, f.expected) for f in r.decision.failures] == [
        (ad.Check.PROVIDER_CAPACITY, ad.Reason.CAPACITY_PROOF_FUTURE_DATED, None, None)
    ]
    assert r.decision.reasons == (ad.CONDITION_5,)
    assert r.stop_detail == (
        "phase_a admission refused: [provider_capacity] provider_capacity_proof_future_dated"
    )


@pytest.mark.parametrize("name", ["harness", "reader", "executor"])
@pytest.mark.parametrize("family", sorted(MARKERS))
def test_a_not_yet_issued_credentials_supplied_issued_at_is_never_retained(
    tmp_path, family, name
) -> None:
    marker = MARKERS[family]
    issued = _instant(marker + ":" + name, after=NOW)
    supplied = stamp(issued)
    expires = stamp(issued + timedelta(days=7, seconds=1))

    def make(w):
        creds = credentials()
        entry = next(c for c in creds if c["name"] == name)
        entry["issued_at"], entry["expires_at"] = supplied, expires
        return w.evidence(cluster_credentials=creds), (w.proof,), supplied

    r = _refused(tmp_path, make)

    assert _check(r, marker) == []
    renderings = _instant_renderings(supplied)
    renderings.update({f"expires_{k}": v for k, v in _instant_renderings(expires).items()})
    assert _hits(r, renderings) == []
    assert [(f.check, f.reason, f.item, f.expected) for f in r.decision.failures] == [
        (ad.Check.CLUSTER_CREDENTIALS, ad.Reason.CREDENTIAL_NOT_YET_ISSUED, name, None)
    ]
    assert r.decision.reasons == (ad.CONDITION_6,)
    assert r.stop_detail == (
        f"phase_a admission refused: [cluster_credentials] cluster_credential_not_yet_issued"
        f" item={name}"
    )


def _marked_proof(marker: str) -> bytes:
    """A capacity proof whose first canonical field carries the marker."""
    doc = json.loads(capacity_proof())
    doc["capacity_usd"] = marker
    return fz.canonical_bytes(doc)


PROOF_SETS = {  # shape -> (proofs from (marker, valid proof), expected reason)
    "duplicate_raw": (lambda m, p: (m.encode(), m.encode()), "CAPACITY_PROOF_DUPLICATE"),
    "duplicate_marked": (lambda m, p: (_marked_proof(m),) * 2, "CAPACITY_PROOF_DUPLICATE"),
    "duplicate_valid_triple": (lambda m, p: (p, p, p), "CAPACITY_PROOF_DUPLICATE"),
    "conflicting_raw": (
        lambda m, p: (m.encode(), (m + "#2").encode()),
        "CAPACITY_PROOF_CONFLICTING",
    ),
    "conflicting_marked_first": (lambda m, p: (_marked_proof(m), p), "CAPACITY_PROOF_CONFLICTING"),
    "conflicting_marked_last": (lambda m, p: (p, _marked_proof(m)), "CAPACITY_PROOF_CONFLICTING"),
    "conflicting_raw_first": (lambda m, p: (m.encode(), p), "CAPACITY_PROOF_CONFLICTING"),
    "conflicting_raw_last": (lambda m, p: (p, m.encode()), "CAPACITY_PROOF_CONFLICTING"),
    "conflicting_two_valid": (
        lambda m, p: (p, capacity_proof(amount="61.00")),
        "CAPACITY_PROOF_CONFLICTING",
    ),
}


@pytest.mark.parametrize("shape", sorted(PROOF_SETS))
@pytest.mark.parametrize("family", sorted(MARKERS))
def test_duplicate_or_conflicting_capacity_proof_material_is_never_retained(
    tmp_path, family, shape
) -> None:
    marker = MARKERS[family]
    build, reason = PROOF_SETS[shape]
    proofs = build(marker, capacity_proof())

    r = _refused(tmp_path / "attack", lambda w: (w.evidence(), proofs, marker))
    control = _refused(tmp_path / "control", lambda w: (w.evidence(), (), marker))
    assert [f.reason for f in control.decision.failures] == [ad.Reason.CAPACITY_PROOF_MISSING]

    assert _check(r, marker) == []
    for i, proof in enumerate(proofs):
        material = _windows(proof, control)
        windows = max(1, len(proof.decode("utf-8", "replace")) - WINDOW + 1)
        assert material and len(material) * 2 >= windows, i  # most of the proof is supplied
        assert _hits(r, material, {f"proof[{i}]": proof}) == [], i
    assert [(f.check, f.reason, f.item, f.expected) for f in r.decision.failures] == [
        (ad.Check.PROVIDER_CAPACITY, getattr(ad.Reason, reason), None, None)
    ]
    assert r.decision.reasons == (ad.CONDITION_5,)
    assert r.stop_detail == (
        "phase_a admission refused: [provider_capacity] " + getattr(ad.Reason, reason).value
    )
