"""Case 23: Performance Benchmark harness & API latency percentile tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
BE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

os.environ.setdefault("JWT_SECRET", "test-secret-key-cat4")

from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from routers import engineer
from services.app_state import API_STATS


def test_benchmark_platform_mock_sla():
    script = os.path.join(BE_DIR, "scripts", "benchmark_platform.py")
    proc = subprocess.run(
        [sys.executable, script, "--mode", "mock", "--concurrency", "5", "--requests", "15"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    for key in ("p50_ms", "p95_ms", "p99_ms", "success_rate_pct", "rps", "cpu_pct", "mem_mb", "sla_passed"):
        assert key in report
    assert report["sla_passed"] is True
    assert report["success_rate_pct"] == 100.0


def test_engineer_api_stats_includes_latency_percentiles():
    API_STATS["/api/test-route"] = {"total": 5, "errors": 0, "latencies_ms": [10.0, 20.0, 30.0, 40.0, 50.0]}
    app = FastAPI()
    app.include_router(engineer.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "eng-1", "role": "insinyur ti"}

    client = TestClient(app)
    resp = client.get("/api/engineer/api-stats")
    assert resp.status_code == 200
    stats = resp.json()["stats"]
    match = [s for s in stats if s["route"] == "/api/test-route"]
    assert len(match) == 1
    assert match[0]["p50_ms"] == 30.0
    assert match[0]["p95_ms"] >= 40.0
    assert match[0]["p99_ms"] >= 40.0
