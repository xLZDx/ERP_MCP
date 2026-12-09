"""Functional tests for LANE-ACCESS-01 (turnover account scope, counterparty summary, wizard isolation).

Expected values come from the acceptance criteria, not from the implementation output.
No network, Docker, database or secrets are used. DB/Docker/live-gateway behavior is NOT_RUN here.
"""
from __future__ import annotations

import hashlib
from decimal import Decimal
import importlib.util
import sys
from pathlib import Path

import pytest

from business_ai_gateway import semantic
from business_ai_gateway.supplier_debt_summary import summarize_counterparty_accounts

ROOT = Path(__file__).resolve().parents[1]


def _load_wizard():
    path = ROOT / "scripts" / "remote" / "qualification_wizard.py"
    spec = importlib.util.spec_from_file_location("lane_access_wizard_under_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


wizard = _load_wizard()

# ---------------------------------------------------------------- criterion 1

OUTPUT_FIELDS = {name: f"F_{name}" for name in semantic.ACCOUNT_TURNOVERS_FIELDS}
COMPANY = "11111111-2222-3333-4444-555555555555"
PERIOD = {"start_period": "2026-01-01T00:00:00+00:00", "end_period": "2026-01-31T00:00:00+00:00"}


def _accounts(n: int) -> list[dict[str, str]]:
    return [
        {"code": f"{1 + i // 1000}.{i % 1000}", "account_key": f"00000000-0000-4000-8000-{i:012d}"}
        for i in range(n)
    ]


def _mapping(n_accounts: int | None) -> dict:
    mapping = {
        "entity_set": "AccountingRegister_Hozrasch",
        "method": semantic.ACCOUNT_TURNOVERS_METHOD,
        "company_scope": {"field": "Organization_Key", "value_type": "guid"},
        "output_fields": dict(OUTPUT_FIELDS),
    }
    if n_accounts is not None:
        mapping["account_field"] = "Account_Key"
        mapping["accounts"] = _accounts(n_accounts)
    return mapping


def test_constants_match_spec():
    assert semantic.MAX_TURNOVER_SCOPE_ACCOUNTS == 2048
    assert semantic.MAX_TURNOVER_FILTER_ACCOUNTS == 16


def test_wide_scope_without_account_code_is_refused():
    with pytest.raises(ValueError, match="account_code is required"):
        semantic.build_account_turnovers_arguments(
            _mapping(17), company_external_ref=COMPANY, **PERIOD
        )


def test_very_wide_scope_2048_without_account_code_is_refused():
    with pytest.raises(ValueError, match="account_code is required"):
        semantic.build_account_turnovers_arguments(
            _mapping(2048), company_external_ref=COMPANY, **PERIOD
        )


def test_scope_of_2049_is_rejected_by_profile_validation():
    with pytest.raises(Exception):
        semantic.build_account_turnovers_arguments(
            _mapping(2049), company_external_ref=COMPANY, **PERIOD
        )


def test_exactly_16_accounts_keep_filter_with_all_accounts():
    _, _, args = semantic.build_account_turnovers_arguments(
        _mapping(16), company_external_ref=COMPANY, **PERIOD
    )
    condition = args["AccountCondition"]
    assert condition.count(" or ") == 15
    for item in _accounts(16):
        assert f"Account_Key eq guid'{item['account_key']}'" in condition


def test_wide_scope_with_explicit_account_code_filters_one_account():
    _, _, args = semantic.build_account_turnovers_arguments(
        _mapping(40), company_external_ref=COMPANY, account_code="1.5", **PERIOD
    )
    expected_key = _accounts(40)[5]["account_key"]
    assert args["AccountCondition"] == f"Account_Key eq guid'{expected_key}'"


def test_unknown_account_code_is_refused():
    with pytest.raises(ValueError, match="not declared"):
        semantic.build_account_turnovers_arguments(
            _mapping(3), company_external_ref=COMPANY, account_code="999", **PERIOD
        )


def test_account_code_without_declared_scope_is_refused():
    with pytest.raises(ValueError, match="does not declare an account scope"):
        semantic.build_account_turnovers_arguments(
            _mapping(None), company_external_ref=COMPANY, account_code="100", **PERIOD
        )


def test_no_scope_means_no_account_condition():
    _, _, args = semantic.build_account_turnovers_arguments(
        _mapping(None), company_external_ref=COMPANY, **PERIOD
    )
    assert "AccountCondition" not in args
    assert args["Condition"] == f"Organization_Key eq guid'{COMPANY}'"


# ---------------------------------------------------------------- criterion 2

CP_TYPE = "Catalog.Контрагенты"
CP1 = "aaaaaaaa-0000-4000-8000-000000000001"
CP2 = "aaaaaaaa-0000-4000-8000-000000000002"
CUR_A = "cccccccc-0000-4000-8000-00000000000a"
CUR_B = "cccccccc-0000-4000-8000-00000000000b"


def _row(account, cp, currency, debit, credit):
    return {
        "account": account,
        "currency_ref": currency,
        "balance_debit": debit,
        "balance_credit": credit,
        "analytics": [{"role": "counterparty", "type": CP_TYPE, "ref": cp}],
    }


def _account(result, code):
    return next(a for a in result["accounts"] if a["account"] == code)


def test_single_currency_is_identified_with_separate_debit_credit_totals():
    rows = [
        _row("361", CP1, CUR_A, "10.50", "0"),
        _row("361", CP2, CUR_A, "4.25", "7"),
        _row("361", CP1, CUR_A, "1.00", "2.00"),
    ]
    result = summarize_counterparty_accounts(rows)
    acc = _account(result, "361")
    assert result["status"] == "COMPLETE"
    assert acc["currency_status"] == "IDENTIFIED"
    assert Decimal(acc["total_balance_debit"]) == Decimal("15.75")  # 10.50 + 4.25 + 1.00
    assert Decimal(acc["total_balance_credit"]) == Decimal("9")  # 0 + 7 + 2.00 stays separate from debit
    assert acc["counterparty_count"] == 2
    cp1 = next(c for c in acc["counterparties"] if c["counterparty_ref"] == CP1)
    assert cp1["balance_debit"] == "11.50"
    assert cp1["balance_credit"] == "2.00"


def test_mixed_currencies_in_one_account_are_not_aggregated():
    rows = [_row("361", CP1, CUR_A, "10", "0"), _row("361", CP1, CUR_B, "5", "0")]
    acc = _account(summarize_counterparty_accounts(rows), "361")
    assert acc["currency_status"] == "MIXED_NO_AGGREGATION"
    assert acc["total_balance_debit"] is None
    assert acc["total_balance_credit"] is None
    # same counterparty, different currencies stay two separate entries
    assert len(acc["counterparties"]) == 2


def test_missing_currency_is_unknown():
    acc = _account(summarize_counterparty_accounts([_row("361", CP1, None, "3", "0")]), "361")
    assert acc["currency_status"] == "UNKNOWN"
    assert acc["counterparties"][0]["currency_ref"] is None


def test_mix_of_known_and_missing_currency_is_mixed():
    rows = [_row("361", CP1, CUR_A, "3", "0"), _row("361", CP1, None, "1", "0")]
    acc = _account(summarize_counterparty_accounts(rows), "361")
    assert acc["currency_status"] == "MIXED_NO_AGGREGATION"
    assert acc["total_balance_debit"] is None


def test_currency_status_is_decided_per_account():
    rows = [
        _row("361", CP1, CUR_A, "10", "0"),
        _row("361", CP1, CUR_B, "5", "0"),
        _row("681", CP1, CUR_A, "2", "0"),
    ]
    result = summarize_counterparty_accounts(rows)
    assert _account(result, "361")["currency_status"] == "MIXED_NO_AGGREGATION"
    other = _account(result, "681")
    assert other["currency_status"] == "IDENTIFIED"
    assert other["total_balance_debit"] == "2"


def test_truncated_input_is_incomplete_not_summarized():
    result = summarize_counterparty_accounts([_row("361", CP1, CUR_A, "1", "0")], truncated=True)
    assert result["status"] == "INCOMPLETE"
    assert "accounts" not in result


def test_negative_amount_is_refused():
    with pytest.raises(ValueError):
        summarize_counterparty_accounts([_row("361", CP1, CUR_A, "-1", "0")])


# ---------------------------------------------------------------- criterion 3


def test_gateway_allowlist_excludes_owner_migration_dsn():
    assert "BAG_MIGRATION_DATABASE_URL" not in wizard.GATEWAY_ENV_ALLOWLIST


def test_owner_dsn_never_reaches_gateway_database_environment(tmp_path, monkeypatch):
    project = "erpmcpq-0123456789ab"
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir()
    owner_pw = "O" * 40
    (secrets_dir / "postgres_owner_password").write_text(owner_pw, encoding="ascii")
    migration = wizard.migration_database_environment(project, secrets_dir)
    assert list(migration) == ["BAG_MIGRATION_DATABASE_URL"]
    assert "business_ai_owner" in migration["BAG_MIGRATION_DATABASE_URL"]
    assert owner_pw in migration["BAG_MIGRATION_DATABASE_URL"]

    # Even when the host environment carries the variable, the gateway-bound client env must drop it.
    monkeypatch.setenv("BAG_MIGRATION_DATABASE_URL", "postgresql://leak")
    monkeypatch.setattr(wizard, "_BOUND_DOCKER_TARGET", None)
    env = wizard.docker_client_environment(include_gateway=True)
    assert "BAG_MIGRATION_DATABASE_URL" not in env


def test_migration_environment_rejects_bad_project_name(tmp_path):
    with pytest.raises(wizard.WizardError):
        wizard.migration_database_environment("not-a-valid-name", tmp_path)


def test_migration_environment_rejects_missing_secret(tmp_path):
    with pytest.raises(wizard.WizardError):
        wizard.migration_database_environment("erpmcpq-0123456789ab", tmp_path)


def test_docker_host_with_context_is_refused(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.setenv("DOCKER_CONTEXT", "other")
    monkeypatch.setattr(wizard, "run_docker", lambda *a, **k: pytest.fail("must refuse before any docker call"))
    with pytest.raises(wizard.WizardError):
        wizard.docker_target_identity()


@pytest.mark.parametrize("endpoint", [
    "tcp://10.1.2.3:2375",
    "tcp://docker.example.com:2376",
    "ssh://user@host",
    "tcp://localhost.evil.com:2375",
])
def test_non_local_docker_endpoint_is_refused(monkeypatch, endpoint):
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(wizard, "run_docker", lambda *a, **k: "daemon-1")
    with pytest.raises(wizard.WizardError):
        wizard.docker_target_identity()


@pytest.mark.parametrize("endpoint", [
    "unix:///var/run/docker.sock",
    "npipe:////./pipe/docker_engine",
    "tcp://127.0.0.1:2375",
    "tcp://localhost:2375",
])
def test_local_docker_endpoint_is_accepted(monkeypatch, endpoint):
    monkeypatch.setenv("DOCKER_HOST", endpoint)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(wizard, "run_docker", lambda *a, **k: "daemon-1")
    assert wizard.docker_target_identity() == {"endpoint": endpoint, "daemon_id": "daemon-1"}


def test_empty_daemon_id_is_refused(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix:///var/run/docker.sock")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(wizard, "run_docker", lambda *a, **k: "")
    with pytest.raises(wizard.WizardError):
        wizard.docker_target_identity()


# --- verify_runtime_source_bundle

REQUIRED = {
    "Dockerfile": b"FROM scratch\n",
    "requirements-runtime.lock": b"# lock\n",
    "LICENSE": b"MIT\n",
    "vendor/UPSTREAMS.md": b"upstreams\n",
}


@pytest.fixture
def bundle(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    for name, data in REQUIRED.items():
        target = runtime / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    manifest = runtime / "SOURCE_MANIFEST.sha256"
    manifest.write_text(
        "".join(f"{hashlib.sha256(d).hexdigest()}  {n}\n" for n, d in sorted(REQUIRED.items())),
        encoding="ascii",
    )
    monkeypatch.setattr(wizard, "RUNTIME_ROOT", runtime)
    monkeypatch.setattr(wizard, "SOURCE_MANIFEST", manifest)
    monkeypatch.setattr(wizard, "_SOURCE_MANIFEST_DIGEST", None)
    return runtime


def test_exact_bundle_verifies_and_returns_manifest_digest(bundle):
    expected = hashlib.sha256((bundle / "SOURCE_MANIFEST.sha256").read_bytes()).hexdigest()
    assert wizard.verify_runtime_source_bundle() == expected


def test_extra_unlisted_file_fails(bundle):
    (bundle / "migrations").mkdir()
    (bundle / "migrations" / "001.sql").write_text("select 1;")
    with pytest.raises(wizard.WizardError):
        wizard.verify_runtime_source_bundle()


def test_extra_unlisted_file_does_not_leave_a_cached_digest(bundle):
    (bundle / "extra.py").write_text("x = 1")
    with pytest.raises(wizard.WizardError):
        wizard.verify_runtime_source_bundle()
    assert wizard._SOURCE_MANIFEST_DIGEST is None


def test_missing_listed_file_fails(bundle):
    (bundle / "vendor" / "UPSTREAMS.md").unlink()
    with pytest.raises(wizard.WizardError):
        wizard.verify_runtime_source_bundle()


def test_tampered_listed_file_fails(bundle):
    (bundle / "LICENSE").write_bytes(b"GPL\n")
    with pytest.raises(wizard.WizardError):
        wizard.verify_runtime_source_bundle()


def test_manifest_missing_required_input_fails(bundle):
    manifest = bundle / "SOURCE_MANIFEST.sha256"
    lines = [l for l in manifest.read_text().splitlines() if not l.endswith("  LICENSE")]
    manifest.write_text("\n".join(lines) + "\n", encoding="ascii")
    (bundle / "LICENSE").unlink()
    with pytest.raises(wizard.WizardError):
        wizard.verify_runtime_source_bundle()
