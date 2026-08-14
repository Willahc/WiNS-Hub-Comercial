from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import PIPELINE_VERSION
from .pipeline import Metrics, Outcome, process, sanitized
from .repository import PostgresRepository, connect
from .sources import ErrorCategory, PermanentSourceError, SourceError, TransientSourceError, SOURCES

BRT = ZoneInfo("America/Sao_Paulo")
LOCK_ID = 867530901
MIN_FREE_BYTES = 15_000_000_000


class JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "message": record.getMessage(),
        }, ensure_ascii=False)


def configure_logging(log_dir: str) -> logging.Logger:
    path = Path(log_dir)
    path.mkdir(parents=True, exist_ok=True, mode=0o750)
    logger = logging.getLogger("engineering_capture")
    logger.setLevel(logging.INFO)
    for h in list(logger.handlers):
        try:
            h.close()
        except Exception:
            pass
    logger.handlers.clear()
    formatter = JsonFormatter()
    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    file_handler = logging.FileHandler(path / f"capture-{datetime.now(BRT):%Y-%m-%d}.jsonl")
    file_handler.setFormatter(formatter)
    logger.addHandler(stream)
    logger.addHandler(file_handler)
    return logger


def disk_safe(path: str = "/") -> tuple[bool, int]:
    free = shutil.disk_usage(path).free
    return free >= int(os.getenv("ENGINEERING_CAPTURE_MIN_FREE_BYTES", MIN_FREE_BYTES)), free


def print_run_summary(
    run_id: str,
    human_result: str,
    status_db: str,
    sources_total: int,
    sources_success: int,
    sources_failed: int,
    metrics: Metrics,
    transient_errors: int,
    permanent_errors: int,
    critical_errors: int,
    exit_code: int,
) -> str:
    summary = f"""
============================================================
RUN SUMMARY
run_id={run_id}
resultado={human_result} (status_db={status_db})
fontes_total={sources_total}
fontes_sucesso={sources_success}
fontes_falha={sources_failed}
capturas={metrics.captured_count}
inserts={metrics.inserted_count}
updates={metrics.updated_count}
duplicidades={metrics.duplicate_count}
falhas_transitorias={transient_errors}
falhas_permanentes={permanent_errors}
falhas_criticas={critical_errors}
exit_code={exit_code}
============================================================
""".strip()
    print(summary)
    return summary


def run(*, dry_run: bool, days: int, max_pages: int, log_dir: str) -> tuple[int, dict]:
    logger = configure_logging(log_dir)
    run_id = str(uuid.uuid4())
    scheduled_for = datetime.now(BRT)
    metrics = Metrics()
    samples: dict[str, dict] = {}

    try:
        conn = connect()
    except Exception as db_exc:
        error_msg = f"DB_CONNECTION_FAILED: {db_exc}"
        logger.error(json.dumps({
            "run_id": run_id, "status": "FAILED", "category": ErrorCategory.CRITICO.value,
            "error": error_msg,
        }))
        print_run_summary(
            run_id, "FALHA_CRITICA", "FAILED", len(SOURCES), 0, len(SOURCES),
            metrics, 0, 0, 1, 1,
        )
        return 1, {"run_id": run_id, "status": "FAILED", "error": error_msg}

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,))
            if not cur.fetchone()[0]:
                logger.warning(json.dumps({"run_id": run_id, "status": "SKIPPED_LOCKED"}))
                print_run_summary(
                    run_id, "LOCK_OCUPADO", "SKIPPED_LOCKED", len(SOURCES), 0, 0,
                    metrics, 0, 0, 0, 75,
                )
                return 75, {"run_id": run_id, "status": "SKIPPED_LOCKED"}
            if not dry_run:
                cur.execute(
                    """
                    INSERT INTO engenharia.engineering_capture_runs (
                        run_id, scheduled_for, started_at, timezone, status,
                        sources_total, pipeline_version, dry_run
                    ) VALUES (%s,%s,now(),'America/Sao_Paulo','RUNNING',%s,%s,false)
                    """,
                    (run_id, scheduled_for, len(SOURCES), PIPELINE_VERSION),
                )
                conn.commit()

        safe, free = disk_safe()
        if not dry_run and not safe:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE engenharia.engineering_capture_runs
                       SET status='BLOCKED_DISK', finished_at=now(),
                           error_summary=%s
                     WHERE run_id=%s
                    """,
                    (f"free_bytes={free}", run_id),
                )
            conn.commit()
            logger.error(json.dumps({
                "run_id": run_id, "status": "BLOCKED_DISK", "free_bytes": free,
            }))
            print_run_summary(
                run_id, "FALHA_CRITICA", "BLOCKED_DISK", len(SOURCES), 0, len(SOURCES),
                metrics, 0, 0, 1, 1,
            )
            return 1, {"run_id": run_id, "status": "BLOCKED_DISK", "free_bytes": free}

        repo = PostgresRepository(conn, run_id=run_id)
        source_results = []

        for source_class in SOURCES:
            source = source_class()
            source_metrics = Metrics()
            source_started = datetime.now(timezone.utc)
            status = "SUCCESS"
            error = None
            error_category = None

            try:
                for raw in source.capture(days=days, max_pages=max_pages):
                    metrics.captured_count += 1
                    source_metrics.captured_count += 1
                    decision = process(raw, repo, dry_run=dry_run)
                    metrics.record(decision)
                    source_metrics.record(decision)
                    samples.setdefault(decision.outcome.value, {
                        "decision": decision.outcome.value,
                        **sanitized(decision.candidate),
                    })
            except SourceError as exc:
                conn.rollback()
                status = "FAILED"
                error = str(exc)[:300]
                error_category = exc.category.value
                metrics.errors += 1
                logger.warning(json.dumps({
                    "run_id": run_id, "captador": source.name,
                    "category": error_category, "status": status, "error": error,
                }))
            except Exception as exc:
                conn.rollback()
                status = "FAILED"
                error = str(exc)[:300]
                error_category = "ERRO_INESPERADO"
                metrics.errors += 1
                logger.error(json.dumps({
                    "run_id": run_id, "captador": source.name,
                    "category": error_category, "status": status, "error": error,
                }), exc_info=True)

            metrics.retries += source.retries
            source_metrics.retries += source.retries
            source_results.append({
                "captador": source.name, "status": status, "error": error,
                "error_category": error_category,
                **asdict(source_metrics),
            })

            if not dry_run:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO engenharia.engineering_capture_source_runs (
                            run_id, source, started_at, finished_at, status,
                            captured_count, inserted_count, updated_count,
                            unchanged_count, duplicate_count, conflict_count,
                            rejected_count, retry_count, error_summary, checkpoint
                        ) VALUES (%s,%s,%s,now(),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (run_id, source) DO UPDATE SET
                            finished_at=EXCLUDED.finished_at,
                            status=EXCLUDED.status,
                            captured_count=EXCLUDED.captured_count,
                            inserted_count=EXCLUDED.inserted_count,
                            updated_count=EXCLUDED.updated_count,
                            unchanged_count=EXCLUDED.unchanged_count,
                            duplicate_count=EXCLUDED.duplicate_count,
                            conflict_count=EXCLUDED.conflict_count,
                            rejected_count=EXCLUDED.rejected_count,
                            retry_count=EXCLUDED.retry_count,
                            error_summary=EXCLUDED.error_summary,
                            checkpoint=EXCLUDED.checkpoint
                        """,
                        (
                            run_id, source.name, source_started, status,
                            source_metrics.captured_count, source_metrics.inserted_count,
                            source_metrics.updated_count, source_metrics.unchanged_count,
                            source_metrics.duplicate_count, source_metrics.conflict_count,
                            source_metrics.rejected_below_minimum
                            + source_metrics.rejected_missing_value
                            + source_metrics.rejected_out_of_scope,
                            source_metrics.retries, error,
                            json.dumps({"days": days, "max_pages": max_pages}),
                        ),
                    )
                conn.commit()

        success_count = sum(x["status"] == "SUCCESS" for x in source_results)
        failure_count = len(source_results) - success_count
        transient_errors_count = sum(
            1 for x in source_results
            if x.get("error_category") == ErrorCategory.TRANSITORIO.value
            or "TIMEOUT" in str(x.get("error") or "")
            or "HTTP 429" in str(x.get("error") or "")
        )
        permanent_errors_count = sum(
            1 for x in source_results
            if x.get("error_category") == ErrorCategory.PERMANENTE.value
        )
        critical_errors_count = sum(
            1 for x in source_results
            if x.get("error_category") == ErrorCategory.CRITICO.value
        )

        if failure_count == 0:
            final_status = "SUCCESS"
            human_result = "SUCESSO_TOTAL"
            exit_code = 0
        elif success_count > 0:
            final_status = "PARTIAL_SUCCESS"
            human_result = "SUCESSO_PARCIAL"
            exit_code = 0  # Fail-soft exit code for partial success
        else:
            final_status = "FAILED"
            human_result = "FALHA_CRITICA"
            exit_code = 1

        if dry_run:
            conn.rollback()
        else:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE engenharia.engineering_capture_runs SET
                        finished_at=now(), status=%s, sources_success=%s,
                        sources_failed=%s, captured_count=%s, civil_count=%s,
                        industrial_count=%s, rejected_below_minimum=%s,
                        rejected_missing_value=%s, rejected_out_of_scope=%s,
                        inserted_count=%s, updated_count=%s, unchanged_count=%s,
                        duplicate_count=%s, conflict_count=%s, error_summary=%s
                    WHERE run_id=%s
                    """,
                    (
                        final_status, success_count, failure_count,
                        metrics.captured_count, metrics.civil_count,
                        metrics.industrial_count, metrics.rejected_below_minimum,
                        metrics.rejected_missing_value, metrics.rejected_out_of_scope,
                        metrics.inserted_count, metrics.updated_count,
                        metrics.unchanged_count, metrics.duplicate_count,
                        metrics.conflict_count,
                        "; ".join(x["error"] for x in source_results if x["error"])[:1000] or None,
                        run_id,
                    ),
                )
            conn.commit()

        report = {
            "run_id": run_id,
            "scheduled_for": scheduled_for.isoformat(),
            "timezone": "America/Sao_Paulo",
            "status": final_status,
            "human_result": human_result,
            "exit_code": exit_code,
            "dry_run": dry_run,
            "pipeline_version": PIPELINE_VERSION,
            "sources": source_results,
            "metrics": asdict(metrics),
            "samples": samples,
        }
        logger.info(json.dumps(report, ensure_ascii=False))

        print_run_summary(
            run_id=run_id,
            human_result=human_result,
            status_db=final_status,
            sources_total=len(source_results),
            sources_success=success_count,
            sources_failed=failure_count,
            metrics=metrics,
            transient_errors=transient_errors_count,
            permanent_errors=permanent_errors_count,
            critical_errors=critical_errors_count,
            exit_code=exit_code,
        )

        return exit_code, report

    finally:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))
        except Exception:
            pass
        finally:
            conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--days", type=int, default=3)
    parser.add_argument("--max-pages", type=int, default=20)
    parser.add_argument("--log-dir", default="/var/log/winshub/engineering-capture")
    args = parser.parse_args()
    code, _ = run(
        dry_run=args.dry_run, days=max(1, args.days),
        max_pages=max(1, args.max_pages), log_dir=args.log_dir,
    )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
