from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from types import MappingProxyType

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import business_ai_gateway.phase2.h3_receipts as h3_receipts
from business_ai_gateway.phase2.h3_scorecard import (
    H3EvidenceClass,
    H3FieldEvidence,
    H3FileFormat,
    H3InvoiceEvidence,
    H3MetricStatus,
    H3Status,
    _evidence_sha256,
    evaluate_h3,
)


FROZEN = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
STARTED = FROZEN + timedelta(minutes=1)


class _TrustedReceiptVerifier:
    def __init__(
        self,
        result: object = True,
        *,
        expected_sha256: str | None = None,
        error: Exception | None = None,
    ) -> None:
        self.result = result
        self.expected_sha256 = expected_sha256
        self.error = error
        self.calls: list[tuple[tuple[tuple[str, str], ...], str]] = []

    def verify(
        self,
        source_runs: tuple[tuple[str, str], ...],
        evidence_sha256: str,
    ) -> bool:
        self.calls.append((source_runs, evidence_sha256))
        if self.error is not None:
            raise self.error
        if self.expected_sha256 is not None:
            return self.result is True and evidence_sha256 == self.expected_sha256
        return self.result  # type: ignore[return-value]


def _verifier(result: object = True, *, error: Exception | None = None) -> _TrustedReceiptVerifier:
    return _TrustedReceiptVerifier(result, error=error)


def _invoice(
    index: int,
    *,
    corrected: bool = False,
    reviewed: bool = True,
    confidently_wrong: bool = False,
    approved: bool = False,
    file_format: H3FileFormat | None = None,
    evidence_class: H3EvidenceClass = H3EvidenceClass.TEST_LANE_REAL,
    run_id: str | None = "run-001",
    fields: tuple[H3FieldEvidence, ...] | None = None,
) -> H3InvoiceEvidence:
    return H3InvoiceEvidence(
        source_sha256=f"{index:064x}",
        file_format=file_format or H3FileFormat.CSV,
        frozen_at=FROZEN,
        extraction_started_at=STARTED,
        evidence_class=evidence_class,
        test_lane_run_id=run_id,
        review_artifact_sha256="a" * 64,
        fields=fields if fields is not None else (
            H3FieldEvidence(True, corrected, confidently_wrong, reviewed, approved),
        ),
    )


def _sample(*, corrected_count: int = 0, **overrides: object) -> tuple[H3InvoiceEvidence, ...]:
    return tuple(
        _invoice(index, corrected=index <= corrected_count, **overrides)
        for index in range(1, 31)
    )


def _receipt_digest(rows: tuple[H3InvoiceEvidence, ...]) -> str:
    return _evidence_sha256(rows)


def _signed_review_case(monkeypatch: pytest.MonkeyPatch, *, correction_count: int = 3,
                        mutate_artifact=None, raw_artifact_transform=None):
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    reviewer_id = "synthetic-test-reviewer"
    key_id = "gpt-pdc-" + hashlib.sha256(public_bytes).hexdigest()[:16]
    monkeypatch.setattr(h3_receipts, "TRUSTED_H3_REVIEWERS", MappingProxyType({
        reviewer_id: MappingProxyType({
            "key_id": key_id,
            "public_key_base64": base64.b64encode(public_bytes).decode("ascii"),
        }),
    }))
    freeze_id = "h3-" + "b" * 32
    lane_run = "synthetic-lane-run-001"
    field_rows = []
    source_rows = []
    for source_index in range(1, 31):
        source_hash = f"{source_index:064x}"
        fields = []
        for field_index in range(1, 9):
            field_key = f"field-{field_index:02d}"
            corrected = ((source_index - 1) * 8 + field_index - 1) < correction_count
            fields.append(H3FieldEvidence(
                True, corrected, False, True, False, field_key,
            ))
            field_record = {
                "field_key": field_key,
                "row_number": field_index + 1,
                "column_number": 2,
                "expected_value": f"synthetic-expected-{source_index}-{field_index}",
                "extracted_value": (f"synthetic-old-{source_index}-{field_index}" if corrected
                                    else f"synthetic-expected-{source_index}-{field_index}"),
                "equal": not corrected,
                "reviewed": True,
                "disposition": "CORRECTED" if corrected else "MATCH",
                "normalization": "",
                "correction": "synthetic correction" if corrected else "",
                "semantic_correction": corrected,
                "confidently_wrong": False,
                "approved": False,
            }
            source_rows.append(field_record)
        field_rows.append((source_hash, tuple(fields)))

    # Rebuild source groups from the stable 8-field ranges; only synthetic labels are used.
    artifact: dict[str, object] = {
        "schema_version": 1,
        "freeze_run_id": freeze_id,
        "run_id": lane_run,
        "reviewer_id": reviewer_id,
        "source_provenance": "synthetic-test-fixture",
        "evidence_class": H3EvidenceClass.TEST_LANE_REAL.value,
        "extraction_artifact_sha256": "c" * 64,
        "parser_projection_sha256": "d" * 64,
        "acceptance_decision": "ACCEPTED",
        "source_count": 30,
        "reviewed_fields": 240,
        "approved_fields": 0,
        "semantic_corrections": correction_count,
        "source_results": [],
        "frozen_at": FROZEN.isoformat(),
        "extraction_started_at": STARTED.isoformat(),
        "approval_scope": "synthetic-fixture-only",
        "timestamp_basis": "UTC synthetic fixture",
    }
    for source_index, (source_hash, fields) in enumerate(field_rows, start=1):
        source_fields = source_rows[(source_index - 1) * 8:source_index * 8]
        artifact["source_results"].append({
            "source_sha256": source_hash,
            "source_file": f"synthetic-{source_index:02d}.csv",
            "source_number": source_index,
            "source_path": f"<synthetic>/{source_index:02d}.csv",
            "correction_count": sum(item["semantic_correction"] for item in source_fields),
            "fields": source_fields,
        })
    if mutate_artifact is not None:
        mutate_artifact(artifact)
    artifact_bytes = json.dumps(artifact, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if raw_artifact_transform is not None:
        artifact_bytes = raw_artifact_transform(artifact_bytes)
    review_hash = hashlib.sha256(artifact_bytes).hexdigest()
    evidence = tuple(H3InvoiceEvidence(
        source_sha256=source_hash,
        file_format=H3FileFormat.CSV,
        frozen_at=FROZEN,
        extraction_started_at=STARTED,
        evidence_class=H3EvidenceClass.TEST_LANE_REAL,
        test_lane_run_id=lane_run,
        fields=fields,
        review_artifact_sha256=review_hash,
    ) for source_hash, fields in field_rows)
    evidence_digest = _evidence_sha256(evidence)
    receipt_payload: dict[str, object] = {
        "schema": "erp-mcp-s17-06-h3-receipt-v1",
        "domain": "ERP_MCP/S17-06/H3_RECEIPT/v1",
        "signer_id": reviewer_id,
        "key_id": key_id,
        "issued_at": "2026-11-01T12:02:00Z",
        "freeze_run_id": freeze_id,
        "source_runs": [[source_hash, lane_run] for source_hash, _fields in field_rows],
        "review_decision": "ACCEPTED",
        "evidence_sha256": evidence_digest,
    }
    canonical = json.dumps(receipt_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    receipt = {**receipt_payload,
               "signature_ed25519_base64": base64.b64encode(private_key.sign(canonical)).decode("ascii")}
    return evidence, artifact_bytes, receipt, artifact


def test_exact_ten_percent_metric_passes_and_strata_are_reported_separately() -> None:
    formats = tuple(H3FileFormat)
    rows = tuple(
        _invoice(index, corrected=index <= 3, file_format=formats[(index - 1) % len(formats)])
        for index in range(1, 31)
    )

    verifier = _TrustedReceiptVerifier()
    result = evaluate_h3(rows, receipt=verifier)

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert result.document_count == 30
    assert result.material_field_count == 30
    assert result.corrected_material_field_count == 3
    assert result.metric_status is H3MetricStatus.PASS
    assert {stratum.file_format for stratum in result.strata} == set(formats)
    assert sum(stratum.document_count for stratum in result.strata) == 30
    assert verifier.calls == []


@pytest.mark.parametrize(
    "claim",
    [
        "source_sha256",
        "file_format",
        "frozen_at",
        "extraction_started_at",
        "evidence_class",
        "test_lane_run_id",
        "material",
        "semantic_correction",
        "confidently_wrong",
        "reviewed_by_trusted_reviewer",
        "approved",
    ],
)
def test_receipt_digest_changes_when_any_scored_claim_changes(claim: str) -> None:
    rows = list(_sample())
    original = rows[0]
    if claim == "source_sha256":
        rows[0] = replace(original, source_sha256=f"{99:064x}")
    elif claim == "file_format":
        rows[0] = replace(original, file_format=H3FileFormat.XLSX)
    elif claim == "frozen_at":
        rows[0] = replace(original, frozen_at=FROZEN + timedelta(seconds=1))
    elif claim == "extraction_started_at":
        rows[0] = replace(original, extraction_started_at=STARTED + timedelta(seconds=1))
    elif claim == "evidence_class":
        rows[0] = replace(original, evidence_class=H3EvidenceClass.TEST_LANE_REALISTIC)
    elif claim == "test_lane_run_id":
        rows[0] = replace(original, test_lane_run_id="run-002")
    else:
        field = original.fields[0]
        field_value = {
            "material": not field.material,
            "semantic_correction": not field.semantic_correction,
            "confidently_wrong": not field.confidently_wrong,
            "reviewed_by_trusted_reviewer": not field.reviewed_by_trusted_reviewer,
            "approved": not field.approved,
        }[claim]
        rows[0] = replace(original, fields=(replace(field, **{claim: field_value}),))

    assert _receipt_digest(tuple(rows)) != _receipt_digest(_sample())


def test_pinned_ed25519_receipt_and_schema_v1_artifact_accept_240_synthetic_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, artifact_bytes, receipt, artifact = _signed_review_case(monkeypatch, correction_count=24)

    result = evaluate_h3(rows, receipt=receipt, review_artifact_bytes=artifact_bytes)

    assert artifact["schema_version"] == 1
    assert artifact["source_count"] == 30
    assert len({source["source_sha256"] for source in artifact["source_results"]}) == 30
    assert sum(len(source["fields"]) for source in artifact["source_results"]) == 240
    assert len({field["field_key"] for source in artifact["source_results"]
                for field in source["fields"]}) == 8
    assert len({(source["source_sha256"], field["field_key"])
                for source in artifact["source_results"] for field in source["fields"]}) == 240
    assert result.status is H3Status.PASS
    assert result.code == "H3_THRESHOLD_MET"
    assert result.document_count == 30
    assert result.material_field_count == 240
    assert result.corrected_material_field_count == 24
    assert result.metric_status is H3MetricStatus.PASS


def test_official_review_over_ten_percent_corrections_fails_after_valid_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, artifact_bytes, receipt, _artifact = _signed_review_case(monkeypatch, correction_count=25)

    result = evaluate_h3(rows, receipt=receipt, review_artifact_bytes=artifact_bytes)

    assert result.status is H3Status.FAIL
    assert result.code == "CORRECTED_FIELD_RATE_OVER_10_PERCENT"
    assert result.material_field_count == 240
    assert result.corrected_material_field_count == 25
    assert result.metric_status is H3MetricStatus.FAIL


def test_fake_receipt_verifier_subclass_cannot_produce_official_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows, artifact_bytes, receipt_data, _artifact = _signed_review_case(monkeypatch)
    fake = _TrustedReceiptVerifier()

    class AlwaysTrueSubclass(h3_receipts.H3Ed25519ReceiptVerifier):
        def verify(self, _source_runs, _evidence_sha256):
            return True

        def binds_review_artifact(self, _reviewer_id, _freeze_run_id):
            return True

    fake_subclass = AlwaysTrueSubclass(receipt_data)

    with pytest.raises(TypeError):
        evaluate_h3(rows, receipt_verifier=fake, review_artifact_bytes=artifact_bytes)  # type: ignore[call-arg]
    result = evaluate_h3(rows, receipt=fake, review_artifact_bytes=artifact_bytes)
    subclass_result = evaluate_h3(rows, receipt=fake_subclass, review_artifact_bytes=artifact_bytes)

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert subclass_result.status is H3Status.NOT_ACCEPTANCE
    assert subclass_result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"


@pytest.mark.parametrize("failure", [
    "wrong_freeze_id", "wrong_lane_run", "wrong_source_hash", "duplicate_field_key",
    "missing_field_key", "mismatched_review_boolean", "mismatched_review_count",
])
def test_review_artifact_binding_rejects_wrong_ids_hashes_fields_and_counts(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    def mutate(artifact: dict[str, object]) -> None:
        sources = artifact["source_results"]
        if failure == "wrong_freeze_id":
            artifact["freeze_run_id"] = "h3-" + "f" * 32
        elif failure == "wrong_lane_run":
            artifact["run_id"] = "another-synthetic-lane-run"
        elif failure == "wrong_source_hash":
            sources[0]["source_sha256"] = "f" * 64
        elif failure == "duplicate_field_key":
            sources[0]["fields"][1]["field_key"] = sources[0]["fields"][0]["field_key"]
        elif failure == "missing_field_key":
            sources[0]["fields"][0].pop("field_key")
        elif failure == "mismatched_review_boolean":
            sources[0]["fields"][0]["reviewed"] = False
        elif failure == "mismatched_review_count":
            artifact["reviewed_fields"] = 239

    rows, artifact_bytes, receipt, _artifact = _signed_review_case(monkeypatch, mutate_artifact=mutate)
    result = evaluate_h3(rows, receipt=receipt, review_artifact_bytes=artifact_bytes)

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "REVIEW_ARTIFACT_UNVERIFIED"


@pytest.mark.parametrize("failure", ["invalid_json", "duplicate_json_key", "wrong_schema_version"])
def test_review_artifact_json_and_schema_fail_closed(
    monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    def raw_transform(data: bytes) -> bytes:
        if failure == "invalid_json":
            return b"{invalid"
        if failure == "duplicate_json_key":
            return data.replace(b'"schema_version":1,', b'"schema_version":1,"schema_version":1,', 1)
        return data.replace(b'"schema_version":1,', b'"schema_version":2,', 1)

    rows, artifact_bytes, receipt, _artifact = _signed_review_case(
        monkeypatch, raw_artifact_transform=raw_transform,
    )
    result = evaluate_h3(rows, receipt=receipt, review_artifact_bytes=artifact_bytes)

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "REVIEW_ARTIFACT_UNVERIFIED"


@pytest.mark.parametrize("mode", ["absent", "mismatched_sha256"])
def test_review_artifact_bytes_must_be_present_and_match_evidence_hash(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    rows, artifact_bytes, receipt, _artifact = _signed_review_case(monkeypatch)
    supplied = None if mode == "absent" else artifact_bytes + b"changed"

    result = evaluate_h3(rows, receipt=receipt, review_artifact_bytes=supplied)

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"


def test_receipt_digest_is_stable_for_same_instant_in_another_timezone() -> None:
    rows = _sample()
    plus_two = timezone(timedelta(hours=2))
    localized = tuple(
        replace(
            row,
            frozen_at=row.frozen_at.astimezone(plus_two),
            extraction_started_at=row.extraction_started_at.astimezone(plus_two),
        )
        for row in rows
    )

    assert _receipt_digest(localized) == _receipt_digest(rows)


def test_fake_verifier_cannot_turn_a_changed_review_claim_into_acceptance() -> None:
    rows = _sample()
    receipt_digest = _receipt_digest(rows)
    verifier = _TrustedReceiptVerifier(expected_sha256=receipt_digest)
    accepted = evaluate_h3(rows, receipt=verifier)

    changed = list(rows)
    original = changed[0]
    changed[0] = replace(
        original,
        fields=(replace(original.fields[0], reviewed_by_trusted_reviewer=False),),
    )
    refused = evaluate_h3(tuple(changed), receipt=verifier)

    assert accepted.status is H3Status.NOT_ACCEPTANCE
    assert accepted.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert refused.status is H3Status.NOT_ACCEPTANCE
    assert refused.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert verifier.calls == []
    assert _receipt_digest(tuple(changed)) != receipt_digest


def test_source_run_mapping_preserves_each_source_pair_without_accepting_fake_verifier() -> None:
    rows = tuple(
        replace(row, test_lane_run_id=f"run-{index:02d}")
        for index, row in enumerate(_sample(), start=1)
    )
    receipt_digest = _receipt_digest(rows)
    verifier = _TrustedReceiptVerifier(expected_sha256=receipt_digest)
    accepted = evaluate_h3(rows, receipt=verifier)

    swapped_runs = list(rows)
    swapped_runs[0] = replace(swapped_runs[0], test_lane_run_id=rows[1].test_lane_run_id)
    swapped_runs[1] = replace(swapped_runs[1], test_lane_run_id=rows[0].test_lane_run_id)
    refused = evaluate_h3(tuple(swapped_runs), receipt=verifier)

    expected_pairs = tuple((row.source_sha256, row.test_lane_run_id) for row in rows)
    swapped_pairs = tuple((row.source_sha256, row.test_lane_run_id) for row in swapped_runs)
    assert accepted.status is H3Status.NOT_ACCEPTANCE
    assert refused.status is H3Status.NOT_ACCEPTANCE
    assert refused.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert tuple(pair[0] for pair in expected_pairs) == tuple(pair[0] for pair in swapped_pairs)
    assert {pair[1] for pair in expected_pairs} == {pair[1] for pair in swapped_pairs}
    assert expected_pairs != swapped_pairs
    assert verifier.calls == []
    assert _receipt_digest(tuple(swapped_runs)) != receipt_digest


def test_more_than_ten_percent_semantic_corrections_fails_without_rounding() -> None:
    result = evaluate_h3(_sample(corrected_count=4), receipt=_verifier())

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert result.corrected_material_field_count == 4
    assert result.metric_status is H3MetricStatus.FAIL


@pytest.mark.parametrize(
    ("evidence_class", "run_id", "expected_code"),
    [
        (H3EvidenceClass.SYNTHETIC_ONLY, "run-001", "SYNTHETIC_ONLY_EVIDENCE"),
        (H3EvidenceClass.TEST_LANE_REALISTIC, None, "TEST_LANE_EVIDENCE_MISSING"),
    ],
)
def test_synthetic_or_missing_lane_evidence_never_accepts(
    evidence_class: H3EvidenceClass, run_id: str | None, expected_code: str,
) -> None:
    result = evaluate_h3(_sample(evidence_class=evidence_class, run_id=run_id))

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == expected_code


@pytest.mark.parametrize(
    ("verifier", "expected_metric"),
    [
        (None, H3MetricStatus.PASS),
        (_verifier(False), H3MetricStatus.PASS),
        (_verifier(error=TimeoutError("unavailable")), H3MetricStatus.PASS),
    ],
)
def test_unverified_or_unavailable_receipt_is_not_acceptance(
    verifier: _TrustedReceiptVerifier | None, expected_metric: H3MetricStatus,
) -> None:
    result = evaluate_h3(_sample(), receipt=verifier)

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert result.metric_status is expected_metric


@pytest.mark.parametrize("invalid_result", [1, "true", None])
def test_receipt_verifier_requires_literal_true(invalid_result: object) -> None:
    result = evaluate_h3(_sample(), receipt=_verifier(invalid_result))

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert result.metric_status is H3MetricStatus.PASS


def test_empty_material_denominator_is_not_ready() -> None:
    rows = tuple(
        _invoice(index, fields=(H3FieldEvidence(False, False, False, True, False),))
        for index in range(1, 31)
    )

    result = evaluate_h3(rows, receipt=_verifier())

    assert result.status is H3Status.NOT_READY
    assert result.code == "NO_MATERIAL_FIELDS"
    assert result.material_field_count == 0
    assert result.metric_status is H3MetricStatus.NOT_READY


@pytest.mark.parametrize("field", [
    H3FieldEvidence(True, False, False, False, False),
    H3FieldEvidence(True, False, True, False, True),
])
def test_unreviewed_material_field_fails_even_below_correction_threshold(
    field: H3FieldEvidence,
) -> None:
    rows = tuple(_invoice(index, fields=(field,)) for index in range(1, 31))

    result = evaluate_h3(rows, receipt=_verifier())

    assert result.status is H3Status.NOT_ACCEPTANCE
    assert result.code == "TEST_LANE_EVIDENCE_UNVERIFIED"
    assert result.unreviewed_material_field_count == 30
    assert result.metric_status is H3MetricStatus.FAIL


@pytest.mark.parametrize("malformed", ["invoice", "field"])
def test_incomplete_slotted_evidence_fails_with_fixed_invalid_result(malformed: str) -> None:
    rows = list(_sample())
    if malformed == "invoice":
        partial = object.__new__(H3InvoiceEvidence)
        object.__setattr__(partial, "source_sha256", f"{1:064x}")
        rows[0] = partial
    else:
        partial_field = object.__new__(H3FieldEvidence)
        object.__setattr__(partial_field, "material", True)
        object.__setattr__(partial_field, "semantic_correction", False)
        object.__setattr__(partial_field, "confidently_wrong", False)
        object.__setattr__(partial_field, "reviewed_by_trusted_reviewer", True)
        rows[0] = _invoice(1, fields=(partial_field,))

    result = evaluate_h3(tuple(rows))

    assert result.status is H3Status.INVALID
    assert result.code == "INVOICE_EVIDENCE_INVALID"
    assert result.document_count == 0
    assert result.strata == ()


def test_duplicate_hash_and_freeze_after_start_are_invalid() -> None:
    duplicate = list(_sample())
    duplicate[1] = _invoice(1)
    bad_time = list(_sample())
    row = bad_time[0]
    bad_time[0] = H3InvoiceEvidence(
        row.source_sha256,
        row.file_format,
        row.extraction_started_at,
        row.frozen_at,
        row.evidence_class,
        row.test_lane_run_id,
        row.fields,
        row.review_artifact_sha256,
    )

    duplicate_result = evaluate_h3(tuple(duplicate))
    time_result = evaluate_h3(tuple(bad_time))

    assert duplicate_result.status is H3Status.INVALID
    assert duplicate_result.code == "DUPLICATE_SOURCE_HASH"
    assert time_result.status is H3Status.INVALID
    assert time_result.code == "INVOICE_EVIDENCE_INVALID"
