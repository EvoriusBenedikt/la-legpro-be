"""Asyncio background loops for system metrics and scheduled DB backups.

Moved from api/main.py during the Phase 2 refactor.
Deliberately NOT merged with services/alert_scheduler.py: that module is an
APScheduler cron for contract-expiration email alerts, while these are
per-minute asyncio loops — no overlap. Both are still started from main.py's
startup events.

Migration M3 (cutover): metrics and backups now target PostgreSQL. DB sizes
come from relation sizes of the two legacy table groups (see
services.backup_service), and the nightly backup is a COPY-based tar
snapshot instead of sqlite3 file copies.
"""
import os
import json
import asyncio
import concurrent.futures
import psutil
from datetime import datetime, timedelta, timezone

from services import backup_service, host_metrics, pg_service

_DELTA_POLL_LOCK_KEY = 903101
_HEARTBEAT_LOCK_KEY = 903102
_COUNTERPARTY_LOCK_KEY = 903103
_JDIH_BATCH_LOCK_KEY = 903104
_HYDRATION_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="hydration-worker",
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

async def system_metrics_loop():
    # Initial pause to let startup finish
    await asyncio.sleep(10)
    while True:
        try:
            cpu = psutil.cpu_percent(interval=None)
            mem = psutil.virtual_memory()
            # Same provenance as /api/engineer/health: the data volume, not
            # the container overlay (bug 2026-10-12).
            disk, _ = host_metrics.data_disk_usage()

            metadata_size, users_size = backup_service.group_sizes_mb()

            with pg_service.get_conn() as conn:
                conn.execute(
                    "INSERT INTO system_metrics (cpu, ram, disk, metadata_db_mb, users_db_mb) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (cpu, mem.percent, disk.percent, metadata_size, users_size))

                # Keep only last 2880 records (48 hours at 1 minute intervals)
                conn.execute(
                    "DELETE FROM system_metrics WHERE id NOT IN "
                    "(SELECT id FROM system_metrics ORDER BY id DESC LIMIT 2880)")
        except Exception as e:
            print(f"Metrics loop error: {e}")

        await asyncio.sleep(60)

async def backup_scheduler_loop():
    await asyncio.sleep(20)
    while True:
        try:
            config_path = os.path.join(BASE_DIR, "data", "backup_config.json")
            if os.path.exists(config_path):
                with open(config_path, "r") as f:
                    config = json.load(f)

                # Format: {"frequency": "daily", "time": "02:00", "retention_count": 5}
                now = datetime.now()
                target_time = config.get("time", "02:00")
                if now.strftime("%H:%M") == target_time:
                    # check if we already backed up today
                    today = now.strftime("%Y%m%d")
                    if not backup_service.has_backup_from(today):
                        backup_service.create_backup(timestamp=now.strftime("%Y%m%d_%H%M%S"))

                        # Delete older backups exceeding retention.
                        # Note: one archive per run now (legacy runs produced
                        # 2 sqlite files per run), so retention_count is the
                        # number of archives kept.
                        backup_service.prune_backups(int(config.get("retention_count", 5)))

        except Exception as e:
            print(f"Backup loop error: {e}")

        await asyncio.sleep(60)

def _try_run_with_advisory_lock(lock_key: int, fn):
    """Run `fn()` only if this worker acquires the session-level PostgreSQL advisory lock."""
    with pg_service.get_conn() as conn:
        acquired = conn.execute("SELECT pg_try_advisory_lock(%s) AS locked", (lock_key,)).fetchone()
        if not acquired or not acquired.get("locked"):
            return None
        try:
            return fn()
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))


async def delta_poll_scheduler_loop():
    """Run scheduled 'New Arrivals' delta poll according to scraper_schedules (WIB UTC+7)."""
    await asyncio.sleep(30)
    while True:
        try:
            from services import scraper_schedule_service
            from services.freshness.delta_poller import run_delta_poll

            schedule = await asyncio.to_thread(scraper_schedule_service.get_schedule, "delta_poller")
            if scraper_schedule_service.is_schedule_due(schedule):
                def _exec():
                    run_id = scraper_schedule_service.record_run_start("delta_poller", "scheduled", "scheduler")
                    try:
                        res = run_delta_poll()
                        errors = res.get("errors") or []
                        scraper_schedule_service.record_run_finish(
                            run_id,
                            "delta_poller",
                            "completed" if not errors else "failed",
                            summary={
                                "portals_checked": res.get("portals_checked", 0),
                                "items_seen": res.get("items_seen", 0),
                                "enqueued_new": res.get("enqueued_new", 0),
                                "cascaded_updates": res.get("cascaded_updates", 0),
                            },
                            details=[{"error": e} for e in errors],
                            error_message="; ".join(errors)[:300] if errors else None,
                        )
                        return res
                    except Exception as exc:
                        scraper_schedule_service.record_run_finish(
                            run_id,
                            "delta_poller",
                            "failed",
                            error_message=str(exc)[:300],
                        )
                        raise

                result = await asyncio.to_thread(_try_run_with_advisory_lock, _DELTA_POLL_LOCK_KEY, _exec)
                if result is not None:
                    print(f"[Freshness:DeltaPoll] {result}")
        except Exception as e:
            print(f"Delta poll loop error: {e}")

        await asyncio.sleep(60)


async def jdih_batch_scheduler_loop():
    """Run scheduled 12-source JDIH batch scraper according to scraper_schedules (WIB UTC+7)."""
    await asyncio.sleep(40)
    while True:
        try:
            from services import scraper_schedule_service, scraper_runner

            schedule = await asyncio.to_thread(scraper_schedule_service.get_schedule, "jdih_batch")
            if scraper_schedule_service.is_schedule_due(schedule):
                def _exec():
                    import subprocess
                    import run_all_scrapers

                    run_id = scraper_schedule_service.record_run_start("jdih_batch", "scheduled", "scheduler")
                    try:
                        completed = subprocess.run(
                            scraper_runner.RUN_CMD,
                            cwd=run_all_scrapers.BASE_DIR,
                            capture_output=True,
                            text=True,
                            timeout=scraper_runner.RUN_TIMEOUT_S,
                            check=False,
                        )
                        if completed.returncode != 0:
                            raise RuntimeError(f"runner exited with status {completed.returncode}")
                        results = scraper_runner._parse_results(completed.stdout[-scraper_runner.MAX_OUTPUT:])
                        ok_count = sum(1 for r in results if r.get("status") == "OK")
                        err_count = sum(1 for r in results if str(r.get("status", "")).startswith("ERROR:"))
                        failed_sources = err_count > 0
                        scraper_schedule_service.record_run_finish(
                            run_id,
                            "jdih_batch",
                            "failed" if failed_sources else "completed",
                            summary={"sources_total": len(results), "sources_ok": ok_count, "sources_failed": err_count},
                            details=results,
                            error_message="One or more scraper sources failed" if failed_sources else None,
                        )
                        return {"ok": ok_count, "failed": err_count}
                    except Exception as exc:
                        scraper_schedule_service.record_run_finish(
                            run_id,
                            "jdih_batch",
                            "failed",
                            error_message=str(exc)[:300],
                        )
                        raise

                result = await asyncio.to_thread(_try_run_with_advisory_lock, _JDIH_BATCH_LOCK_KEY, _exec)
                if result is not None:
                    print(f"[JDIH:Batch] {result}")
        except Exception as e:
            print(f"JDIH batch loop error: {e}")

        await asyncio.sleep(60)


async def heartbeat_scheduler_loop():
    """Run hourly tiered HTML status heartbeat checks (max 40/hour)."""
    await asyncio.sleep(45)
    while True:
        try:
            from services.freshness.heartbeat_worker import run_heartbeat_batch

            result = await asyncio.to_thread(_try_run_with_advisory_lock, _HEARTBEAT_LOCK_KEY, run_heartbeat_batch)
            if result is not None:
                print(f"[Freshness:Heartbeat] {result}")
        except Exception as e:
            print(f"Heartbeat loop error: {e}")

        await asyncio.sleep(3600)


async def hydration_worker_loop():
    """Continuously drain queued regulations via FOR UPDATE SKIP LOCKED in a bounded executor."""
    await asyncio.sleep(25)
    loop = asyncio.get_running_loop()
    while True:
        claimed = 0
        try:
            from services.scraper.hydrator import run_hydration_batch

            result = await loop.run_in_executor(_HYDRATION_EXECUTOR, run_hydration_batch, 3)
            claimed = int((result or {}).get("claimed") or 0)
            if claimed > 0:
                print(f"[Hydration:Worker] {result}")
        except Exception as e:
            print(f"Hydration worker loop error: {e}")

        # Drain quickly while work remains, otherwise idle-poll every 30s
        await asyncio.sleep(2 if claimed > 0 else 30)


async def counterparty_rescreen_loop():
    """Weekly counterparty re-screening for active unmuted workspaces."""
    await asyncio.sleep(60)
    while True:
        try:
            from services.counterparty.screener import run_weekly_counterparty_rescreen

            result = await asyncio.to_thread(
                _try_run_with_advisory_lock,
                _COUNTERPARTY_LOCK_KEY,
                run_weekly_counterparty_rescreen,
            )
            if result is not None and (result.get("rescreened") or 0) > 0:
                print(f"[Counterparty:Rescreen] {result}")
        except Exception as e:
            print(f"Counterparty rescreen loop error: {e}")

        await asyncio.sleep(7 * 24 * 3600)


async def preview_cleanup_loop():
    """Remove expired reference_previews rows and temp files every 15 minutes."""
    await asyncio.sleep(90)
    while True:
        try:
            from services.scraper.url_preview import cleanup_expired_previews

            removed = await asyncio.to_thread(cleanup_expired_previews)
            if removed:
                print(f"[PreviewCleanup] Removed {removed} expired preview(s)")
        except Exception as e:
            print(f"Preview cleanup loop error: {e}")

        await asyncio.sleep(900)


def start_background_loops():
    """Create the asyncio background tasks. Called from main.py's async startup event."""
    asyncio.create_task(system_metrics_loop())
    asyncio.create_task(backup_scheduler_loop())
    asyncio.create_task(delta_poll_scheduler_loop())
    asyncio.create_task(jdih_batch_scheduler_loop())
    asyncio.create_task(heartbeat_scheduler_loop())
    asyncio.create_task(hydration_worker_loop())
    asyncio.create_task(counterparty_rescreen_loop())
    asyncio.create_task(preview_cleanup_loop())
