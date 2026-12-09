from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime
from types import MappingProxyType

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import business_ai_gateway.phase2.h3_receipts as h3_receipts
from business_ai_gateway.phase2.h3_receipts import H3Ed25519ReceiptVerifier, TRUSTED_H3_REVIEWERS


def _signed_receipt(monkeypatch: pytest.MonkeyPatch | None = None):
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    key_id = "gpt-pdc-" + hashlib.sha256(public_bytes).hexdigest()[:16]
    trusted = {"gpt-reviewer": {
        "key_id": key_id,
        "public_key_base64": base64.b64encode(public_bytes).decode("ascii"),
    }}
    if monkeypatch is not None:
        monkeypatch.setattr(h3_receipts, "TRUSTED_H3_REVIEWERS", MappingProxyType({
            "gpt-reviewer": MappingProxyType(trusted["gpt-reviewer"]),
        }))
    source_runs = tuple((f"{index:064x}", f"lane-run-{index:02d}") for index in range(1, 31))
    evidence_sha256 = "e" * 64
    payload: dict[str, object] = {
        "schema": "erp-mcp-s17-06-h3-receipt-v1",
        "domain": "ERP_MCP/S17-06/H3_RECEIPT/v1",
        "signer_id": "gpt-reviewer",
        "key_id": key_id,
        "issued_at": datetime.now(UTC).isoformat(),
        "freeze_run_id": "h3-" + "a" * 32,
        "source_runs": [[digest, run_id] for digest, run_id in source_runs],
        "review_decision": "ACCEPTED",
        "evidence_sha256": evidence_sha256,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    receipt = {**payload, "signature_ed25519_base64": base64.b64encode(private_key.sign(canonical)).decode("ascii")}
    return receipt, source_runs, evidence_sha256


def test_valid_ed25519_receipt_verifies_exact_source_run_pairs_and_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt, source_runs, evidence_sha256 = _signed_receipt(monkeypatch)

    assert H3Ed25519ReceiptVerifier(receipt).verify(source_runs, evidence_sha256) is True


def test_verifier_snapshots_receipt_and_rejects_instance_method_replacement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    receipt, source_runs, evidence_sha256 = _signed_receipt(monkeypatch)
    verifier = H3Ed25519ReceiptVerifier(receipt)

    receipt["signer_id"] = "mutated-input"
    receipt["freeze_run_id"] = "h3-" + "f" * 32
    receipt["signature_ed25519_base64"] = "invalid"

    assert verifier.verify(source_runs, evidence_sha256) is True
    assert verifier.binds_review_artifact("gpt-reviewer", "h3-" + "a" * 32) is True
    with pytest.raises(AttributeError, match="immutable"):
        verifier.verify = lambda *_args: False  # type: ignore[method-assign]


def test_default_registry_has_enrolled_personal_dc_key_and_rejects_unknown_or_tampered_receipts() -> None:
    enrolled = TRUSTED_H3_REVIEWERS["gpt-authorized-reviewer"]
    assert enrolled["key_id"] == "gpt-pdc-31af788313724031"
    assert base64.b64decode(enrolled["public_key_base64"], validate=True) == bytes.fromhex(
        "d495a2f40812b5b021efe22b10b514c4d418790b5aac97bce433242fcecc95fc"
    )

    receipt, source_runs, evidence_sha256 = _signed_receipt()
    default_verifier = H3Ed25519ReceiptVerifier(receipt)
    assert default_verifier.verify(source_runs, evidence_sha256) is False
    registered_identity_with_forged_signature = {
        **receipt,
        "signer_id": "gpt-authorized-reviewer",
        "signature_ed25519_base64": base64.b64encode(b"x" * 64).decode("ascii"),
    }
    assert H3Ed25519ReceiptVerifier(registered_identity_with_forged_signature).verify(
        source_runs, evidence_sha256,
    ) is False


def test_receipt_rejects_changed_source_run_pair() -> None:
    receipt, source_runs, evidence_sha256 = _signed_receipt()
    changed = (*source_runs[:-1], (source_runs[-1][0], "another-lane-run"))

    assert H3Ed25519ReceiptVerifier(receipt).verify(changed, evidence_sha256) is False


def test_receipt_rejects_changed_evidence_digest() -> None:
    receipt, source_runs, evidence_sha256 = _signed_receipt()

    assert H3Ed25519ReceiptVerifier(receipt).verify(source_runs, "f" * 64) is False
    assert evidence_sha256 != "f" * 64


def test_receipt_rejects_untrusted_signer(monkeypatch: pytest.MonkeyPatch) -> None:
    receipt, source_runs, evidence_sha256 = _signed_receipt(monkeypatch)

    assert H3Ed25519ReceiptVerifier({**receipt, "signer_id": "untrusted"}).verify(
        source_runs, evidence_sha256,
    ) is False


def test_receipt_rejects_malformed_signature_and_payload_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    receipt, source_runs, evidence_sha256 = _signed_receipt(monkeypatch)
    bad_signature = {**receipt, "signature_ed25519_base64": "%%%"}
    extra_field = {**receipt, "unexpected": "field"}
    bad_pairs = {**receipt, "source_runs": receipt["source_runs"][:-1]}  # type: ignore[index]

    for malformed in (bad_signature, extra_field, bad_pairs):
        assert H3Ed25519ReceiptVerifier(malformed).verify(source_runs, evidence_sha256) is False


def test_verifier_refuses_arbitrary_trust_registry_injection() -> None:
    with pytest.raises(TypeError):
        H3Ed25519ReceiptVerifier({}, {})  # type: ignore[call-arg]
