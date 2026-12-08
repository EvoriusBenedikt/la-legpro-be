from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path
import pytest

API_DIR = Path(__file__).resolve().parent.parent / "api"
if str(API_DIR) not in sys.path:
    sys.path.insert(0, str(API_DIR))

from services import scraper_schedule_service as svc  # noqa: E402


def test_compute_next_run_at_disabled_returns_none():
    row = {"enabled": False, "cadence": "daily", "run_hour": 2, "run_minute": 0, "day_of_week": 0}
    assert svc.compute_next_run_at(row) is None


def test_compute_next_run_at_daily_rolls_to_next_day():
    now_wib = datetime(2026, 12, 8, 3, 15, tzinfo=svc.WIB)
    row = {"enabled": True, "cadence": "daily", "run_hour": 2, "run_minute": 0, "day_of_week": 0}
    nxt = svc.compute_next_run_at(row, now_wib=now_wib)
    assert nxt is not None
    nxt_wib = datetime.fromisoformat(nxt).astimezone(svc.WIB)
    assert nxt_wib == datetime(2026, 12, 9, 2, 0, tzinfo=svc.WIB)


def test_compute_next_run_at_hourly_advances_hour():
    now_wib = datetime(2026, 12, 8, 10, 30, tzinfo=svc.WIB)
    row = {"enabled": True, "cadence": "hourly", "run_hour": 0, "run_minute": 15, "day_of_week": 0}
    nxt = svc.compute_next_run_at(row, now_wib=now_wib)
    assert nxt is not None
    nxt_wib = datetime.fromisoformat(nxt).astimezone(svc.WIB)
    assert nxt_wib == datetime(2026, 12, 8, 11, 15, tzinfo=svc.WIB)


def test_is_schedule_due_daily_and_prevents_double_run():
    now_wib = datetime(2026, 12, 8, 2, 0, tzinfo=svc.WIB)
    sched = {
        "enabled": True,
        "cadence": "daily",
        "run_hour": 2,
        "run_minute": 0,
        "day_of_week": 0,
        "last_run_at": None,
    }
    assert svc.is_schedule_due(sched, now_wib=now_wib) is True

    # Already ran today -> False
    sched["last_run_at"] = (now_wib - timedelta(minutes=1)).astimezone(timezone.utc).isoformat()
    assert svc.is_schedule_due(sched, now_wib=now_wib) is False


def test_is_schedule_due_weekly_checks_day_of_week():
    # 2026-12-08 is Tuesday (weekday() == 1)
    now_wib = datetime(2026, 12, 8, 3, 0, tzinfo=svc.WIB)
    sched = {
        "enabled": True,
        "cadence": "weekly",
        "run_hour": 3,
        "run_minute": 0,
        "day_of_week": 6,  # Sunday
        "last_run_at": None,
    }
    assert svc.is_schedule_due(sched, now_wib=now_wib) is False
    sched["day_of_week"] = 1
    assert svc.is_schedule_due(sched, now_wib=now_wib) is True


def test_update_schedule_rejects_hourly_for_jdih_batch():
    with pytest.raises(ValueError):
        svc.update_schedule("jdih_batch", cadence="hourly")
