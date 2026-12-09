"""CLI 批量输入读取：支持包裹 JSON 对象、裸 JSON 数组与 JSONL 逐行记录。"""

import json
import sys
from pathlib import Path

from app.errors import BusinessError


def _read_text(path):
    if path == "-":
        return sys.stdin.buffer.read().decode("utf-8")
    return Path(path).read_text(encoding="utf-8")


def _wrap_parsed(parsed, kind):
    if isinstance(parsed, list):
        return {kind: parsed}
    if isinstance(parsed, dict):
        candidates = (kind, "exposures" if kind == "records" else "records", "items", "data")
        for key in candidates:
            if isinstance(parsed.get(key), list):
                payload = dict(parsed)
                payload[kind] = parsed[key]
                return payload
    raise BusinessError(f"JSON input must contain a {kind} list")


def load_bulk(path, kind):
    """返回可直接传给 service.ab_exposures / ab_backfill 的 payload。

    kind 为 ``exposures`` 或 ``records``。支持：
    - JSON 对象 ``{"exposures": [...]}`` / ``{"records": [...]}``；
    - 裸 JSON 数组；
    - JSONL（每行一条记录；整体不是单个 JSON 文档时逐行解析）。
    """
    raw = _read_text(path).strip()
    if not raw:
        raise BusinessError("Input file is empty")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = None
    if parsed is not None:
        return _wrap_parsed(parsed, kind)

    records = []
    for line_number, line in enumerate(raw.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as error:
            raise BusinessError(f"Invalid JSONL on line {line_number}: {error.msg}") from error
    if not records:
        raise BusinessError(f"Input contains no {kind} records")
    return {kind: records}
