"""Concurrent performance & SLA benchmark harness (Case 23).

Usage:
    python scripts/benchmark_platform.py --mode mock --concurrency 5 --requests 15
    python scripts/benchmark_platform.py --mode live --base-url http://localhost:8000 --token <JWT>
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import sys
import time
from typing import Any

try:
    import psutil
except ImportError:
    psutil = None


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = int(round((pct / 100.0) * (len(sorted_vals) - 1)))
    idx = max(0, min(len(sorted_vals) - 1, idx))
    return round(float(sorted_vals[idx]), 2)


def _sample_resources() -> tuple[float, float]:
    if psutil is None:
        return 0.0, 0.0
    proc = psutil.Process(os.getpid())
    mem_mb = round(proc.memory_info().rss / (1024 * 1024), 2)
    cpu_pct = round(psutil.cpu_percent(interval=None), 2)
    return cpu_pct, mem_mb


def _run_mock_workload(workload: str) -> tuple[bool, float]:
    t0 = time.perf_counter()
    if workload == "search_rag":
        time.sleep(0.004)
    elif workload == "compliance_chat":
        time.sleep(0.008)
    else:
        time.sleep(0.006)
    return True, (time.perf_counter() - t0) * 1000.0


def _run_live_workload(workload: str, base_url: str, token: str) -> tuple[bool, float]:
    import requests

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    t0 = time.perf_counter()
    try:
        if workload == "search_rag":
            r = requests.get(f"{base_url}/api/regulations/search", params={"q": "POJK"}, headers=headers, timeout=15)
        elif workload == "compliance_chat":
            r = requests.get(f"{base_url}/api/healthz", timeout=10)
        else:
            r = requests.get(f"{base_url}/api/repository", headers=headers, timeout=15)
        ok = r.status_code < 400
    except Exception:
        ok = False
    return ok, (time.perf_counter() - t0) * 1000.0


def run_benchmark(
    *,
    mode: str = "mock",
    concurrency: int = 5,
    total_requests: int = 15,
    sla_p95_ms: float = 2500.0,
    sla_success_rate: float = 99.0,
    base_url: str = "http://127.0.0.1:8000",
    token: str = "",
) -> dict[str, Any]:
    workloads = ["search_rag", "compliance_chat", "drafting_assist"]
    tasks = [workloads[i % len(workloads)] for i in range(max(1, total_requests))]

    if psutil is not None:
        psutil.cpu_percent(interval=None)

    wall_t0 = time.perf_counter()
    latencies: list[float] = []
    successes = 0
    per_workload: dict[str, list[float]] = {w: [] for w in workloads}

    def _exec(w: str) -> tuple[str, bool, float]:
        if mode == "live":
            ok, ms = _run_live_workload(w, base_url.rstrip("/"), token)
        else:
            ok, ms = _run_mock_workload(w)
        return w, ok, ms

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, concurrency)) as pool:
        for w, ok, ms in pool.map(_exec, tasks):
            latencies.append(ms)
            per_workload[w].append(ms)
            if ok:
                successes += 1

    wall_s = max(0.0001, time.perf_counter() - wall_t0)
    sorted_lats = sorted(latencies)
    success_rate_pct = round((successes / len(tasks)) * 100.0, 2)
    p50_ms = _percentile(sorted_lats, 50)
    p95_ms = _percentile(sorted_lats, 95)
    p99_ms = _percentile(sorted_lats, 99)
    rps = round(len(tasks) / wall_s, 2)
    cpu_pct, mem_mb = _sample_resources()

    sla_passed = (p95_ms <= sla_p95_ms) and (success_rate_pct >= sla_success_rate)

    return {
        "mode": mode,
        "concurrency": concurrency,
        "requests": len(tasks),
        "p50_ms": p50_ms,
        "p95_ms": p95_ms,
        "p99_ms": p99_ms,
        "success_rate_pct": success_rate_pct,
        "rps": rps,
        "cpu_pct": cpu_pct,
        "mem_mb": mem_mb,
        "sla_thresholds": {
            "p95_ms": sla_p95_ms,
            "success_rate_pct": sla_success_rate,
        },
        "sla_passed": sla_passed,
        "workloads": {
            w: {
                "count": len(vals),
                "p50_ms": _percentile(sorted(vals), 50),
                "p95_ms": _percentile(sorted(vals), 95),
            }
            for w, vals in per_workload.items()
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LA-LegPro Platform Performance Benchmark")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--concurrency", type=int, default=5)
    parser.add_argument("--requests", type=int, default=15)
    parser.add_argument("--sla-p95-ms", type=float, default=2500.0)
    parser.add_argument("--sla-success-rate", type=float, default=99.0)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token", default="")
    parser.add_argument("--output-json", default="")
    args = parser.parse_args(argv)

    report = run_benchmark(
        mode=args.mode,
        concurrency=args.concurrency,
        total_requests=args.requests,
        sla_p95_ms=args.sla_p95_ms,
        sla_success_rate=args.sla_success_rate,
        base_url=args.base_url,
        token=args.token,
    )
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.output_json:
        os.makedirs(os.path.dirname(os.path.abspath(args.output_json)), exist_ok=True)
        with open(args.output_json, "w", encoding="utf-8") as f:
            f.write(rendered + "\n")
    return 0 if report["sla_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
