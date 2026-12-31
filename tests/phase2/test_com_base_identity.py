"""Offline cases of ``com_base_identity``: what the reader accepts as one base identity and what it refuses."""
from __future__ import annotations

import hashlib
import json

import pytest

from erp_mcp_private_writer.com_base_identity import (
    BaseIdentityError,
    enrollment_record,
    fingerprint_of_record,
    read_enrolled_base_fingerprint,
)

IB = "12345678-1234-4234-8234-123456789abc"
NONCE = "ab" * 32
# written out by hand from the documented canonical form: sorted keys, no spaces, ASCII
CANONICAL = ('{"epoch":1,"infobase_id":"' + IB + '","nonce":"' + NONCE
             + '","schema":"ERP_MCP_BASE_IDENTITY_V1"}')


def test_canonical_record_has_the_sha256_of_its_text():
    assert enrollment_record(infobase_id=IB, epoch=1, nonce=NONCE) == CANONICAL
    assert fingerprint_of_record(CANONICAL) == hashlib.sha256(CANONICAL.encode("ascii")).hexdigest()


def test_epoch_and_nonce_each_change_the_digest():
    base = fingerprint_of_record(CANONICAL)
    assert fingerprint_of_record(enrollment_record(infobase_id=IB, epoch=2, nonce=NONCE)) != base
    assert fingerprint_of_record(enrollment_record(infobase_id=IB, epoch=1, nonce="cd" * 32)) != base


def _with(**changes) -> str:
    value = json.loads(CANONICAL)
    value.update(changes)
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@pytest.mark.parametrize("record", [None, "", 7, CANONICAL.encode("ascii"), "x" * 513, CANONICAL + " " * 600],
                         ids=["none", "empty", "number", "bytes", "oversized", "oversized-record"])
def test_missing_or_oversized_record_is_refused(record):
    with pytest.raises(BaseIdentityError, match="^BASE_IDENTITY_MISSING$"):
        fingerprint_of_record(record)


@pytest.mark.parametrize("record", [
    "not json", "[" * 400, "[]", '"text"', CANONICAL.replace(",", ", "), CANONICAL + "\n",
    json.dumps(json.loads(CANONICAL), separators=(",", ":")).replace('"epoch":1,', ''),
    _with(extra=1), _with(schema="ERP_MCP_BASE_IDENTITY_V2"),
    _with(infobase_id="00000000-0000-0000-0000-000000000000"), _with(infobase_id=IB.upper()),
    _with(epoch=0), _with(epoch=-1), _with(epoch=True), _with(epoch=1.0), _with(epoch="1"), _with(epoch=2**63),
    _with(nonce="ab" * 31), _with(nonce="AB" * 32),
    CANONICAL.replace('{"epoch":1,', '{"epoch":1,"epoch":1,'),
], ids=["not-json", "deep", "list", "string", "spaced", "trailing-newline", "missing-field", "extra-field",
        "schema", "zero-uuid", "upper-uuid", "epoch-0", "epoch-negative", "epoch-bool", "epoch-float",
        "epoch-text", "epoch-too-large", "short-nonce", "upper-nonce", "duplicate-key"])
def test_malformed_or_non_canonical_record_is_refused(record):
    with pytest.raises(BaseIdentityError, match="^BASE_IDENTITY_RECORD_INVALID$"):
        fingerprint_of_record(record)


@pytest.mark.parametrize("bad", [{"epoch": True}, {"epoch": 0}, {"infobase_id": IB.upper()}, {"nonce": None}])
def test_an_administrator_cannot_build_an_invalid_record(bad):
    with pytest.raises(BaseIdentityError):
        enrollment_record(**{"infobase_id": IB, "epoch": 1, "nonce": NONCE, **bad})


def test_refusal_text_carries_no_value_read_from_the_base():
    secret = "business-value-4711"
    with pytest.raises(BaseIdentityError) as caught:
        fingerprint_of_record(secret)
    assert secret not in str(caught.value) and caught.value.__cause__ is None


def test_reader_loads_exactly_the_reviewed_keys():
    """The connection is a stand-in: this checks the call shape only, not 1C."""
    seen = []

    class Storage:
        def Load(self, *args):
            seen.append(args)
            return CANONICAL

    class Connection:
        CommonSettingsStorage = Storage()

    assert read_enrolled_base_fingerprint(Connection()) == fingerprint_of_record(CANONICAL)
    assert seen == [("ERP_MCP_BASE_IDENTITY", "enrollment-v1")]
