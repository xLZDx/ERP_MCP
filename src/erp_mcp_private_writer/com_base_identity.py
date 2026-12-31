"""Authenticated identity of one enrolled 1C infobase, for ``windows_com_sta_lane``.

Every identifier measured over COM on 2026-12-31 (infobase identifier constant, exchange nodes, current user and
extension UUIDs; core/DECISION_LOG.md) was equal in a base and its file copy, so none of them can tell the two
apart. The identity is therefore an
enrollment record: the infobase identifier plus an epoch and a random nonce, issued by an administrator and stored
inside the base in the common settings storage of the writer account. The writer account reads its own settings;
its reviewed role has no right to save them.

Rules for the operator of a base:
* issue a new record at enrollment, after every restore and for every copy; the target registry holds the digest;
* a copy taken after enrollment inherits the record until it is enrolled again. Nothing stored inside a base can
  reveal that. The lane also pins the exact database path, and the registry entry must be renewed after a restore.
* the reader does not compare ``infobase_id`` in the record with the connected base: the reviewed writer role may
  not read that constant. A record carried into another base at the pinned path would be admitted, so the
  administrator must check the identifier when issuing the record.

The reader never writes, returns only a digest and puts no value read from the base into an error.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

SETTINGS_OBJECT_KEY = "ERP_MCP_BASE_IDENTITY"
SETTINGS_KEY = "enrollment-v1"
_SCHEMA = "ERP_MCP_BASE_IDENTITY_V1"
_FIELDS = frozenset({"schema", "infobase_id", "epoch", "nonce"})
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_NONCE = re.compile(r"[0-9a-f]{64}")
_MAX_RECORD_CHARS = 512
_MAX_EPOCH = 2**63 - 1


class BaseIdentityError(ValueError):
    """The base has no usable enrollment record. The text is a fixed code."""


def enrollment_record(*, infobase_id: str, epoch: int, nonce: str) -> str:
    """Return the canonical record text that an administrator stores in the base."""
    if (type(infobase_id) is not str or _UUID.fullmatch(infobase_id) is None
            or infobase_id == "00000000-0000-0000-0000-000000000000"
            or type(epoch) is not int or not 1 <= epoch <= _MAX_EPOCH
            or type(nonce) is not str or _NONCE.fullmatch(nonce) is None):
        raise BaseIdentityError("BASE_IDENTITY_RECORD_INVALID")
    return json.dumps({"schema": _SCHEMA, "infobase_id": infobase_id, "epoch": epoch, "nonce": nonce},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def fingerprint_of_record(record: object) -> str:
    """Return the SHA-256 of a canonical record; refuse anything else, so one identity has one digest."""
    if type(record) is not str or not record or len(record) > _MAX_RECORD_CHARS:
        raise BaseIdentityError("BASE_IDENTITY_MISSING")
    try:
        value = json.loads(record)
    except (ValueError, RecursionError):
        raise BaseIdentityError("BASE_IDENTITY_RECORD_INVALID") from None
    if type(value) is not dict or set(value) != _FIELDS or value["schema"] != _SCHEMA:
        raise BaseIdentityError("BASE_IDENTITY_RECORD_INVALID")
    canonical = enrollment_record(infobase_id=value["infobase_id"], epoch=value["epoch"], nonce=value["nonce"])
    if canonical != record:
        raise BaseIdentityError("BASE_IDENTITY_RECORD_INVALID")
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def read_enrolled_base_fingerprint(connection: Any) -> str:
    """``read_base_fingerprint`` for the lane: measure the connected base as the connected account."""
    record = connection.CommonSettingsStorage.Load(SETTINGS_OBJECT_KEY, SETTINGS_KEY)
    return fingerprint_of_record(record)


__all__ = ["BaseIdentityError", "SETTINGS_KEY", "SETTINGS_OBJECT_KEY", "enrollment_record",
           "fingerprint_of_record", "read_enrolled_base_fingerprint"]
