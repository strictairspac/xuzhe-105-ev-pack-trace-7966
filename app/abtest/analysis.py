"""版本对照的领域计算：分层、标准化、构成分解与放量决策。

所有计数都来自 SQLite 聚合，Python 侧只处理“按段聚合后的小结果集”，
因此 40 万曝光 / 120 万反馈规模下内存占用保持稳定。

口径约定
--------
- 曝光单位：``ab_exposures`` 一行一次筛选请求；``ab_exposure_items`` 一行一辆
  被展示的车（曝光-车对），选中率分母是曝光-车对数。
- 选中：``ab_selections.event='selected'``，按
  (exposure_id, car_id) 回连，版本取自曝光行（曝光时版本）。
- 重叠车（overlap）：在 old 与 new 两版下都至少出现过一次的 car_id。
"""

import math

from app.errors import BusinessError
from app.jsoncodec import dump
from app.abtest.segments import DEFAULT_BANDS, normalize_bands, segment_for

SELECTED_JOIN = (
    "LEFT JOIN ab_selections s "
    "ON s.exposure_id = i.exposure_id AND s.car_id = i.car_id AND s.event = 'selected'"
)
SELECTED_SUM = "SUM(CASE WHEN s.id IS NOT NULL THEN 1 ELSE 0 END)"


def rate(numerator, denominator):
    if not denominator:
        return None
    return round(numerator / denominator, 6)


def two_proportion_z(k_new, n_new, k_old, n_old):
    """两比例差异（new-old）的 pooled z 统计量。样本不足返回 None。"""
    if n_new <= 0 or n_old <= 0:
        return None
    p_new, p_old = k_new / n_new, k_old / n_old
    p_pool = (k_new + k_old) / (n_new + n_old)
    variance = p_pool * (1.0 - p_pool) * (1.0 / n_new + 1.0 / n_old)
    if variance <= 0:
        return 0.0
    return (p_new - p_old) / math.sqrt(variance)


def _normal_two_sided_p(z):
    if z is None:
        return None
    return math.erfc(abs(z) / math.sqrt(2.0))


def _register_segment_function(db, bands):
    """自定义分段时在该连接上注册纯 Python 分段函数。"""
    payload = dump(bands)

    def ab_segment(price, bands_json):
        try:
            import json
            bucketed = json.loads(bands_json)
        except (ValueError, TypeError):
            return "unbucketed"
        return segment_for(int(price), bucketed)

    db.create_function("ab_segment_band", 2, ab_segment)
    return "ab_segment_band(i.price, ?)", [payload]


def _segment_expression(db, bands):
    """返回 (SQL 分段表达式, 绑定参数)。默认分段直接用落库 segment 列。"""
    default_codes = [band["code"] for band in DEFAULT_BANDS]
    if [band["code"] for band in bands] == default_codes and all(
        band["low"] == default["low"] and band["high"] == default["high"]
        for band, default in zip(bands, DEFAULT_BANDS)
    ):
        return "i.segment", []
    return _register_segment_function(db, bands)


def _cohort_cells(db, segment_expr, params):
    """按 版本×价位段×车群(overlap/old_only/new_only) 一次聚合。

    all 与 overlap 两个口径都可以从这份车群明细汇总得到，避免重复全表扫描。
    版本直接取曝光车项上的不可变快照列 ``version``（与 ab_exposures 同源写入）。
    """
    ctes = (
        "WITH car_cohort AS ("
        "SELECT car_id AS car_id, "
        "MAX(CASE WHEN version='old' THEN 1 ELSE 0 END) AS has_old, "
        "MAX(CASE WHEN version='new' THEN 1 ELSE 0 END) AS has_new "
        "FROM ab_exposure_items GROUP BY car_id)"
    )
    sql = (
        f"{ctes} "
        "SELECT i.version AS version, "
        f"{segment_expr} AS segment, "
        "CASE WHEN cc.has_old=1 AND cc.has_new=1 THEN 'overlap' "
        "     WHEN i.version='old' THEN 'old_only' "
        "     ELSE 'new_only' END AS cohort, "
        f"COUNT(*) AS n, {SELECTED_SUM} AS k "
        "FROM ab_exposure_items i "
        "JOIN car_cohort cc ON cc.car_id=i.car_id "
        f"{SELECTED_JOIN} "
        "GROUP BY i.version, segment, cohort"
    )
    cells = {}
    for row in db.execute(sql, params).fetchall():
        cells[(row["cohort"], row["version"], row["segment"])] = (int(row["n"]), int(row["k"]))
    return cells


def _cuts_from_cohort(cohort_cells):
    all_cells, overlap_cells = {}, {}
    for (cohort, version, segment), (n, k) in cohort_cells.items():
        total = all_cells.setdefault((version, segment), [0, 0])
        total[0] += n
        total[1] += k
        if cohort == "overlap":
            overlap = overlap_cells.setdefault((version, segment), [0, 0])
            overlap[0] += n
            overlap[1] += k
    return (dict((key, tuple(value)) for key, value in all_cells.items()),
            dict((key, tuple(value)) for key, value in overlap_cells.items()))


def _overlap_car_rows(db, segment_expr, params):
    """重叠车在每版本×段×车粒度的计数（用于落库明细与逐车核对）。"""
    ctes = (
        "WITH overlap_cars AS ("
        "SELECT car_id AS car_id FROM ab_exposure_items "
        "GROUP BY car_id HAVING COUNT(DISTINCT version)=2)"
    )
    sql = (
        f"{ctes} "
        "SELECT i.version AS version, "
        f"{segment_expr} AS segment, i.car_id AS car_id, "
        f"COUNT(*) AS n, {SELECTED_SUM} AS k "
        "FROM ab_exposure_items i "
        "JOIN overlap_cars o ON o.car_id=i.car_id "
        f"{SELECTED_JOIN} "
        "GROUP BY i.version, segment, i.car_id"
    )
    return [dict(row) for row in db.execute(sql, params).fetchall()]


def _car_membership(db):
    """统计各类车群的车数。"""
    rows = db.execute(
        "SELECT car_id AS car_id, "
        "MAX(CASE WHEN version='old' THEN 1 ELSE 0 END) AS has_old, "
        "MAX(CASE WHEN version='new' THEN 1 ELSE 0 END) AS has_new "
        "FROM ab_exposure_items GROUP BY car_id"
    ).fetchall()
    counts = {"overlap": 0, "old_only": 0, "new_only": 0, "total": len(rows)}
    for row in rows:
        if row["has_old"] and row["has_new"]:
            counts["overlap"] += 1
        elif row["has_old"]:
            counts["old_only"] += 1
        else:
            counts["new_only"] += 1
    return counts


def _version_totals(cells):
    totals = {}
    for version in ("old", "new"):
        n = sum(value[0] for (ver, _seg), value in cells.items() if ver == version)
        k = sum(value[1] for (ver, _seg), value in cells.items() if ver == version)
        totals[version] = {"exposed_items": n, "selected": k, "selection_rate": rate(k, n)}
    return totals


def _session_and_event_counts(db):
    sessions = {row["version"]: int(row["n"]) for row in db.execute(
        "SELECT version, COUNT(*) AS n FROM ab_exposures GROUP BY version")}
    events = {row["event"]: int(row["n"]) for row in db.execute(
        "SELECT event, COUNT(*) AS n FROM ab_selections GROUP BY event")}
    feedback_total = sum(events.values())
    return sessions, events, feedback_total


def _segment_block(bands, all_cells, overlap_cells, min_sample):
    """组装每价位段的 all / overlap 对比块。"""
    blocks = []
    for band in bands:
        code = band["code"]
        block = {"segment": code, "label": band["label"],
                 "price_range": [band["low"], band["high"]],
                 "all": None, "overlap": None}
        for scope, cells in (("all", all_cells), ("overlap", overlap_cells)):
            old_n, old_k = cells.get(("old", code), (0, 0))
            new_n, new_k = cells.get(("new", code), (0, 0))
            old_r, new_r = rate(old_k, old_n), rate(new_k, new_n)
            z = two_proportion_z(new_k, new_n, old_k, old_n)
            block[scope] = {
                "old": {"exposed_items": old_n, "selected": old_k, "selection_rate": old_r},
                "new": {"exposed_items": new_n, "selected": new_k, "selection_rate": new_r},
                "delta_new_minus_old": (round(new_r - old_r, 6)
                                        if old_r is not None and new_r is not None else None),
                "z": round(z, 4) if z is not None else None,
                "significant_0_05": bool(z is not None and abs(z) >= 1.96),
                "evaluable": old_n >= min_sample and new_n >= min_sample,
                "new_lower": bool(new_r is not None and old_r is not None and new_r < old_r),
            }
        blocks.append(block)
    return blocks


def _standardized_overlap(bands, overlap_cells):
    """用两版重叠段占比的对称均值作为共同权重，做直接标准化。

    权重 w_s=(q_old_s+q_new_s)/2，其中 q_v,s 是版本 v 重叠曝光在段 s 的占比；
    标准化差值恰好等于对称分解中的“段内效应”，即剔除价位构成后的筛选效果。
    """
    old_total = sum(overlap_cells.get(("old", b["code"]), (0, 0))[0] for b in bands)
    new_total = sum(overlap_cells.get(("new", b["code"]), (0, 0))[0] for b in bands)
    weights, std_old_terms, std_new_terms = [], 0.0, 0.0
    comparable = True
    for band in bands:
        code = band["code"]
        on, ok = overlap_cells.get(("old", code), (0, 0))
        nn, nk = overlap_cells.get(("new", code), (0, 0))
        qo = on / old_total if old_total else 0.0
        qn = nn / new_total if new_total else 0.0
        w = (qo + qn) / 2.0
        ro = ok / on if on else None
        rn = nk / nn if nn else None
        if ro is None or rn is None:
            comparable = False
            continue
        weights.append({"segment": code, "weight": round(w, 8),
                        "old_share": round(qo, 8), "new_share": round(qn, 8)})
        std_old_terms += w * ro
        std_new_terms += w * rn
    weight_sum = sum(item["weight"] for item in weights)
    if weight_sum > 0 and abs(weight_sum - 1.0) > 1e-9:
        std_old = std_old_terms / weight_sum
        std_new = std_new_terms / weight_sum
        for item in weights:
            item["weight"] = round(item["weight"] / weight_sum, 8)
    else:
        std_old, std_new = std_old_terms, std_new_terms
    return {
        "method": "direct_standardization_on_overlap_cars",
        "weight_basis": "symmetric_mean_of_old_new_overlap_segment_shares",
        "weights": weights,
        "old_rate": round(std_old, 6) if weights else None,
        "new_rate": round(std_new, 6) if weights else None,
        "delta_new_minus_old": round(std_new - std_old, 6) if weights else None,
        "comparable": comparable and bool(weights),
        "overlap_exposed_items": {"old": old_total, "new": new_total},
    }


def _symmetric_decomposition(bands, all_cells):
    """把原始整体差值精确拆成 构成效应 + 段内(筛选)效应。

    对每段 s，R_v=Σ w_v,s r_v,s；采用对称权重：
      构成效应 = Σ (w_n-w_o)·(r_n+r_o)/2
      段内效应 = Σ (w_n+w_o)/2·(r_n-r_o)
    仅单侧出现的段，缺失侧速率按另一侧速率填充，使其整段计入构成/覆盖效应，
    恒等式 Δraw = 构成 + 段内 始终成立。
    """
    old_n_total = sum(n for (ver, _s), (n, _k) in all_cells.items() if ver == "old")
    new_n_total = sum(n for (ver, _s), (n, _k) in all_cells.items() if ver == "new")
    parts, mix_total, within_total = [], 0.0, 0.0
    for band in bands:
        code = band["code"]
        on, ok = all_cells.get(("old", code), (0, 0))
        nn, nk = all_cells.get(("new", code), (0, 0))
        wo = on / old_n_total if old_n_total else 0.0
        wn = nn / new_n_total if new_n_total else 0.0
        ro = ok / on if on else None
        rn = nk / nn if nn else None
        if ro is None and rn is None:
            continue
        if ro is None:
            ro = rn
        if rn is None:
            rn = ro
        mix_effect = (wn - wo) * (rn + ro) / 2.0
        within_effect = (wn + wo) / 2.0 * (rn - ro)
        mix_total += mix_effect
        within_total += within_effect
        parts.append({"segment": code, "label": band["label"],
                      "old_share": round(wo, 8), "new_share": round(wn, 8),
                      "old_rate": round(ro, 6), "new_rate": round(rn, 6),
                      "composition_effect": round(mix_effect, 6),
                      "within_segment_effect": round(within_effect, 6)})
    raw_old = sum(k for (v, _s), (n, k) in all_cells.items() if v == "old") / old_n_total if old_n_total else None
    raw_new = sum(k for (v, _s), (n, k) in all_cells.items() if v == "new") / new_n_total if new_n_total else None
    raw_delta = (raw_new - raw_old) if raw_old is not None and raw_new is not None else None
    return {
        "method": "symmetric_kitagawa_oaxaca",
        "raw_old_rate": round(raw_old, 6) if raw_old is not None else None,
        "raw_new_rate": round(raw_new, 6) if raw_new is not None else None,
        "raw_delta": round(raw_delta, 6) if raw_delta is not None else None,
        "composition_effect": round(mix_total, 6),
        "within_segment_effect": round(within_total, 6),
        "identity_residual": round((raw_delta or 0.0) - mix_total - within_total, 9),
        "parts": parts,
    }


def _cohort_summary(bands, cohort_cells):
    cohorts = []
    for cohort in ("overlap", "old_only", "new_only"):
        for version in ("old", "new"):
            total_n = total_k = 0
            segments = {}
            for band in bands:
                n, k = cohort_cells.get((cohort, version, band["code"]), (0, 0))
                total_n += n
                total_k += k
                if n:
                    segments[band["code"]] = {"exposed_items": n, "selected": k, "selection_rate": rate(k, n)}
            if total_n or total_k:
                cohorts.append({"cohort": cohort, "version": version,
                                "exposed_items": total_n, "selected": total_k,
                                "selection_rate": rate(total_k, total_n),
                                "segments": segments})
    return cohorts


def _decide(blocks, standardized, decomposition, membership, min_sample):
    overlap_blocks = [block["overlap"] for block in blocks]
    evaluable = [block for block in overlap_blocks if block["evaluable"]]
    lower_blocks = [block for block in evaluable if block["new_lower"]]
    significant_lower = [block for block in evaluable
                         if block["new_lower"] and block["significant_0_05"]]
    adjusted_delta = standardized["delta_new_minus_old"]
    raw_delta = decomposition["raw_delta"]
    composition_effect = decomposition["composition_effect"]
    within_effect = decomposition["within_segment_effect"]

    filter_worse = (
        bool(evaluable)
        and len(lower_blocks) == len(evaluable)
        and adjusted_delta is not None
        and adjusted_delta < -1e-9
    )
    filter_better = (
        bool(evaluable)
        and all(block["delta_new_minus_old"] is not None and block["delta_new_minus_old"] > 1e-9
                for block in evaluable)
        and adjusted_delta is not None
        and adjusted_delta > 1e-9
    )
    simpson_pattern = bool(raw_delta is not None and raw_delta > 0 and filter_worse)

    reasons = []
    if raw_delta is not None:
        reasons.append(
            f"整体原始选中率：旧版 {decomposition['raw_old_rate']:.4f} → 新版 "
            f"{decomposition['raw_new_rate']:.4f}（差值 {raw_delta:+.4f}），"
            "这是放量后看到的总体结果，包含两版价位构成差异。")
    if adjusted_delta is not None:
        reasons.append(
            f"统一价位构成、只看两版共有车后，标准化选中率：旧版 "
            f"{standardized['old_rate']:.4f} → 新版 {standardized['new_rate']:.4f}"
            f"（差值 {adjusted_delta:+.4f}），代表筛选/排序本身的效果。")
    if evaluable:
        reasons.append(
            f"共有车各价位段对比：{len(lower_blocks)}/{len(evaluable)} 个可评估段新版更低，"
            f"其中 {len(significant_lower)} 段差异在 0.05 水平显著（z 检验）。")
    reasons.append(
        f"整体差值分解：价位构成效应 {composition_effect:+.4f}，"
        f"段内筛选效应 {within_effect:+.4f}（对称分解，恒等残差 "
        f"{decomposition['identity_residual']:g}）。")
    if membership.get("overlap"):
        reasons.append(
            f"两版共有车 {membership['overlap']} 辆；新版独有车 "
            f"{membership.get('new_only', 0)} 辆、旧版独有车 {membership.get('old_only', 0)} 辆，"
            "共有车对比与车群拆解分别给出，避免把新增供给计入版本提升。")
    if filter_worse and raw_delta is not None and raw_delta > 0:
        action = "hold_no_expansion"
        continue_rollout = False
        verdict = "filter_worse_but_overall_higher"
        recommendation = (
            "不建议按当前整体指标继续放量：新版在共有车的每个价位段选中率都更低，"
            "整体提升由低价构成迁移与新版独有的高价选中率低价车批次造成（辛普森式构成效应）。"
            "应暂停扩量、保留旧版完整对照，先修复新版排序在同价位段的选中表现；"
            "新增低价车批次应作为独立供给实验单独评估，不得计为筛选版本提升。")
    elif filter_worse:
        action = "do_not_expand"
        continue_rollout = False
        verdict = "filter_worse"
        recommendation = ("受控对比显示新版筛选本身更差，且整体选中也未改善，"
                          "不应继续放量，建议回退或修复后重新对照。")
    elif filter_better and raw_delta is not None and raw_delta >= 0:
        action = "continue_rollout"
        continue_rollout = True
        verdict = "filter_better"
        recommendation = ("统一价位构成后新版在各段共有车上表现更好，整体选中也不低于旧版，"
                          "可以继续放量并保留对照观测。")
    else:
        action = "inconclusive"
        continue_rollout = False
        verdict = "inconclusive"
        recommendation = (
            "现有样本不足以判定筛选优劣（段样本不足或方向不一致）；"
            "保持小流量对照并补齐晚到反馈后再发布结论。")

    return {
        "verdict": verdict,
        "action": action,
        "continue_rollout": continue_rollout,
        "filter_quality": "worse" if filter_worse else ("better" if filter_better else "inconclusive"),
        "simpson_composition_pattern": simpson_pattern,
        "evaluable_segments": len(evaluable),
        "segments_new_lower": len(lower_blocks),
        "segments_significantly_lower": len(significant_lower),
        "min_sample_per_cell": min_sample,
        "reasons": reasons,
        "recommendation": recommendation,
    }


def build_comparison(db, bands=None, min_sample=100):
    """从当前已提交数据计算完整对照报告（在调用方事务内运行，读到一致快照）。"""
    bands = normalize_bands(bands)
    if type(min_sample) is not int or not 1 <= min_sample <= 10**6:
        raise BusinessError("min_sample must be an integer from 1 to 1000000")
    segment_expr, params = _segment_expression(db, bands)

    cohort_cells = _cohort_cells(db, segment_expr, params)
    all_cells, overlap_cells = _cuts_from_cohort(cohort_cells)
    car_rows = _overlap_car_rows(db, segment_expr, params)
    membership = _car_membership(db)
    sessions, event_counts, feedback_total = _session_and_event_counts(db)

    blocks = _segment_block(bands, all_cells, overlap_cells, min_sample)
    standardized = _standardized_overlap(bands, overlap_cells)
    decomposition = _symmetric_decomposition(bands, all_cells)
    cohorts = _cohort_summary(bands, cohort_cells)
    decision = _decide(blocks, standardized, decomposition, membership, min_sample)

    new_only_batch = next((c for c in cohorts if c["cohort"] == "new_only" and c["version"] == "new"), None)
    old_only_batch = next((c for c in cohorts if c["cohort"] == "old_only" and c["version"] == "old"), None)

    report = {
        "schema": "chengcheng-ab-comparison/1",
        "bands": bands,
        "scale": {
            "exposure_sessions": {"old": sessions.get("old", 0), "new": sessions.get("new", 0),
                                  "total": sum(sessions.values())},
            "feedback_records": feedback_total,
            "feedback_events": event_counts,
            "distinct_cars": membership["total"],
            "car_membership": membership,
        },
        "overall": _version_totals(all_cells),
        "rollout_view": {
            "question": "整体放量后的选中（含真实价位构成与新增车批次）",
            "version": "new",
            "selection_rate": decomposition["raw_new_rate"],
            "old_baseline_rate": decomposition["raw_old_rate"],
            "delta_new_minus_old": decomposition["raw_delta"],
        },
        "segments": blocks,
        "standardized_overlap": standardized,
        "decomposition": decomposition,
        "cohorts": cohorts,
        "new_only_batch": new_only_batch,
        "old_only_batch": old_only_batch,
        "decision": decision,
    }
    return report, car_rows
