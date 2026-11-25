"""Ed25519 receipt verification for operator-enrolled S17-06 reviewers."""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from datetime import datetime
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_FREEZE_RUN = re.compile(r"h3-[0-9a-f]{32}\Z", re.ASCII)
_RECEIPT_FIELDS = {
    "schema", "domain", "signer_id", "key_id", "issued_at", "freeze_run_id",
    "source_runs", "review_decision", "evidence_sha256", "signature_ed25519_base64",
}

# Operator-authorized Personal DC signing key for the scoped S17-06 GPT review delegation.
# Never place a private key here; the matching DPAPI-protected key stays on the workstation.
TRUSTED_H3_REVIEWERS: Mapping[str, Mapping[str, str]] = MappingProxyType({
    "gpt-authorized-reviewer": MappingProxyType({
        "key_id": "gpt-pdc-31af788313724031",
        "public_key_base64": "1JWi9AgStbAh7+IrELUUxNQYeQtarJe85DMkL87Mlfw=",
    }),
})


class H3Ed25519ReceiptVerifier:
    """Verify an exact signed H3 payload using a key enrolled for its reviewer principal."""

    __slots__ = ("_receipt_bytes",)

    def __init__(
        self,
        receipt: object,
    ) -> None:
        try:
            receipt_bytes = json.dumps(
                receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
            ).encode("ascii")
        except (TypeError, ValueError, UnicodeError):
            receipt_bytes = None
        object.__setattr__(self, "_receipt_bytes", receipt_bytes)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("receipt verifier state is immutable")

    def _load_receipt(self) -> dict[str, object] | None:
        receipt_bytes = self._receipt_bytes
        if type(receipt_bytes) is not bytes:
            return None
        try:
            receipt = json.loads(receipt_bytes.decode("ascii"))
        except (ValueError, UnicodeError, TypeError, RecursionError):
            return None
        return receipt if type(receipt) is dict else None

    def verify(
        self,
        source_runs: tuple[tuple[str, str], ...],
        evidence_sha256: str,
    ) -> bool:
        receipt = self._load_receipt()
        if receipt is None or set(receipt) != _RECEIPT_FIELDS:
            return False
        signer_id = receipt.get("signer_id")
        if not isinstance(signer_id, str):
            return False
        trusted = TRUSTED_H3_REVIEWERS.get(signer_id)
        if not isinstance(trusted, Mapping):
            return False
        try:
            if (receipt["schema"] != "erp-mcp-s17-06-h3-receipt-v1"
                    or receipt["domain"] != "ERP_MCP/S17-06/H3_RECEIPT/v1"
                    or receipt["key_id"] != trusted["key_id"]
                    or receipt["review_decision"] != "ACCEPTED"
                    or receipt["evidence_sha256"] != evidence_sha256
                    or not isinstance(receipt["freeze_run_id"], str)
                    or not _FREEZE_RUN.fullmatch(receipt["freeze_run_id"])
                    or not _SHA256.fullmatch(evidence_sha256)):
                return False
            issued_at_text = receipt["issued_at"]
            if not isinstance(issued_at_text, str):
                return False
            issued_at = datetime.fromisoformat(issued_at_text.replace("Z", "+00:00"))
            if issued_at.tzinfo is None or issued_at.utcoffset() is None:
                return False
            pairs = receipt["source_runs"]
            if (not isinstance(pairs, list) or len(pairs) != 30
                    or pairs != [[source_hash, run_id] for source_hash, run_id in source_runs]
                    or any(not _SHA256.fullmatch(pair[0]) or not isinstance(pair[1], str) or not pair[1]
                           for pair in pairs)
                    or len({pair[0] for pair in pairs}) != 30):
                return False
            public_bytes = base64.b64decode(trusted["public_key_base64"], validate=True)
            if (len(public_bytes) != 32
                    or "gpt-pdc-" + hashlib.sha256(public_bytes).hexdigest()[:16] != trusted["key_id"]):
                return False
            signature = base64.b64decode(receipt["signature_ed25519_base64"], validate=True)
            payload = {key: receipt[key] for key in receipt if key != "signature_ed25519_base64"}
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            Ed25519PublicKey.from_public_bytes(public_bytes).verify(signature, canonical)
            return True
        except (KeyError, TypeError, ValueError, UnicodeError, binascii.Error, InvalidSignature):
            return False

    def binds_review_artifact(self, reviewer_id: str, freeze_run_id: str) -> bool:
        """Bind an already-verified receipt to the reviewer's artifact and freeze."""
        receipt = self._load_receipt()
        if receipt is None:
            return False
        try:
            signer_id = receipt["signer_id"]
            trusted = TRUSTED_H3_REVIEWERS.get(signer_id)
            return (
                type(reviewer_id) is str
                and type(freeze_run_id) is str
                and reviewer_id == signer_id
                and receipt["freeze_run_id"] == freeze_run_id
                and isinstance(trusted, Mapping)
                and receipt["key_id"] == trusted["key_id"]
            )
        except (KeyError, TypeError, AttributeError):
            return False
