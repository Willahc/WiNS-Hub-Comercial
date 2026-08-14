from __future__ import annotations

import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from engineering_capture.pipeline import (
    Classification,
    Decision,
    Metrics,
    Outcome,
    RawCandidate,
    ValueClass,
    classify,
    normalize,
    parse_decimal,
    process,
)
from engineering_capture.runner import disk_safe, print_run_summary, run
from engineering_capture.sources import (
    ErrorCategory,
    HttpJsonSource,
    ObrasGovSource,
    PermanentSourceError,
    PncpCivilSource,
    SourceError,
    TransientSourceError,
)


def candidate(
    *,
    title="Construção de hospital municipal",
    value="100000.00",
    value_class=ValueClass.PUBLICADO,
    source_id="source-1",
    currency="BRL",
):
    return RawCandidate(
        source="test_official", source_id=source_id, title=title,
        description=title, value_original=value, currency_original=currency,
        value_class=value_class, value_source_field="valor",
        canonical_url=f"https://example.invalid/works/{source_id}",
        collected_at=datetime.now(timezone.utc), payload={},
    )


class FakeRepository:
    def __init__(self):
        self.rows = {}
        self.rejections = []
        self.locked = False

    def classify_existing(self, item):
        row = self.rows.get(item.idempotency_key)
        if not row:
            return Outcome.NOVA, None
        if row.content_hash == item.content_hash:
            return Outcome.SEM_ALTERACAO, item.idempotency_key
        return Outcome.ATUALIZADA, item.idempotency_key

    def persist(self, item, existing_id):
        outcome = Outcome.ATUALIZADA if existing_id else Outcome.NOVA
        self.rows[item.idempotency_key] = item
        return Decision(outcome, item, "fake", item.idempotency_key)

    def reject(self, decision):
        self.rejections.append(decision)

    def acquire_lock(self):
        if self.locked:
            return False
        self.locked = True
        return True


class FakeCursor:
    def __init__(self, advisory_lock_granted: bool = True, cursor_factory=None):
        self.advisory_lock_granted = advisory_lock_granted
        self.cursor_factory = cursor_factory
        self.last_query = ""

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass

    def execute(self, query, params=None):
        self.last_query = query.strip()

    def fetchone(self):
        if "pg_try_advisory_lock" in self.last_query:
            return [self.advisory_lock_granted]
        if "SELECT id::text, engineering_content_hash" in self.last_query:
            return None
        if "SELECT c.id, f.id" in self.last_query:
            return (1, 1)
        if "SELECT id, engineering_value_class" in self.last_query:
            return {"id": 1, "engineering_value_class": "PUBLICADO", "valor_estimado": Decimal("100000")}
        return None

    def fetchall(self):
        return []


class FakeDbConnection:
    def __init__(self, advisory_lock_granted: bool = True):
        self.advisory_lock_granted = advisory_lock_granted
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self, cursor_factory=None):
        return FakeCursor(self.advisory_lock_granted, cursor_factory=cursor_factory)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        self.closed = True


class EngineeringCaptureRulesTest(unittest.TestCase):
    def test_classifies_civil(self):
        self.assertEqual(classify("Construção de ponte", "")[0], Classification.CIVIL)

    def test_classifies_industrial(self):
        self.assertEqual(classify("Nova planta industrial e linha de produção", "")[0], Classification.INDUSTRIAL)

    def test_rejects_other_vertical(self):
        repo = FakeRepository()
        result = process(candidate(title="Compra administrativa de software"), repo, dry_run=False)
        self.assertEqual(result.outcome, Outcome.REJEITADA_ESCOPO)

    def test_exactly_100k_is_accepted(self):
        result = process(candidate(value="100000.00"), FakeRepository(), dry_run=True)
        self.assertEqual(result.outcome, Outcome.NOVA)

    def test_99999_99_is_rejected(self):
        result = process(candidate(value="99999.99"), FakeRepository(), dry_run=True)
        self.assertEqual(result.outcome, Outcome.REJEITADA_ABAIXO)

    def test_missing_value_is_rejected(self):
        result = process(
            candidate(value=None, value_class=ValueClass.AUSENTE),
            FakeRepository(), dry_run=True,
        )
        self.assertEqual(result.outcome, Outcome.REJEITADA_SEM_VALOR)

    def test_decimal_has_no_float_rounding(self):
        self.assertEqual(parse_decimal("99.999,99"), Decimal("99999.99"))
        self.assertEqual(parse_decimal("100000.00"), Decimal("100000.00"))

    def test_foreign_currency_goes_to_review(self):
        result = process(candidate(value="200000", currency="USD"), FakeRepository(), dry_run=True)
        self.assertEqual(result.outcome, Outcome.REVISAO_CAMBIO)

    def test_deduplication_and_idempotency(self):
        repo = FakeRepository()
        first = process(candidate(), repo, dry_run=False)
        second = process(candidate(), repo, dry_run=False)
        self.assertEqual(first.outcome, Outcome.NOVA)
        self.assertEqual(second.outcome, Outcome.SEM_ALTERACAO)
        self.assertEqual(len(repo.rows), 1)

    def test_update_when_content_changes(self):
        repo = FakeRepository()
        process(candidate(), repo, dry_run=False)
        changed = process(candidate(title="Ampliação de hospital municipal"), repo, dry_run=False)
        self.assertEqual(changed.outcome, Outcome.ATUALIZADA)
        self.assertEqual(len(repo.rows), 1)

    def test_dry_run_never_persists(self):
        repo = FakeRepository()
        process(candidate(), repo, dry_run=True)
        self.assertEqual(repo.rows, {})

    def test_lock_refuses_second_holder(self):
        repo = FakeRepository()
        self.assertTrue(repo.acquire_lock())
        self.assertFalse(repo.acquire_lock())


class RetryAndResilienceTest(unittest.TestCase):
    def test_retry_then_success(self):
        source = HttpJsonSource()
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'
        with patch("engineering_capture.sources.urlopen", side_effect=[TimeoutError(), response]):
            with patch("engineering_capture.sources.time.sleep"):
                self.assertEqual(source.get_json("https://example.invalid", {}), {"ok": True})
        self.assertEqual(source.retries, 1)

    def test_timeout_is_classified_as_transient(self):
        source = HttpJsonSource()
        with patch("engineering_capture.sources.urlopen", side_effect=TimeoutError()):
            with patch("engineering_capture.sources.time.sleep"):
                with self.assertRaises(TransientSourceError) as ctx:
                    source.get_json("https://example.invalid", {})
                self.assertIn("TIMEOUT", str(ctx.exception))
                self.assertEqual(ctx.exception.category, ErrorCategory.TRANSITORIO)
        self.assertEqual(source.retries, 2)

    def test_rate_limit_429_retries_with_backoff(self):
        source = HttpJsonSource()
        fp = io.BytesIO(b"{}")
        http_429 = HTTPError("https://example.invalid", 429, "Too Many Requests", {}, fp)
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"data": "success"}'
        with patch("engineering_capture.sources.urlopen", side_effect=[http_429, response]):
            with patch("engineering_capture.sources.time.sleep") as mock_sleep:
                res = source.get_json("https://example.invalid", {})
                self.assertEqual(res, {"data": "success"})
                self.assertTrue(mock_sleep.called)
        self.assertEqual(source.retries, 1)

    def test_permanent_400_does_not_retry(self):
        source = HttpJsonSource()
        fp = io.BytesIO(b"Bad Request")
        http_400 = HTTPError("https://example.invalid", 400, "Bad Request", {}, fp)
        with patch("engineering_capture.sources.urlopen", side_effect=http_400):
            with patch("engineering_capture.sources.time.sleep") as mock_sleep:
                with self.assertRaises(PermanentSourceError) as ctx:
                    source.get_json("https://example.invalid", {})
                self.assertIn("HTTP 400", str(ctx.exception))
                self.assertEqual(ctx.exception.category, ErrorCategory.PERMANENTE)
                self.assertFalse(mock_sleep.called)
        self.assertEqual(source.retries, 0)


class RunnerResilienceScenariosTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    @patch("engineering_capture.runner.connect")
    @patch("engineering_capture.runner.disk_safe", return_value=(True, 20_000_000_000))
    def test_scenario_all_sources_ok_returns_exit_0(self, mock_disk, mock_connect):
        fake_conn = FakeDbConnection(advisory_lock_granted=True)
        mock_connect.return_value = fake_conn

        class FakePncp(PncpCivilSource):
            def capture(self, **kwargs):
                yield candidate(source_id="pncp-1")

        class FakeObras(ObrasGovSource):
            def capture(self, **kwargs):
                yield candidate(source_id="obras-1")

        with patch("engineering_capture.runner.SOURCES", (FakePncp, FakeObras)):
            exit_code, report = run(
                dry_run=True, days=1, max_pages=1, log_dir=self.temp_dir.name
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["status"], "SUCCESS")
        self.assertEqual(report["human_result"], "SUCESSO_TOTAL")
        self.assertEqual(report["metrics"]["captured_count"], 2)

    @patch("engineering_capture.runner.connect")
    @patch("engineering_capture.runner.disk_safe", return_value=(True, 20_000_000_000))
    def test_scenario_pncp_timeout_obrasgov_ok_returns_exit_0_partial_success(self, mock_disk, mock_connect):
        fake_conn = FakeDbConnection(advisory_lock_granted=True)
        mock_connect.return_value = fake_conn

        class FailingPncp(PncpCivilSource):
            def capture(self, **kwargs):
                raise TransientSourceError("pncp_civil_100k: TIMEOUT")

        class WorkingObras(ObrasGovSource):
            def capture(self, **kwargs):
                yield candidate(source_id="obras-ok-1")

        with patch("engineering_capture.runner.SOURCES", (FailingPncp, WorkingObras)):
            exit_code, report = run(
                dry_run=True, days=1, max_pages=1, log_dir=self.temp_dir.name
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["status"], "PARTIAL_SUCCESS")
        self.assertEqual(report["human_result"], "SUCESSO_PARCIAL")
        self.assertEqual(report["metrics"]["captured_count"], 1)
        self.assertEqual(report["metrics"]["errors"], 1)

    @patch("engineering_capture.runner.connect")
    @patch("engineering_capture.runner.disk_safe", return_value=(True, 20_000_000_000))
    def test_scenario_obrasgov_timeout_pncp_ok_returns_exit_0_partial_success(self, mock_disk, mock_connect):
        fake_conn = FakeDbConnection(advisory_lock_granted=True)
        mock_connect.return_value = fake_conn

        class WorkingPncp(PncpCivilSource):
            def capture(self, **kwargs):
                yield candidate(source_id="pncp-ok-1")

        class FailingObras(ObrasGovSource):
            def capture(self, **kwargs):
                raise TransientSourceError("obrasgov_100k: TIMEOUT")

        with patch("engineering_capture.runner.SOURCES", (WorkingPncp, FailingObras)):
            exit_code, report = run(
                dry_run=True, days=1, max_pages=1, log_dir=self.temp_dir.name
            )

        self.assertEqual(exit_code, 0)
        self.assertEqual(report["status"], "PARTIAL_SUCCESS")
        self.assertEqual(report["human_result"], "SUCESSO_PARCIAL")
        self.assertEqual(report["metrics"]["captured_count"], 1)

    @patch("engineering_capture.runner.connect")
    @patch("engineering_capture.runner.disk_safe", return_value=(True, 20_000_000_000))
    def test_scenario_all_sources_fail_returns_exit_1(self, mock_disk, mock_connect):
        fake_conn = FakeDbConnection(advisory_lock_granted=True)
        mock_connect.return_value = fake_conn

        class FailingPncp(PncpCivilSource):
            def capture(self, **kwargs):
                raise TransientSourceError("pncp_civil_100k: TIMEOUT")

        class FailingObras(ObrasGovSource):
            def capture(self, **kwargs):
                raise TransientSourceError("obrasgov_100k: TIMEOUT")

        with patch("engineering_capture.runner.SOURCES", (FailingPncp, FailingObras)):
            exit_code, report = run(
                dry_run=True, days=1, max_pages=1, log_dir=self.temp_dir.name
            )

        self.assertEqual(exit_code, 1)
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["human_result"], "FALHA_CRITICA")

    @patch("engineering_capture.runner.connect", side_effect=Exception("FATAL: database offline"))
    def test_scenario_db_connection_fail_returns_exit_1(self, mock_connect):
        exit_code, report = run(
            dry_run=True, days=1, max_pages=1, log_dir=self.temp_dir.name
        )
        self.assertEqual(exit_code, 1)
        self.assertEqual(report["status"], "FAILED")
        self.assertIn("DB_CONNECTION_FAILED", report["error"])

    @patch("engineering_capture.runner.connect")
    def test_scenario_advisory_lock_busy_returns_exit_75(self, mock_connect):
        fake_conn = FakeDbConnection(advisory_lock_granted=False)
        mock_connect.return_value = fake_conn

        exit_code, report = run(
            dry_run=True, days=1, max_pages=1, log_dir=self.temp_dir.name
        )
        self.assertEqual(exit_code, 75)
        self.assertEqual(report["status"], "SKIPPED_LOCKED")

    def test_run_summary_formatting(self):
        summary = print_run_summary(
            run_id="test-run-123",
            human_result="SUCESSO_PARCIAL",
            status_db="PARTIAL_SUCCESS",
            sources_total=2,
            sources_success=1,
            sources_failed=1,
            metrics=Metrics(captured_count=87, inserted_count=67, duplicate_count=9),
            transient_errors=1,
            permanent_errors=0,
            critical_errors=0,
            exit_code=0,
        )
        self.assertIn("resultado=SUCESSO_PARCIAL", summary)
        self.assertIn("exit_code=0", summary)
        self.assertIn("capturas=87", summary)
        self.assertIn("inserts=67", summary)


class SchedulingTest(unittest.TestCase):
    def test_timer_uses_sao_paulo_at_0100(self):
        timer = Path("systemd/winshub-engineering-capture.timer").read_text()
        self.assertIn("OnCalendar=*-*-* 01:00:00 America/Sao_Paulo", timer)

    def test_service_has_flock_and_timeout(self):
        service = Path("systemd/winshub-engineering-capture.service").read_text()
        self.assertIn("/usr/bin/flock -n", service)
        self.assertIn("TimeoutStartSec=2h", service)

    def test_disk_guard(self):
        with patch("engineering_capture.runner.shutil.disk_usage") as usage:
            usage.return_value.free = 1
            self.assertFalse(disk_safe()[0])

    def test_disk_guard_requires_15_decimal_gb(self):
        with patch("engineering_capture.runner.shutil.disk_usage") as usage:
            usage.return_value.free = 14_999_999_999
            self.assertFalse(disk_safe()[0])
            usage.return_value.free = 15_000_000_000
            self.assertTrue(disk_safe()[0])


if __name__ == "__main__":
    unittest.main()
