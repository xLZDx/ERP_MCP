"""Month period of the native close-status diagnostic as 1C receives it (fakes only)."""

from __future__ import annotations

import datetime as dt
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from scripts.real1c import period_status_native_readonly as status


def _onec_sees(value):
    """Model of the pywin32 COM border on a non-UTC machine, independent of the diagnostic: naive means local time."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=ZoneInfo("Europe/Chisinau"))
    return value.astimezone(dt.UTC).replace(tzinfo=None)


@pytest.mark.parametrize("month,first_day", [
    ("2025-12", dt.datetime(2025, 12, 1)),
    ("2026-06", dt.datetime(2026, 6, 1)),
], ids=["winter", "summer"])
def test_the_month_reaches_1c_as_its_first_day(monkeypatch, month, first_day):
    assert _onec_sees(first_day) < first_day  # a naive value would arrive in the previous month
    received = []

    def create_status(manager, period, organization):
        received.append(period)
        raise RuntimeError("stop after the period crossed the border")

    conn = SimpleNamespace(
        NewObject=lambda name: object(),
        ЗакрытиеМесяца=SimpleNamespace(СоздатьДетальныйСтатусЗакрытияМесяца=create_status),
    )
    oracle = SimpleNamespace(
        _conn=conn,
        platform_and_config=lambda: {},
        rows=lambda query, columns: [{"Ссылка": object(), "ПометкаУдаления": False}],
    )
    monkeypatch.setattr(status, "Oracle", lambda: oracle)
    monkeypatch.setattr(status, "metadata_names", lambda connection: [])
    monkeypatch.setattr(status, "_verify_export_metadata_matches_live", lambda metadata, names: {})
    monkeypatch.setattr(sys, "argv", ["period_status", "--period", month])

    assert status.main() == 2  # the fake stops the run right after the period is handed over
    assert [_onec_sees(value) for value in received] == [first_day]


@pytest.mark.parametrize("month", ["2026-13", "2026-00", "2026", "June", "2026-06-01", ""])
def test_a_malformed_month_is_refused(month):
    with pytest.raises(ValueError, match="^PERIOD_MONTH_INVALID$"):
        status._period_date(month)
