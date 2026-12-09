"""全规模 SLA 验证：40 万曝光 / 120 万反馈下的回读延迟与常驻内存。

默认跳过（造数需要数秒）；显式启用：
    AB_SCALE=1 python3 -m pytest tests/test_ab_scale.py -q
或直接运行：
    python3 scripts/ab_scale_bench.py all --db /tmp/ab-scale.sqlite3
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("AB_SCALE") != "1", reason="set AB_SCALE=1 to run the full-scale SLA check")

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "scripts" / "ab_scale_bench.py"


def test_full_scale_read_sla_and_memory():
    with tempfile.TemporaryDirectory(prefix="ab-scale-") as tmp:
        db = Path(tmp) / "scale.sqlite3"
        proc = subprocess.run(
            [sys.executable, str(BENCH), "all", "--db", str(db), "--reads", "100"],
            capture_output=True, text=True, timeout=600, cwd=str(ROOT))
        assert proc.returncode == 0, f"bench failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        combined_line = next(line for line in proc.stdout.splitlines() if line.startswith("COMBINED "))
        combined = json.loads(combined_line[len("COMBINED "):])
        seed = combined["seed"]["seed_totals"]
        assert seed["exposures"] == 400_000
        assert seed["items"] == 1_200_000
        assert seed["feedback"] == 1_200_000
        sla = combined["read"]["sla"]
        assert sla["observed_slowest_seconds"] <= 1.1, sla
        assert sla["observed_peak_rss_mib"] <= 352, sla
        assert combined["seed"]["integrity"]["checksum_ok"]
        assert combined["seed"]["integrity"]["segment_rows_ok"]
        # 规模集同样复现辛普森结构：整体更高、标准化后更低。
        assert combined["seed"]["raw_delta"] > 0
        assert combined["seed"]["adjusted_delta"] < 0
