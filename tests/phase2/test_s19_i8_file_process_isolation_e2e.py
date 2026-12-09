"""S19 I8 runtime evidence for the Windows file-extraction child boundary.

Runs only generated XLSX bytes through the real extraction entry point. The
test observes the actual child Job Object from inside the child; it does not
start a 1C connection or write business data.
"""
from __future__ import annotations

import ctypes
import multiprocessing
import os
import select
import socket
import zipfile
from ctypes import wintypes

import pytest

from business_ai_gateway.phase2 import intake_extraction as intake
from business_ai_gateway.phase2 import safe_parser as parser
from business_ai_gateway.phase2.intake_extraction import ExtractionState, UploadFormat
from business_ai_gateway.phase2.safe_parser import Status


@pytest.mark.skipif(os.name != "nt", reason="S19 I8 requires a native Windows Job Object")
def test_s19_i8_file_ingestion_uses_job_capped_child_and_keeps_file_data(tmp_path, monkeypatch):
    """A clean twin is review-only; an external relationship is refused in a capped child."""
    observations: list[dict[str, int]] = []
    parent_pid = os.getpid()
    context = multiprocessing.get_context("spawn")

    def observed_run_isolated(data: bytes, **kwargs):
        receiver, sender = context.Pipe(duplex=False)
        try:
            result = parser.run_isolated(
                data,
                _child_target=_ObservedChildTarget(sender),
                **kwargs,
            )
            sender.close()
            assert receiver.poll(20), "Windows parser child did not report its Job Object limits"
            observations.append(receiver.recv())
            return result
        finally:
            receiver.close()
            sender.close()

    monkeypatch.setattr(intake, "run_isolated", observed_run_isolated)

    canary = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    canary.bind(("127.0.0.1", 0))
    canary.listen(1)
    canary.setblocking(False)
    canary_url = f"http://127.0.0.1:{canary.getsockname()[1]}/canary"
    source_path = tmp_path / "synthetic-upload.xlsx"
    sentinel_path = tmp_path / "outside-sentinel.txt"
    original_sentinel = b"S19-I8-SENTINEL-UNCHANGED\n"
    sentinel_path.write_bytes(original_sentinel)

    try:
        clean_bytes = _xlsx()
        source_path.write_bytes(clean_bytes)
        clean_result = intake.extract_upload(source_path.read_bytes(), UploadFormat.XLSX)
        assert clean_result.state is ExtractionState.REVIEW_REQUIRED
        assert len(clean_result.values) == 1
        assert clean_result.values[0].text == "42"
        assert clean_result.proposal_allowed is False

        hostile_path = tmp_path / "synthetic-external-reference.xlsx"
        hostile_path.write_bytes(_xlsx(external_url=canary_url))
        hostile_bytes = hostile_path.read_bytes()
        hostile_result = intake.extract_upload(hostile_bytes, UploadFormat.XLSX)
        assert hostile_result.state is ExtractionState.REFUSED
        assert hostile_result.code == "PARSER_REFUSED"
        assert hostile_result.values == ()
        assert hostile_result.proposal_allowed is False
        assert hostile_path.read_bytes() == hostile_bytes
        assert source_path.read_bytes() == clean_bytes
        assert sentinel_path.read_bytes() == original_sentinel

        # Give a prohibited outbound connect enough time to reach the local canary,
        # without sleeping or ever accepting an application request.
        readable, _, _ = select.select([canary], [], [], 0.25)
        assert not readable, "parser attempted an outbound connection to the local canary"
        assert not multiprocessing.active_children(), "parser child remained alive after extraction"
    finally:
        canary.close()

    assert len(observations) == 2
    for observed in observations:
        assert observed["process_id"] != parent_pid
        assert observed["limit_flags"] == 0x00000100  # JOB_OBJECT_LIMIT_PROCESS_MEMORY
        assert observed["process_memory_limit"] == observed["requested_memory_bytes"]

    print(
        "S19_I8_WINDOWS_CHILD_OBSERVED="
        f"count={len(observations)} parent_pid={parent_pid} "
        f"child_pids={','.join(str(item['process_id']) for item in observations)} "
        f"job_limit_flags=0x{observations[0]['limit_flags']:08X} "
        f"memory_limit_bytes={observations[0]['process_memory_limit']} "
        "clean_twin=REVIEW_REQUIRED hostile_external_ref=REFUSED "
        "canary_connections=0 sentinel=UNCHANGED surviving_children=0"
    )


class _ObservedChildTarget:
    """Instrument the real child setup to report its actual Job Object limits."""

    def __init__(self, report_connection):
        self.report_connection = report_connection

    def __call__(self, connection, data, limits, memory_bytes):
        original = parser._set_windows_process_memory_limit

        def capture_limits(requested_bytes):
            kernel32, job = original(requested_bytes)
            details = _query_job_limits(kernel32, job)
            details["process_id"] = os.getpid()
            details["requested_memory_bytes"] = requested_bytes
            self.report_connection.send(details)
            return kernel32, job

        parser._set_windows_process_memory_limit = capture_limits
        try:
            parser._child_main(connection, data, limits, memory_bytes)
        finally:
            parser._set_windows_process_memory_limit = original
            self.report_connection.close()


def _query_job_limits(kernel32, job) -> dict[str, int]:
    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32.QueryInformationJobObject.argtypes = (
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    )
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    information = ExtendedLimitInformation()
    returned = wintypes.DWORD()
    if not kernel32.QueryInformationJobObject(
        job, 9, ctypes.byref(information), ctypes.sizeof(information), ctypes.byref(returned)
    ):
        raise OSError(ctypes.get_last_error(), "QueryInformationJobObject failed")
    return {
        "limit_flags": int(information.BasicLimitInformation.LimitFlags),
        "process_memory_limit": int(information.ProcessMemoryLimit),
    }


def _xlsx(*, external_url: str | None = None) -> bytes:
    relationship = ""
    if external_url is not None:
        relationship = (
            '<Relationship Id="rId2" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f'Target="{external_url}" TargetMode="External"/>'
        )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0"?><Types '
            'xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="xml" ContentType="application/xml"/></Types>'
        ),
        "xl/workbook.xml": (
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
            'Target="worksheets/sheet1.xml"/>'
            f"{relationship}</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1"><c r="A1"><v>42</v></c></row></sheetData></worksheet>'
        ),
    }
    from io import BytesIO

    output = BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in parts.items():
            archive.writestr(name, content)
    return output.getvalue()
