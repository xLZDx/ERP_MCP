"""Value-free, fail-closed scorecard for the frozen S17 H3 evaluation."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum

from business_ai_gateway.phase2.h3_receipts import H3Ed25519ReceiptVerifier

__all__ = [
    "H3EvidenceClass", "H3FileFormat", "H3FieldEvidence",
    "H3InvoiceEvidence", "H3MetricStatus", "H3Scorecard", "H3Status", "H3Stratum",
    "evaluate_h3",
]

_SHA256 = re.compile(r"[0-9a-f]{64}\Z", re.ASCII)
_FREEZE_RUN = re.compile(r"h3-[0-9a-f]{32}\Z", re.ASCII)
H3_SAMPLE_SIZE = 30


class H3FileFormat(StrEnum):
    XLSX = "xlsx"
    CSV = "csv"
    PDF = "pdf"
    IMAGE = "image"


class H3EvidenceClass(StrEnum):
    TEST_LANE_REAL = "TEST_LANE_REAL"
    TEST_LANE_REALISTIC = "TEST_LANE_REALISTIC"
    SYNTHETIC_ONLY = "SYNTHETIC_ONLY"


class H3Status(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_READY = "NOT_READY"
    NOT_ACCEPTANCE = "NOT_ACCEPTANCE"
    INVALID = "INVALID"


class H3MetricStatus(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    NOT_READY = "NOT_READY"
    INVALID = "INVALID"


@dataclass(frozen=True, slots=True)
class H3FieldEvidence:
    material: bool
    semantic_correction: bool
    confidently_wrong: bool
    reviewed_by_trusted_reviewer: bool
    approved: bool
    field_key: str | None = None


@dataclass(frozen=True, slots=True)
class H3InvoiceEvidence:
    source_sha256: str
    file_format: H3FileFormat
    frozen_at: datetime
    extraction_started_at: datetime
    evidence_class: H3EvidenceClass
    test_lane_run_id: str | None
    fields: tuple[H3FieldEvidence, ...]
    review_artifact_sha256: str


@dataclass(frozen=True, slots=True)
class H3Stratum:
    file_format: H3FileFormat
    document_count: int
    material_field_count: int
    corrected_material_field_count: int
    unreviewed_material_field_count: int
    confidently_wrong_unreviewed_approved_count: int

    @property
    def within_correction_threshold(self) -> bool:
        return (self.material_field_count > 0
                and self.corrected_material_field_count * 10 <= self.material_field_count)


@dataclass(frozen=True, slots=True)
class H3Scorecard:
    """Acceptance status is separate from `metric_status`, which describes arithmetic only."""

    status: H3Status
    code: str
    document_count: int = 0
    material_field_count: int = 0
    corrected_material_field_count: int = 0
    unreviewed_material_field_count: int = 0
    confidently_wrong_unreviewed_approved_count: int = 0
    strata: tuple[H3Stratum, ...] = ()
    metric_status: H3MetricStatus = H3MetricStatus.NOT_READY


def evaluate_h3(
    evidence: object, *, receipt: object | None = None,
    review_artifact_bytes: bytes | None = None,
) -> H3Scorecard:
    """Score counts; require a trusted receipt verifier before reporting acceptance status."""
    if type(evidence) is not tuple or any(type(row) is not H3InvoiceEvidence for row in evidence):
        return H3Scorecard(H3Status.INVALID, "EVIDENCE_SHAPE_INVALID",
                           metric_status=H3MetricStatus.INVALID)
    if len(evidence) != H3_SAMPLE_SIZE:
        return H3Scorecard(H3Status.NOT_READY, "SAMPLE_SIZE_NOT_30",
                           document_count=len(evidence), metric_status=H3MetricStatus.NOT_READY)
    hashes: set[str] = set()
    synthetic_only = False
    for row in evidence:
        if not _invoice_valid(row):
            return H3Scorecard(H3Status.INVALID, "INVOICE_EVIDENCE_INVALID",
                               metric_status=H3MetricStatus.INVALID)
        if row.source_sha256 in hashes:
            return H3Scorecard(H3Status.INVALID, "DUPLICATE_SOURCE_HASH",
                               metric_status=H3MetricStatus.INVALID)
        hashes.add(row.source_sha256)
        synthetic_only |= row.evidence_class is H3EvidenceClass.SYNTHETIC_ONLY

    formats = tuple(H3FileFormat)
    strata: list[H3Stratum] = []
    for file_format in formats:
        rows = tuple(row for row in evidence if row.file_format is file_format)
        if not rows:
            continue
        fields = tuple(field for row in rows for field in row.fields if field.material)
        strata.append(H3Stratum(
            file_format=file_format,
            document_count=len(rows),
            material_field_count=len(fields),
            corrected_material_field_count=sum(field.semantic_correction for field in fields),
            unreviewed_material_field_count=sum(not field.reviewed_by_trusted_reviewer for field in fields),
            confidently_wrong_unreviewed_approved_count=sum(
                field.confidently_wrong and field.approved and not field.reviewed_by_trusted_reviewer
                for field in fields
            ),
        ))

    material_count = sum(item.material_field_count for item in strata)
    corrected_count = sum(item.corrected_material_field_count for item in strata)
    unreviewed_count = sum(item.unreviewed_material_field_count for item in strata)
    unsafe_count = sum(item.confidently_wrong_unreviewed_approved_count for item in strata)
    if material_count == 0:
        return H3Scorecard(H3Status.NOT_READY, "NO_MATERIAL_FIELDS", H3_SAMPLE_SIZE,
                           strata=tuple(strata), metric_status=H3MetricStatus.NOT_READY)
    if synthetic_only:
        acceptance_status, code = H3Status.NOT_ACCEPTANCE, "SYNTHETIC_ONLY_EVIDENCE"
    elif any(row.test_lane_run_id is None for row in evidence):
        acceptance_status, code = H3Status.NOT_ACCEPTANCE, "TEST_LANE_EVIDENCE_MISSING"
    elif type(receipt) is not dict:
        acceptance_status, code = H3Status.NOT_ACCEPTANCE, "TEST_LANE_EVIDENCE_UNVERIFIED"
    else:
        try:
            # Construct the verifier inside this trusted boundary. Callers can provide receipt
            # data, but cannot inject or monkeypatch the verifier instance used for acceptance.
            receipt_verifier = H3Ed25519ReceiptVerifier(receipt)
            review_artifact_sha256 = (
                hashlib.sha256(review_artifact_bytes).hexdigest()
                if type(review_artifact_bytes) is bytes else None
            )
            review_bytes_hash_matches = all(
                review_artifact_sha256 == row.review_artifact_sha256 for row in evidence
            )
            receipt_verified = review_bytes_hash_matches and receipt_verifier.verify(
                _source_run_pairs(evidence),
                _evidence_sha256(evidence),
            ) is True
        except Exception:  # noqa: BLE001 - an unavailable verifier cannot establish acceptance
            receipt_verified = False
        if receipt_verified:
            review_artifact = _load_review_artifact(review_artifact_bytes)
            artifact_bound = (
                review_artifact is not None
                and _review_artifact_matches(review_artifact, evidence)
                and receipt_verifier.binds_review_artifact(
                    review_artifact["reviewer_id"], review_artifact["freeze_run_id"]
                )
            )
            if not artifact_bound:
                acceptance_status, code = H3Status.NOT_ACCEPTANCE, "REVIEW_ARTIFACT_UNVERIFIED"
            elif unreviewed_count:
                acceptance_status, code = H3Status.FAIL, "MATERIAL_FIELD_NOT_REVIEWED_BY_TRUSTED_REVIEWER"
            elif unsafe_count:
                acceptance_status, code = H3Status.FAIL, "CONFIDENTLY_WRONG_FIELD_APPROVED_UNREVIEWED"
            elif corrected_count * 10 > material_count:
                acceptance_status, code = H3Status.FAIL, "CORRECTED_FIELD_RATE_OVER_10_PERCENT"
            else:
                acceptance_status, code = H3Status.PASS, "H3_THRESHOLD_MET"
        else:
            acceptance_status, code = H3Status.NOT_ACCEPTANCE, "TEST_LANE_EVIDENCE_UNVERIFIED"

    if unreviewed_count:
        metric_status = H3MetricStatus.FAIL
    elif unsafe_count:
        metric_status = H3MetricStatus.FAIL
    elif corrected_count * 10 > material_count:
        metric_status = H3MetricStatus.FAIL
    else:
        metric_status = H3MetricStatus.PASS
    return H3Scorecard(acceptance_status, code, H3_SAMPLE_SIZE, material_count, corrected_count,
                       unreviewed_count, unsafe_count, tuple(strata), metric_status)


def _invoice_valid(row: H3InvoiceEvidence) -> bool:
    try:
        if (type(row.source_sha256) is not str or _SHA256.fullmatch(row.source_sha256) is None
                or type(row.file_format) is not H3FileFormat
                or type(row.evidence_class) is not H3EvidenceClass
                or type(row.review_artifact_sha256) is not str
                or _SHA256.fullmatch(row.review_artifact_sha256) is None
                or not _aware(row.frozen_at) or not _aware(row.extraction_started_at)
                or row.frozen_at >= row.extraction_started_at
                or (row.test_lane_run_id is not None
                    and (type(row.test_lane_run_id) is not str
                         or not row.test_lane_run_id.strip()))
                or type(row.fields) is not tuple
                or any(not _field_valid(field) for field in row.fields)):
            return False
    except Exception:  # noqa: BLE001 - malformed slotted evidence must fail closed
        return False
    return True


def _source_run_pairs(
    evidence: tuple[H3InvoiceEvidence, ...],
) -> tuple[tuple[str, str], ...]:
    """Keep each frozen source bound to the run that processed that source."""
    pairs: list[tuple[str, str]] = []
    for row in evidence:
        run_id = row.test_lane_run_id
        if run_id is not None:
            pairs.append((row.source_sha256, run_id))
    return tuple(pairs)


def _evidence_sha256(evidence: tuple[H3InvoiceEvidence, ...]) -> str:
    """Digest every scorecard claim so a receipt must attest the exact scored payload.

    The digest deliberately excludes invoice contents: source hashes identify the frozen files,
    while the per-field booleans and run metadata bind the metric and review claims to the
    verifier's authenticated lane receipt.
    """
    payload = {
        "domain": "ERP_MCP/S17-06/H3_EVIDENCE/v2",
        "invoices": [
            {
                "source_sha256": row.source_sha256,
                "file_format": row.file_format.value,
                "frozen_at": row.frozen_at.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                "extraction_started_at": row.extraction_started_at.astimezone(timezone.utc).isoformat(
                    timespec="microseconds"
                ),
                "evidence_class": row.evidence_class.value,
                "test_lane_run_id": row.test_lane_run_id,
                "review_artifact_sha256": row.review_artifact_sha256,
                "fields": [
                    {
                        "material": field.material,
                        "semantic_correction": field.semantic_correction,
                        "confidently_wrong": field.confidently_wrong,
                        "reviewed_by_trusted_reviewer": field.reviewed_by_trusted_reviewer,
                        "approved": field.approved,
                        "field_key": field.field_key,
                    }
                    for field in row.fields
                ],
            }
            for row in evidence
        ],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _field_valid(field: object) -> bool:
    if type(field) is not H3FieldEvidence:
        return False
    try:
        return (field.field_key is None or (
                    type(field.field_key) is str and bool(field.field_key.strip())
                )) and all(type(value) is bool for value in (
            field.material, field.semantic_correction, field.confidently_wrong,
            field.reviewed_by_trusted_reviewer, field.approved))
    except Exception:  # noqa: BLE001 - malformed slotted evidence must fail closed
        return False


def _aware(value: object) -> bool:
    return type(value) is datetime and value.tzinfo is not None and value.utcoffset() is not None


def _load_review_artifact(artifact_bytes: object) -> dict[str, object] | None:
    if type(artifact_bytes) is not bytes:
        return None

    def reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    try:
        artifact = json.loads(artifact_bytes.decode("utf-8"), object_pairs_hook=reject_duplicate_keys)
    except (ValueError, UnicodeError, TypeError, RecursionError):
        return None
    if type(artifact) is not dict:
        return None
    return artifact


def _review_artifact_matches(
    artifact: dict[str, object], evidence: tuple[H3InvoiceEvidence, ...],
) -> bool:
    required = {
        "schema_version", "freeze_run_id", "run_id", "reviewer_id", "source_provenance",
        "evidence_class", "extraction_artifact_sha256", "parser_projection_sha256",
        "acceptance_decision", "source_count", "reviewed_fields", "approved_fields",
        "semantic_corrections", "source_results", "frozen_at", "extraction_started_at",
        "approval_scope", "timestamp_basis",
    }
    if set(artifact) != required or type(artifact.get("schema_version")) is not int:
        return False
    if artifact.get("schema_version") != 1 or artifact.get("acceptance_decision") != "ACCEPTED":
        return False
    if (type(artifact.get("freeze_run_id")) is not str
            or _FREEZE_RUN.fullmatch(artifact["freeze_run_id"]) is None
            or type(artifact.get("run_id")) is not str
            or not artifact["run_id"].strip()
            or type(artifact.get("reviewer_id")) is not str
            or not artifact["reviewer_id"].strip()
            or type(artifact.get("source_provenance")) is not str
            or not artifact["source_provenance"].strip()
            or type(artifact.get("evidence_class")) is not str
            or type(artifact.get("approval_scope")) is not str
            or not artifact["approval_scope"].strip()
            or type(artifact.get("timestamp_basis")) is not str
            or not artifact["timestamp_basis"].strip()):
        return False
    run_id = artifact["run_id"]
    hashes = tuple(row.source_sha256 for row in evidence)
    if (artifact["source_count"] != H3_SAMPLE_SIZE
            or type(artifact["source_count"]) is not int
            or len(set(hashes)) != H3_SAMPLE_SIZE
            or any(row.test_lane_run_id != run_id for row in evidence)
            or any(row.evidence_class.value != artifact["evidence_class"] for row in evidence)):
        return False
    for digest_key in ("extraction_artifact_sha256", "parser_projection_sha256"):
        if type(artifact[digest_key]) is not str or _SHA256.fullmatch(artifact[digest_key]) is None:
            return False
    if type(artifact["frozen_at"]) is not str or type(artifact["extraction_started_at"]) is not str:
        return False
    try:
        frozen_at = datetime.fromisoformat(artifact["frozen_at"].replace("Z", "+00:00"))
        extraction_started_at = datetime.fromisoformat(
            artifact["extraction_started_at"].replace("Z", "+00:00")
        )
    except ValueError:
        return False
    if (not _aware(frozen_at) or not _aware(extraction_started_at)
            or any(row.frozen_at != frozen_at or row.extraction_started_at != extraction_started_at
                   for row in evidence)):
        return False
    source_results = artifact["source_results"]
    if type(source_results) is not list or len(source_results) != H3_SAMPLE_SIZE:
        return False
    source_map: dict[str, dict[str, object]] = {}
    for source in source_results:
        if (type(source) is not dict
                or set(source) != {"source_sha256", "source_file", "source_number", "source_path",
                                   "correction_count", "fields"}
                or type(source.get("source_sha256")) is not str
                or type(source.get("fields")) is not list
                or type(source.get("source_file")) is not str
                or type(source.get("source_path")) is not str
                or type(source.get("source_number")) is not int
                or type(source.get("correction_count")) is not int):
            return False
        source_hash = source["source_sha256"]
        if source_hash in source_map:
            return False
        source_map[source_hash] = source
    if set(source_map) != set(hashes):
        return False

    material_total = reviewed_total = approved_total = corrections_total = 0
    global_field_ids: set[tuple[str, str]] = set()
    for row in evidence:
        source_record = source_map[row.source_sha256]
        source_fields = source_record["fields"]
        if type(source_fields) is not list or len(source_fields) != len(row.fields):
            return False
        evidence_fields: dict[str, H3FieldEvidence] = {}
        for field in row.fields:
            if type(field.field_key) is not str or field.field_key in evidence_fields:
                return False
            evidence_fields[field.field_key] = field
        artifact_fields: dict[str, dict[str, object]] = {}
        for field in source_fields:
            field_keys = {"field_key", "row_number", "column_number", "expected_value", "extracted_value",
                          "equal", "reviewed", "disposition", "normalization", "correction",
                          "semantic_correction", "confidently_wrong", "approved"}
            if (type(field) is not dict or set(field) != field_keys
                    or type(field.get("field_key")) is not str
                    or not field["field_key"].strip()
                    or type(field.get("row_number")) is not int
                    or type(field.get("column_number")) is not int
                    or type(field.get("expected_value")) is not str
                    or type(field.get("extracted_value")) is not str
                    or type(field.get("disposition")) is not str
                    or type(field.get("normalization")) is not str
                    or type(field.get("correction")) is not str
                    or any(type(field.get(key)) is not bool for key in (
                        "equal", "reviewed", "semantic_correction", "confidently_wrong", "approved"))):
                return False
            key = field["field_key"]
            if key in artifact_fields:
                return False
            artifact_fields[key] = field
        if set(artifact_fields) != set(evidence_fields):
            return False
        for key, claimed in artifact_fields.items():
            field_id = (row.source_sha256, key)
            if field_id in global_field_ids:
                return False
            global_field_ids.add(field_id)
            field = evidence_fields[key]
            if (not field.material
                    or field.reviewed_by_trusted_reviewer != claimed["reviewed"]
                    or field.approved != claimed["approved"]
                    or field.semantic_correction != claimed["semantic_correction"]
                    or field.confidently_wrong != claimed["confidently_wrong"]):
                return False
            material_total += 1
            reviewed_total += int(claimed["reviewed"])
            approved_total += int(claimed["approved"])
            corrections_total += int(claimed["semantic_correction"])
        source_corrections = sum(
            bool(claimed["semantic_correction"]) for claimed in artifact_fields.values()
        )
        if (type(source_record.get("correction_count")) is not int
                or source_record["correction_count"] != source_corrections):
            return False
    return (
        len(global_field_ids) == 240
        and material_total == 240
        and artifact["reviewed_fields"] == reviewed_total == 240
        and artifact["approved_fields"] == approved_total
        and artifact["semantic_corrections"] == corrections_total
        and type(artifact["reviewed_fields"]) is int
        and type(artifact["approved_fields"]) is int
        and type(artifact["semantic_corrections"]) is int
    )
