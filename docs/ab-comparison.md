# 回程车行·筛选版本对照决策（A/B）

新版筛选“先给低价车”、旧版“先给高价车”，两版价位构成不同。直接比整体选中率会
被构成变化误导（辛普森悖论）。本子系统把两个问题分开回答：

1. **筛选本身是否变好**：只看两版都出现过的车，在每个价位段内对比，并用统一的
   共同价位权重做直接标准化（`standardized_overlap`）。
2. **整体放量后的选中**：保留各版真实价位构成的原始选中率（`overall` /
   `rollout_view`），其中包含新版独有的高价选中率低价车批次（`new_only_batch`）。

决策规则在 `app/abtest/analysis.py::_decide`：当共有车各可评估段新版全部更低、
标准化差值为负，而原始整体差值为正时，判定
`filter_worse_but_overall_higher`，动作 `hold_no_expansion`（不继续放量），
并给出可审计的中文理由与建议。

## 口径与数学

- 曝光单位：`ab_exposures` 一行一次筛选请求；`ab_exposure_items` 一行一辆被展示的
  车（曝光-车对）。选中率分母是曝光-车对数；`ab_selections.event='selected'` 为选中。
- **版本归属不可变**：曝光落库时把 `version` 同时写在 `ab_exposures` 与每个
  `ab_exposure_items.version` 快照列上；晚到反馈只追加，通过
  `(exposure_id, car_id)` 回连曝光行取版本。任何发布/回滚都不改写历史归属。
- **价位段**：默认 `low <8万`、`mid 8–12万`、`high 12–20万`、`premium ≥20万`
  （元，左闭右开）。价格按曝光时落库的整数价格快照分段；发布时可携带自定义
  `bands`，分析会用价格重新分段，不依赖可变车辆目录。
- **标准化**：对共有车重叠口径，`q_v,s` 为版本 v 重叠曝光在段 s 的占比，共同权重
  `w_s=(q_old,s+q_new,s)/2`，`std_v=Σ w_s·r_v,s`。`std_new−std_old` 即剔除价位
  构成后的筛选效果。
- **整体差值分解（对称 Kitagawa/Oaxaca）**：对全部段
  `R_v=Σ w_v,s r_v,s`，恒等拆成

  ```
  Δraw = Σ (w_new−w_old)·(r_new+r_old)/2   # 构成/混合效应
       + Σ (w_new+w_old)/2·(r_new−r_old)/2 # 段内筛选效应
  ```

  报告给出每段两项与 `identity_residual`（实测为 0）。仅单侧出现的段整段计入
  构成/覆盖效应（新版独有的低价车批次即在此显形）。
- 每段附两比例 z 检验与 0.05 显著性；`min_sample` 控制每格最小样本（默认 100）。

题目叙事数据集（`python3 -m app ab-demo`）的实测结果：

| 指标 | 旧版 | 新版 | 差值 |
|---|---|---|---|
| 原始整体选中率（真实构成） | 0.151154 | 0.193929 | **+0.042775（看似更好）** |
| 共有车标准化选中率（共同构成） | 0.166875 | 0.106875 | **−0.060000（筛选更差）** |
| 共有车·低价段 | 0.200（60/300） | 0.140（84/600） | −0.060，z=−2.31 显著 |
| 共有车·中价段 | 0.180（72/400） | 0.120（60/500） | −0.060，z=−2.53 显著 |
| 共有车·高价段 | 0.150（75/500） | 0.090（27/300） | −0.060，z=−2.46 显著 |
| 共有车·豪华段 | 0.120（48/400） | 0.060（12/200） | −0.060，z=−2.31 显著 |
| 新版独有低价车批次 | — | 0.300（360/1200） | 60 辆新车、1200 车对 |

分解：构成效应 `+0.062335`，段内筛选效应 `−0.019560`，残差 `0`。
结论：**整体上升全部来自价位构成迁移与新增高选中率低价车；同车同段对比下新版筛选
全面变差，不应据整体指标继续放量。**

## HTTP 接口

所有 `/v1/ab/*` 都需要 Bearer 令牌（与既有三角色同一套令牌）。读接口任意角色可用；
曝光/补录需要 `editor` 或 `publisher`；发布需要 `publisher`。写变更支持
`Idempotency-Key`（同账号同键同内容重放返回原回执，换内容返回 409）。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/v1/ab/report?no=N` | 回读已发布对照快照；省略 `no` 读当前活指针。**SLA 读路径**，直接读不可变 JSON 与物化分层行 |
| GET | `/v1/ab/reports` | 已发布报告列表与当前活报告号 |
| GET | `/v1/ab/compare?min_sample=100&bands=<JSON>` | 用当前原始数据即时计算（不落快照） |
| POST | `/v1/ab/exposures` | 批量登记曝光，body `{"exposures":[{id?,version,cars:[{car_id,price,segment?}]}]}`；`version` 接受 old/new 及 `旧版/新版/v1/v2/high-price/low-price` 等别名 |
| POST | `/v1/ab/feedback` | 单条选中反馈 `{exposure_id,car_id,event?,record_id?}`；返回 `version` 即曝光时版本；`(曝光,车,事件)` 去重 |
| POST | `/v1/ab/backfill` | 批量补录晚到反馈 `{"batch_id?","records":[...]}`，按自然键与 `record_id` 去重，返回 inserted/duplicated |
| POST | `/v1/ab/publish` | 原子生成并发布对照快照，body 可带 `expected_report`（CAS）、`bands`、`min_sample`、`note`；需 `Idempotency-Key` |

错误沿用既有约定：400 输入错误、401/403 鉴权、404 不存在、409 版本冲突或幂等键内容
冲突、503 数据库忙。

### 发布与补录并发的一致性

- 每份报告是**不可变快照**：发布在单个 SQLite 写事务内完成
  `聚合 → 写 ab_reports(报告 JSON+checksum) → 写 ab_report_segments /
  ab_report_cars 物化行 → 更新 ab_live_report 单例指针`。
- 指针切换与快照提交在同一事务；读请求在 WAL 下读已提交的完整快照，绝不会读到
  半份报告，也不会把两个版本的列混在一起（old/new 各自来自曝光行的版本归属）。
- 发布失败（CAS 冲突、非法分段、数据异常等）事务整体回滚：不新增报告、不移动指针，
  旧版完整对照仍可经 `/v1/ab/report` 与 `/v1/ab/reports/<no>` 回读；
  `ABCompare.integrity(no)` 可复核 checksum 与物化行。
- 补录只追加原始反馈，不修改任何已发布快照；晚到记录进入下一次发布，且永远计入其
  曝光时版本。并发测试见 `tests/test_ab_compare.py`
  （`test_concurrent_backfill_and_publish_each_report_is_complete` 等）。

## CLI

```sh
# 构造题目叙事数据集并发布对照（输出含 decision 与全部指标）
python3 -m app --db data/ab-demo.sqlite3 ab-demo

# 回读当前/指定快照、即时计算、列出报告
python3 -m app --db data/ab-demo.sqlite3 ab-report
python3 -m app --db data/ab-demo.sqlite3 ab-report --no 1
python3 -m app --db data/ab-demo.sqlite3 ab-compare --min-sample 100
python3 -m app --db data/ab-demo.sqlite3 ab-reports

# 批量导入（JSON 包裹数组或 JSONL 均可）与补录
python3 -m app --db data/ab-demo.sqlite3 ab-exposures examples/ab-exposures.jsonl --key exp-1
python3 -m app --db data/ab-demo.sqlite3 ab-backfill examples/ab-backfill.json --key bf-1

# 发布（CAS 可选）
python3 -m app --db data/ab-demo.sqlite3 ab-publish --key pub-1 --expected 1 --note "周对照"
```

HTTP 服务与既有电池目录共用 `python3 -m app serve` 与三令牌环境变量，AB 路由随服务
一并提供。

## 规模与内存验证

`scripts/ab_scale_bench.py` 按题目规模造数（精确配额、分块插入、流式聚合，Python
侧只保留段级小结果）：

```sh
python3 scripts/ab_scale_bench.py all --db /tmp/ab-scale.sqlite3 --reads 100
# 或：AB_SCALE=1 python3 -m pytest tests/test_ab_scale.py -q
```

最近一次在本容器（10 CPU、Python 3.11.2、SQLite 3.40 WAL）的实测：

- 数据量：**400,000 次曝光会话**（old/new 各 200,000，每会话 3 车）、
  **1,200,000 条曝光-车项**、**1,200,000 条反馈**（其中 209,400 条 selected，
  41,880 条标记为晚到补录）。
- 回读延迟（100 次，含 JSON 序列化）：直接服务调用最大 **0.83 ms**；
  经真实 HTTP `/v1/ab/report` 最大 **3.47 ms**。SLA 上限 1.1 s，余量约 300 倍。
- 读取进程峰值常驻内存 `VmHWM` **≈24.8 MiB**（含 HTTP 服务线程），上限 352 MiB。
- 全量造数约 23 s、快照发布聚合约 8 s（写路径，不在回读 SLA 内）；快照校验和与
  分层物化行一致性检查通过。
- 规模集同样复现辛普森结构：原始 `raw_delta=+0.053`，共有车标准化
  `adjusted_delta=-0.06`，决策 `hold_no_expansion`。

测试：`python3 -m pytest -q`（57 passed，其中全规模 SLA 用例默认 skip，
`AB_SCALE=1` 时执行并断言上述阈值）。
