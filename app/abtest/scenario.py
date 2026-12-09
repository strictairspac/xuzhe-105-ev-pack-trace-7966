"""构造业务叙事数据集与规模压测数据集。

叙事集严格复现题目中的结构（数字为精确配额，非随机）：
- 两版共有的车，在四个价位段上新版选中率都更低（每段恰好低 6 个百分点）；
- 旧版曝光构成偏高价段，新版偏低价段；
- 新版另带一批旧版没有的低价车，选中率偏高（30%）；
- 于是原始整体选中率新版反而更高（辛普森式构成效应）。

规模集按同样结构放大到 40 万次曝光会话、120 万条反馈，且全程分块插入、
不把全量行留在 Python 内存。
"""

from app.abtest.segments import DEFAULT_BANDS


def _price(band_code, car_index):
    band = next(b for b in DEFAULT_BANDS if b["code"] == band_code)
    low, high = band["low"], band["high"]
    if high is None:
        return low + 18_000 + (car_index % 5) * 2_000
    width = high - low
    return low + 2_000 + (car_index * 7_000) % max(1, width - 4_000)


# 每个单元格：(版本, 车群, 段, 曝光-车对数 n, 选中数 k, 共享车池大小, 车 id 前缀)
# 顺序按版本聚拢：先 old 全部单元格，再 new 全部单元格。
NARRATIVE_PLAN = [
    # 两版共有车（同一 OV 车池，两版都出现）——旧版侧
    ("old", "overlap", "low", 300, 60, 24, "OV"),
    ("old", "overlap", "mid", 400, 72, 20, "OV"),
    ("old", "overlap", "high", 500, 75, 16, "OV"),
    ("old", "overlap", "premium", 400, 48, 12, "OV"),
    # 旧版独有的高价车（旧版先给高价车的构成）
    ("old", "old_only", "high", 600, 90, 40, "OLD"),
    ("old", "old_only", "premium", 400, 48, 30, "OLD"),
    # 两版共有车——新版侧
    ("new", "overlap", "low", 600, 84, 24, "OV"),
    ("new", "overlap", "mid", 500, 60, 20, "OV"),
    ("new", "overlap", "high", 300, 27, 16, "OV"),
    ("new", "overlap", "premium", 200, 12, 12, "OV"),
    # 新版独有的一批低价车，选中率偏高
    ("new", "new_only", "low", 1200, 360, 60, "NEW"),
]

# 规模集：每版 60 万曝光-车对 = 20 万次曝光会话 × 每会话 3 辆车；
# 两版合计 40 万曝光、120 万条反馈（每车对一条反馈结果）。
SCALE_PLAN = [
    ("old", "overlap", "low", 60_000, 12_000, 200, "OV"),
    ("old", "overlap", "mid", 80_000, 14_400, 160, "OV"),
    ("old", "overlap", "high", 100_000, 15_000, 120, "OV"),
    ("old", "overlap", "premium", 80_000, 9_600, 80, "OV"),
    ("old", "old_only", "high", 140_000, 21_000, 200, "OLD"),
    ("old", "old_only", "premium", 140_000, 16_800, 160, "OLD"),
    ("new", "overlap", "low", 120_000, 16_800, 200, "OV"),
    ("new", "overlap", "mid", 100_000, 12_000, 160, "OV"),
    ("new", "overlap", "high", 60_000, 5_400, 120, "OV"),
    ("new", "overlap", "premium", 40_000, 2_400, 80, "OV"),
    ("new", "new_only", "low", 280_000, 84_000, 400, "NEW"),
]

ITEMS_PER_EXPOSURE = 3
FLUSH_EXPOSURES = 2_000
BASE_TIME = "2026-11-15T09:00:00"
LATE_TIME = "2026-12-09T08:30:00"


def _build_plan(db, plan, *, batch_label, emit_nonselected_feedback=True, progress=None):
    """把配额计划流式写成 曝光/曝光车项/反馈 三类行。返回计数。

    每个版本的车项按每 ``ITEMS_PER_EXPOSURE`` 辆组成一次曝光；版本切换时
    允许最后一组不足 3 辆（叙事集如此），规模集每版车项恰为 3 的倍数。
    """
    exposure_buffer, item_buffer, feedback_buffer = [], [], []
    totals = {"exposures": 0, "items": 0, "feedback": 0, "selected": 0, "late_selected": 0}
    selected_ordinal = 0
    # 每个版本独立维护“当前组”，即使计划中版本交错也不会复用/撞号。
    group_state = {version: {"group_no": 0, "pos": 0, "exposure_id": None}
                   for version in ("old", "new")}

    def flush():
        if exposure_buffer:
            db.executemany(
                "INSERT INTO ab_exposures(id,version,actor,channel,exposed_at,seq,batch) "
                "VALUES (?,?,?,?,?,?,?)", exposure_buffer)
            exposure_buffer.clear()
        if item_buffer:
            db.executemany(
                "INSERT INTO ab_exposure_items"
                "(exposure_id,version,car_id,price,segment,position) VALUES (?,?,?,?,?,?)",
                item_buffer)
            item_buffer.clear()
        if feedback_buffer:
            db.executemany(
                "INSERT OR IGNORE INTO ab_selections"
                "(exposure_id,car_id,event,record_id,arrived_at,batch) VALUES (?,?,?,?,?,?)",
                feedback_buffer)
            feedback_buffer.clear()

    def add_item(version, band, car_id, price, selected):
        nonlocal selected_ordinal
        state = group_state[version]
        if state["pos"] == 0 and state["exposure_id"] is None:
            exposure_id = f"exp-{version}-{state['group_no']:07d}"
            state["exposure_id"] = exposure_id
            group_no = state["group_no"]
            exposed_at = (f"2026-11-{(group_no % 27) + 1:02d}T{group_no % 24:02d}:"
                          f"{(group_no * 7) % 60:02d}:00")
            exposure_buffer.append((exposure_id, version, "ab-scenario", "dealership-filter",
                                   exposed_at, group_no, batch_label))
            totals["exposures"] += 1
        exposure_id = state["exposure_id"]
        position = state["pos"]
        item_buffer.append((exposure_id, version, car_id, price, band, position))
        totals["items"] += 1
        if selected:
            selected_ordinal += 1
            late = selected_ordinal % 5 == 0
            if late:
                totals["late_selected"] += 1
            feedback_buffer.append((exposure_id, car_id, "selected",
                                    f"fb-{exposure_id}-{position}",
                                    LATE_TIME if late else None,
                                    "late-backfill" if late else batch_label))
            totals["selected"] += 1
        elif emit_nonselected_feedback:
            feedback_buffer.append((exposure_id, car_id, "dismissed",
                                    f"fb-{exposure_id}-{position}", None, batch_label))
        totals["feedback"] += 1
        state["pos"] += 1
        if state["pos"] == ITEMS_PER_EXPOSURE:
            state["pos"] = 0
            state["group_no"] += 1
            state["exposure_id"] = None
        if len(exposure_buffer) >= FLUSH_EXPOSURES:
            flush()
            if progress:
                progress(dict(totals))

    for version, _cohort, band, n, k, pool_size, prefix in plan:
        for j in range(n):
            car_index = j % pool_size
            car_id = f"{prefix}-{band}-{car_index:03d}"
            price = _price(band, car_index)
            # 精确配额：每格前 k 个为选中，保证段级选中率严格等于目标。
            add_item(version, band, car_id, price, j < k)
    flush()

    db.execute(
        "INSERT INTO ab_batches(id,kind,actor,records,inserted,duplicated) "
        "VALUES (?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET records=excluded.records,"
        "inserted=excluded.inserted",
        (f"batch-{batch_label}", "seed", "ab-scenario", totals["feedback"],
         totals["feedback"], 0))
    return totals


def build_narrative(ab):
    with ab.store.transaction(write=True) as db:
        totals = _build_plan(db, NARRATIVE_PLAN, batch_label="narrative")
    return totals


def build_scale(ab, progress=None):
    with ab.store.transaction(write=True) as db:
        totals = _build_plan(db, SCALE_PLAN, batch_label="scale-400k-1200k", progress=progress)
    return totals
