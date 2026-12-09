#!/usr/bin/env python3
"""版本对照回读的规模与内存基准（题目 SLA：慢请求 <= 1.1s，常驻 <= 352MiB）。

用法：
  python3 scripts/ab_scale_bench.py seed --db /tmp/ab-scale.sqlite3
  python3 scripts/ab_scale_bench.py read --db /tmp/ab-scale.sqlite3 [--reads 100] [--http]
  python3 scripts/ab_scale_bench.py all  --db /tmp/ab-scale.sqlite3 [--reads 100]

``all`` 会以子进程分别执行 seed 与 read，使读取进程的峰值 RSS 不被造数过程污染。
结果以单个 JSON 对象打印到 stdout，阈值不满足时退出码为 1。
"""

import argparse
import http.client
import json
import os
import resource
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.access import Actor  # noqa: E402
from app.http_api import create_server  # noqa: E402
from app.jsoncodec import dump  # noqa: E402
from app.service import CatalogService  # noqa: E402
from app.abtest import scenario  # noqa: E402

READ_LATENCY_LIMIT = 1.1
RSS_LIMIT_MIB = 352
HTTP_TOKEN = "scale-bench-reader-token-000000000001"


def _rss_mib():
    maxrss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    vmhwm_kb = None
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith("VmHWM:"):
                vmhwm_kb = int(line.split()[1])
                break
    except OSError:
        pass
    return {"ru_maxrss_mib": round(maxrss_kb / 1024, 1),
            "vmhwm_mib": round((vmhwm_kb or maxrss_kb) / 1024, 1)}


def mode_seed(db_path):
    service = CatalogService(db_path)
    progress_every = [0]

    def progress(totals):
        progress_every[0] += 1
        if progress_every[0] % 10 == 0:
            print(f"  ...inserted items={totals['items']} feedback={totals['feedback']}",
                  file=sys.stderr, flush=True)

    started = time.perf_counter()
    totals = scenario.build_scale(service.ab, progress=progress)
    seed_seconds = round(time.perf_counter() - started, 3)
    started = time.perf_counter()
    report = service.ab.publish(actor="scale-bench", payload={"note": "scale-sla"})
    publish_seconds = round(time.perf_counter() - started, 3)
    integrity = service.ab.integrity(report["report_no"])
    result = {
        "mode": "seed", "db": db_path,
        "seed_totals": totals,
        "seed_seconds": seed_seconds,
        "publish_seconds": publish_seconds,
        "report_no": report["report_no"],
        "decision_action": report["decision"]["action"],
        "raw_delta": report["decomposition"]["raw_delta"],
        "adjusted_delta": report["standardized_overlap"]["delta_new_minus_old"],
        "integrity": integrity,
        "rss": _rss_mib(),
    }
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    if totals["exposures"] != 400_000 or totals["feedback"] != 1_200_000:
        print("SCALE COUNT MISMATCH", file=sys.stderr)
        return 1
    if not integrity["checksum_ok"] or not integrity["segment_rows_ok"]:
        print("INTEGRITY FAILURE", file=sys.stderr)
        return 1
    return 0


def _time_direct_reads(service, reads):
    samples = []
    payload_sizes = []
    report_no = service.ab.read_report()["report_no"]
    for _ in range(reads):
        started = time.perf_counter()
        report = service.ab.read_report(report_no)
        body = dump(report)
        samples.append(time.perf_counter() - started)
        payload_sizes.append(len(body))
    return _latency_stats(samples), {"report_bytes": max(payload_sizes)}


def _latency_stats(samples):
    ordered = sorted(samples)
    return {
        "count": len(samples),
        "avg_seconds": round(statistics.mean(samples), 6),
        "p50_seconds": round(ordered[len(ordered) // 2], 6),
        "p95_seconds": round(ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))], 6),
        "max_seconds": round(max(samples), 6),
    }


def _start_http(service):
    tokens = {HTTP_TOKEN: Actor("scale-reader", "viewer")}
    server = create_server(("127.0.0.1", 0), service, tokens)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return server, thread


def _time_http_reads(port, reads):
    samples = []
    for _ in range(reads):
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        started = time.perf_counter()
        try:
            client.request("GET", "/v1/ab/report",
                            headers={"Authorization": f"Bearer {HTTP_TOKEN}"})
            response = client.getresponse()
            body = response.read()
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}: {body[:200]!r}")
        finally:
            client.close()
        samples.append(time.perf_counter() - started)
    return _latency_stats(samples)


def mode_read(db_path, reads, use_http):
    service = CatalogService(db_path)
    direct, extra = _time_direct_reads(service, reads)
    result = {"mode": "read", "db": db_path, "reads": reads,
              "direct_read": direct, **extra, "rss": _rss_mib()}
    server = None
    if use_http:
        server, thread = _start_http(service)
        try:
            # 等待服务就绪。
            deadline = time.perf_counter() + 5
            while time.perf_counter() < deadline:
                try:
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=1)
                    conn.request("GET", "/healthz")
                    conn.getresponse().read()
                    conn.close()
                    break
                except OSError:
                    time.sleep(0.02)
            result["http_read"] = _time_http_reads(server.server_port, reads)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
        result["rss_after_http"] = _rss_mib()
    slow = max(direct["max_seconds"],
               result.get("http_read", {}).get("max_seconds", 0.0))
    rss = max(result["rss"]["vmhwm_mib"],
              result.get("rss_after_http", result["rss"])["vmhwm_mib"])
    result["sla"] = {"latency_limit_seconds": READ_LATENCY_LIMIT,
                     "observed_slowest_seconds": slow,
                     "rss_limit_mib": RSS_LIMIT_MIB, "observed_peak_rss_mib": rss,
                     "passed": slow <= READ_LATENCY_LIMIT and rss <= RSS_LIMIT_MIB}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result["sla"]["passed"] else 2


def mode_all(db_path, reads):
    script = Path(__file__).resolve()
    seed_proc = subprocess.run([sys.executable, str(script), "seed", "--db", db_path],
                               capture_output=True, text=True, timeout=600)
    if seed_proc.returncode != 0:
        print(seed_proc.stdout)
        print(seed_proc.stderr, file=sys.stderr)
        return 1
    seed_result = json.loads(seed_proc.stdout.strip().splitlines()[-1])
    read_proc = subprocess.run([sys.executable, str(script), "read", "--db", db_path,
                                "--reads", str(reads), "--http"],
                               capture_output=True, text=True, timeout=300)
    print(read_proc.stdout)
    if read_proc.returncode not in (0, 2):
        print(read_proc.stderr, file=sys.stderr)
        return 1
    read_result = json.loads(read_proc.stdout.strip().splitlines()[-1])
    combined = {"seed": seed_result, "read": read_result, "sla": read_result.get("sla")}
    print("COMBINED " + json.dumps(combined, ensure_ascii=False, sort_keys=True))
    return 0 if read_proc.returncode == 0 else 2


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("seed", "read", "all"):
        child = sub.add_parser(name)
        child.add_argument("--db", required=True)
        if name != "seed":
            child.add_argument("--reads", type=int, default=100)
        if name == "read":
            child.add_argument("--http", action="store_true")
    args = parser.parse_args(argv)
    if args.mode == "seed":
        return mode_seed(args.db)
    if args.mode == "read":
        return mode_read(args.db, args.reads, args.http)
    return mode_all(args.db, args.reads)


if __name__ == "__main__":
    raise SystemExit(main())
