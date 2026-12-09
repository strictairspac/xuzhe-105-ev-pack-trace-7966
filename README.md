# 回程车行·电池检测记录兼容推荐

回程二手电动车交易岗接收不同检测工位出的电池检测摘要。目录员用一致的容量状态和观测时间筛选试车候选。新格式、迟到记录和欠采样不能被误认为高置信度检测。

交接结果为附观测年龄、来源格式及可信状态的可派试车候选。

## 本地运行

使用 Python 3.11.2。应用只依赖标准库，SQLite 以 WAL 模式保存状态。
在新数据文件上运行演示。命令接受 JSON 文件，也可使用 `-` 从标准输入读取。

```sh
export CATALOG_DB=data/example.sqlite3
python3 -m app seed
python3 -m app demo
python3 -m app --actor demo-viewer --role viewer search examples/query.json
python3 -m app --actor demo-viewer --role viewer search examples/dirty-query.json
python3 -m app operate examples/operation.json --key sample-operation
python3 -m app --actor demo-viewer --role viewer search examples/after-query.json
python3 -m app deltas --limit 4
python3 -m unittest
```

正常样例首条结果为 `EV-PEAR`。异常样例结果为空或需澄清。
可在已配置 pytest 的测试环境中运行 `pytest -q`。

## 业务流程

- 导入电动车目录和带时间戳的实测摘要。
- 把容量百分数和比率统一成整数基点。
- 按过期窗口和采样数查出可用证据。
- 暂时退回登记复测，保留可确认的候选。
- 接收新版摘要并按序列拒收迟到覆盖。
- 为试车班提供稳定排序。

## 筛选版本对照与放量决策（A/B）

针对“旧版先给高价车、新版先给低价车”的放量决策，应用内置独立的版本对照子系统
`app/abtest/`（同样只依赖标准库 + SQLite/WAL）。它严格区分两件事：

- **筛选本身是否变好**：只在两版都出现过的车上、按价位段对比，并用对称共同权重做
  直接标准化，剔除价位构成变化（辛普森悖论）；
- **整体放量后的选中**：保留各版真实价位构成的原始选中率，新版独有的高价选中率
  低价车批次单独拆为 `new_only_batch`，不得计为版本提升。

晚到选中记录只追加，按曝光时落库的版本归因；对照以不可变快照发布，发布与补录并发时
读路径只看到完整快照，发布失败整体回滚、旧版对照完整保留。完整口径、HTTP/CLI 合约
与并发/SLA 说明见 [docs/ab-comparison.md](docs/ab-comparison.md)。

```sh
export CATALOG_DB=data/ab-demo.sqlite3
python3 -m app ab-demo          # 构造题目叙事数据并发布对照：结论 hold_no_expansion
python3 -m app ab-report        # 回读当前对照（含分段、标准化、分解与决策理由）
python3 -m app ab-compare       # 用当前原始数据即时计算
python3 -m app ab-publish --key pub-1   # 原子发布（可加 --expected CAS、--bands）
python3 -m app ab-exposures examples/ab-exposures.jsonl --key exp-1
python3 -m app ab-backfill examples/ab-backfill.json --key bf-1
python3 scripts/ab_scale_bench.py all --db /tmp/ab-scale.sqlite3   # 40万曝光/120万反馈 SLA
```

叙事数据下：原始整体选中率新版 0.1939 高于旧版 0.1512（`+0.0428`），但共有车统一
构成后新版 0.1069 低于旧版 0.1669（`−0.06`，四个价位段全部显著更低）；整体差值可
精确分解为构成效应 `+0.0623` 与段内筛选效应 `−0.0196`。规模基准实测回读 HTTP 最大
约 3.5 ms（上限 1.1 s）、读取进程峰值 RSS 约 25 MiB（上限 352 MiB）。

## HTTP 服务

通过环境变量传入三枚不同、长度至少 24 位的 ASCII 令牌。
`viewer` 可查询和反馈，`editor` 可导入和预演，`publisher` 可发布、回滚和审计。
`CATALOG_DB` 指定本地 SQLite 文件。`CATALOG_PORT` 可覆盖 Compose 的宿主机端口。

```sh
export CATALOG_VIEWER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_EDITOR_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
export CATALOG_PUBLISHER_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
docker compose up --build -d
```

默认 Compose 端口为 19804，健康检查为 `/healthz`。本地可运行 `python3 -m app serve --seed`。
可用接口见 [HTTP 字段](docs/http.md)，上线与回滚规则见 [变更发布](docs/releases.md)。

## 目录结构

```text
app/                  Python 应用入口、命令和 HTTP 服务
  access.py           三角色授权与请求身份
  cli*.py             JSON 子命令、输入解析和错误退出
  http_api.py         ThreadingHTTPServer 与请求并发上限
  protocol.py         版本化 HTTP 路由及 JSON 请求边界
  db.py / schema.py   SQLite WAL 初始化、事务和表约束
  inventory.py        有序输入、软撤回与草稿快照
  postings.py         版本化倒排词项及增量更新
  releases.py         发布代次、校验与回滚
  release_checks.py   样例预演及校验签名
  search.py           请求读取固定代次并分发给领域引擎
  mutations.py        在同一事务内执行领域操作和重新发布
  feedback.py        曝光与反馈登记
  journal.py         幂等回执和审计事件
  domain/            本业务查询、写入规则与演示数据
    contracts.py    项目约定、演示数据和可用操作
    engine.py       在线检索、推荐或答案选择
    workflow.py     业务变更校验及生成记录变更
    features.py      查询和写入共用的业务规则
  abtest/            筛选版本对照（A/B）：价位段、分层/标准化/分解、快照发布与归因
    segments.py     价位段与版本别名归一化
    schema.py       曝光/车项/反馈/对照快照表
    analysis.py     辛普森校正、共同权重标准化、Kitagawa 分解与放量决策
    store.py        导入、补录、原子发布、快照回读与完整性核对
    scenario.py     叙事数据集与 40 万/120 万规模生成器
    cli_io.py       JSON/JSONL 批量输入
tests/               unittest 业务规则、并发、发布与端到端测试
examples/            正常查询、异常查询、上线操作与 ab-* 对照样例
docs/                HTTP 合约、发布运行说明与 ab-comparison.md
scripts/             ab_scale_bench.py 规模/延迟/内存基准
Dockerfile           固定到 Python 3.11.2 的基础镜像
compose.yaml         API 服务和 SQLite 命名卷
requirements.txt     空依赖清单
pyproject.toml       工程元数据和可选 pytest 发现配置
```
