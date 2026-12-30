# 周期性个人支出记账智能体

本地优先、可恢复、可审计的多源支出管理实验项目。确定性账务内核负责金额、事务、唯一约束、核账、分类、入账、退款和周期报告；适配器与受限解析器只提供候选观察。公开仓库默认使用合成样本和 mock 路径，不依赖真实账户、Cookie、浏览器会话或云端服务。

## 1. 公开内容范围

- `src/`：业务内核、SQLite 迁移、CLI（含 `run-batch` 来源装配扩展、`schedule` 与 `metrics`）、解析器、真实/模拟来源显式装配与本地调度实现。
- `rules/`、`spec/`、`samples/`：双配置规则、字段与状态契约、合成样本及本 README 的演示载荷。
- `tests/`：离线合成测试和对抗测试；不会主动访问真实账户。
- `tools/`：统一回归、YAML／覆盖矩阵检查和只读探针脚本。
- `Agent-Final-Report/`：Overleaf 报告源稿，不包含个人信息、Overleaf 私有链接、PDF 或编译缓存。

真实订单、Cookie、浏览器配置、sidecar、原始 capture、本地数据库、私有截图、姓名／学号和云端私有链接不属于公开内容。`local-private/` 及开发过程文档不进入公开文件白名单。

## 2. 环境安装

推荐 Python 3.12。macOS 与 Linux 均可运行以下 Bash 命令；Windows 请先使用 WSL 或在 PowerShell 中做等价的环境变量设置。

### 方式 A：Conda（与项目验收环境一致）

```bash
conda env create -f environment.yml
conda activate bookkeeper-dev
python -m pip install -r requirements-dev.txt
export PYTHONPATH="$PWD/src"
```

### 方式 B：标准 venv

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
export PYTHONPATH="$PWD/src"
```

检查安装：

```bash
python -m pip check
python -m bookkeeper.cli.main --help
```

依赖版本由 `environment.yml` 和 `requirements-dev.txt` 锁定：Pydantic、Typer、PyYAML、pytest、tzdata、Pillow。SQLite 使用 Python 标准库。本仓库不需要在演示前安装灵光 CLI 或连接 WebBridge。

## 3. 合成样本端到端演示

演示载荷为 `samples/demo_payment.json`，商户、商品、账户与交易标识全部为虚构值，金额为 50.00 元。下面的 `--db` 指向临时目录，**不要省略**，以免写入本机默认数据库目录。

```bash
export PYTHONPATH="$PWD/src"
DEMO_DIR="${TMPDIR:-/tmp}/bookkeeper-course-demo"
mkdir -p "$DEMO_DIR"
DEMO_DB="$DEMO_DIR/demo.db"

python -m bookkeeper.cli.main init-db --db "$DEMO_DB"
python -m bookkeeper.cli.main inject samples/demo_payment.json --db "$DEMO_DB"
python -m bookkeeper.cli.main run-batch weekly-demo-2026-W51 --profile course --db "$DEMO_DB"
python -m bookkeeper.cli.main status --db "$DEMO_DB"
```

预期观察：

- 批次输出包含 `"result": "completed"`；
- 状态输出包含 `事项: {'posted': 1}`、`分录: {'expense': 1}`。

验证重放幂等：原样再次执行 `run-batch` 命令。预期返回包含 `"replay": true`，并再次执行 `status`，分录仍为 1 条：

```bash
python -m bookkeeper.cli.main run-batch weekly-demo-2026-W51 --profile course --db "$DEMO_DB"
python -m bookkeeper.cli.main status --db "$DEMO_DB"
```

CLI 关键语法：`inject` 的 JSON 文件路径和 `run-batch` 的批次键均为**位置参数**，分别写作 `inject <文件> --db <路径>` 和 `run-batch <批次键> --db <路径>`。

## 4. 回归测试与规则校验

在项目根目录运行：

```bash
PYTHONPATH=src bash tools/run_regression.sh
python -m pip check
```

该脚本依次执行：

1. 全量 `tests/` pytest；
2. YAML 严格解析与重复键检查；
3. 规则—合成样本覆盖矩阵只读检查。

脚本不会生成覆盖文件。当前最终实测（`PLAN_APPROVED v1.3` 第 2 轮审查残余项 M-12/M-13 收口后）为：全量 pytest **`927 passed in 45.04s`**（共 927 项），严格 YAML **32／32** 通过、39 条规则与 190 个样本覆盖检查通过并输出 `REGRESSION OK`，`python -m pip check` 输出 `No broken requirements found.`。其中原公开基线为 878 项，M7/M8 集成与审查整改合计新增 **49 项**离线合成测试（4 个新增测试文件单独复跑 `49 passed in 20.58s`，其中 M-12/M-13 新增 2 项定向 `2 passed in 6.20s`）；四个 M7 隔离测试文件在最终代码上单独运行 `239 passed in 0.29s`。（历史过程数字：v1.0 初测 912 passed/1 failed → v1.1 收口 913 passed → v1.2 整改后 925 passed → v1.3 当前 927 passed。）这些数字只代表离线测试，不代表真实平台长期双轨或云端部署验收。

## 5. 真实适配器、来源装配与本地调度的边界

- 共享装配已完成离线接线：`structuring.py` 以 `default=False` 非默认注册 `lingguang-payment-text-1.0` 与 `taobao-order-1.0`（默认解析器仍为 `mock-lingguang-payment-1.0`、`mock-taobao-order-1.0`），新增 `services/source_assembly.py` 显式装配来源、`services/scheduling.py` 本地触发/预检/恢复与 `services/metrics.py` 只读指标重算；`FileLock.acquire` 的 `blocking=True` 超时已修复（DEFER-001）。
- 默认路径不变：不带 `--sources-config` 的 `run-batch` 仍是 M1 合成闭环；来源装配在未给 `--db`／`--runtime-dir`／`--collect-until` 时拒绝执行，不会把真实库或默认账本目录设为缺省目标。

### 5.1 来源装配 JSON 示例与 CLI 用法（离线可用）

推荐 dict 形式 `{ "sources": [...] }`（也兼容直接 list），配置文件中**禁止**写入 Cookie／token／密码／api_key 等秘密字段或 `cookie:` 值（装配直接抛错且不回显秘密值）。

优先使用 `mock` kind 的纯离线示例（保存为 `sources.json`，`scenario_path` 相对配置文件目录解析；也可直接内联 `"scenario": {...}`）：

```json
{
  "sources": [
    {
      "kind": "mock_lingguang",
      "source_id": "mock_lg_demo",
      "account_id": "demo-acc",
      "coverage_start": "2026-12-01",
      "overlap_days": 1,
      "scenario": {
        "queries": [
          {
            "range": ["2026-12-01", "2026-12-15"],
            "answer": {
              "status": "ok",
              "declared_count": 1,
              "source_total_minor": 5000,
              "records": [
                {
                  "tx_id": "demo-tx-1",
                  "merchant": "虚构超市",
                  "product": "超市采买",
                  "paid_at": "2026-12-06T10:00:00+08:00",
                  "paid_amount_minor": 5000,
                  "consumption_kind": "ordinary_consumption",
                  "merchant_order_no": "demo-mo-1"
                }
              ]
            }
          }
        ]
      }
    }
  ]
}
```

四种 `kind` 的配置要点与安全边界：

- `mock_lingguang` / `mock_taobao`：`source_type` 分别为 `payment`／`order`；`scenario`（内联对象）或 `scenario_path`（YAML/JSON 文件）二选一；`parser_version` 缺省为 mock 默认版本；`overlap_days` 默认 1。`mock_taobao` 默认 `source_id="mock_taobao"`、`mock_lingguang` 默认 `source_id="mock_lingguang"`。
- `lingguang_cli`：强制 `source_type="payment"`，`parser_version` 仅允许 `lingguang-payment-text-1.0`（缺省即它），`overlap_days` 仅允许 0；`source_id` 缺省 `alipay_lingguang`；`sidecar_dir` 缺省 `<runtime_dir>/lingguang-sidecar`（适配器自建 0700，持久化 `local_uuid ↔ session_id ↔ query_id` 映射）；`cli_path`（默认 `"lingguang"`）、`get_answer_wait_seconds`（默认 45）、`process_timeout_seconds`（默认 120）可配置。**真实 kind 要求 `--runtime-dir` 在项目根目录之外，或位于已 gitignore 的 `<项目根>/local-private/` 内**，装配时创建并设 0700。构建适配器不会执行子进程；真实 `ask` 仍须单独授权。
- `taobao_webbridge`：强制 `source_type="order"`，`parser_version` 仅允许 `taobao-order-1.0`；`source_id` 缺省 `taobao`；`private_dir` 缺省 `<runtime_dir>/taobao-private`；`base_url` 缺省 `http://127.0.0.1:10086/command`，若显式指定主机名必须为本机回环（`127.0.0.1` 或 `localhost`）；可配 `session`、`max_pages`、`time_budget_seconds`。构建 transport／适配器不会发 HTTP。

上述命令示例（全部显式指定独立 `--db`，`run-batch` 的 `batch_key` 与 `schedule trigger` 的 `TRIGGER_TYPE` 为**位置参数**）：

```bash
# 带显式来源配置跑批次（三者必须同时给；未给 --sources-config 而单独给 --runtime-dir/--collect-until 会被拒绝）
python -m bookkeeper.cli.main run-batch weekly-demo-m7 \
  --sources-config sources.json --db /tmp/bk-demo/run.db \
  --runtime-dir /tmp/bk-demo/runtime --collect-until 2026-12-15 \
  --target-period 2026-12 --profile course

# 纯只读预检（--db 必须已存在，否则退出码 2 且不创建文件；不执行外部 CLI/HTTP，不写审计）
python -m bookkeeper.cli.main schedule preflight \
  --db /tmp/bk-demo/run.db --sources-config sources.json --runtime-dir /tmp/bk-demo/runtime
# 注：preflight 与 metrics 为逻辑只读；WAL 模式下 SQLite 可能创建/更新 -shm/-wal 文件（不改业务表/审计）

# 本地调度触发：TRIGGER_TYPE ∈ {preflight, weekly, monthly_close, annual_close, manual_replay, recovery}
# --period 映射目标周期，--batch-key 映射 manual_replay/recovery 的目标批次键；默认不带 --sources-config 时 context=None
python -m bookkeeper.cli.main schedule trigger weekly \
  --scheduled-at 2026-12-15T09:00:00+08:00 --db /tmp/bk-demo/run.db \
  --sources-config sources.json --runtime-dir /tmp/bk-demo/runtime --collect-until 2026-12-15
python -m bookkeeper.cli.main schedule trigger manual_replay \
  --scheduled-at 2026-12-16T09:00:00+08:00 --batch-key <上一步返回的批次键> \
  --db /tmp/bk-demo/run.db --runtime-dir /tmp/bk-demo/runtime

# 只读运行指标重算（只输出计数，不输出商户/订单/账户明细；--db 不存在时报错退出 2 且不建库）
python -m bookkeeper.cli.main metrics --db /tmp/bk-demo/run.db
```

#### 锁、合并月结、只读与错误协议的真实行为

- **批次互斥锁与统一锁目录**：`schedule trigger` 的 `weekly`／`manual_replay`／`recovery` 与 `run-batch --sources-config` 对同一实际 `batch_key` 共用 `batch_lock_name(batch_key)`（`--sources-config` CLI 路径锁超时 5 秒）。触发/批次锁目录默认统一锚定为**数据库文件所在目录下的 `locks`**（`default_lock_dir(conn)`，即 `<db目录>/locks`），在 `execute_trigger` 未显式传 `lock_dir` 时不随 `context.lock_dir` 或 `runtime_dir` 变化；显式传 `lock_dir` 参数时仍尊重参数覆盖（CLI `run-batch --sources-config` 无显式锁目录选项，固定用 `<db目录>/locks`）。已在本机 SQLite 文件库并发测试中验证：同一 `batch_key` 的并发入口在同一锁文件上互斥，后进入者超时抛 `LockBusy`（CLI 输出 JSON 错误并退出码 2），不因锁名不同并发进入同一批次状态机；不带 `--sources-config` 的默认 `run-batch` 保持原行为。
- **manual_replay / recovery 保护**：`manual_replay` 仅允许终态（`completed`／`completed_with_open_issues`）或 `awaiting_feedback` 批次，其余阶段抛 `ValueError` 且不推进；`manual_replay` 与带 `target_batch_key` 的 `recovery` 拒绝月结／年结内部批次（`monthly-close:*`／`annual-close:*` 或内部 `trigger_type`／检查点标志），内部批次 `result='final_pack_generated'` 不变。崩溃在 `collecting`（或 `failed` 且 `resume_stage='collecting'`）的批次用 `recovery` 恢复时必须提供非空 `context` 且 `context.sources` 非空，否则拒绝且不改变原批次状态。非 `ParseFailure` 的解析器异常记 `parse_run` 为 `failed_deterministic`（error 与 problems 仅含安全码 `parser_exception:<异常类名>`）、`capture_status='failed'` 并登记 `coverage_gap`、不推进 `validated_cursor`，不回显异常原文。
- **周月合并月结与来源锁冲突**：显式给定非空 `merge_group` 时必须提供非空 `context` 且 `context.sources` 非空（否则 `ValueError`，不建伪 weekly 或月结批次）；仅由“每月 1 日且周六”自动识别合并但无 `context.sources` 时，退化为非合并月结（不建伪采集批次）。合并路径先执行共享采集批次 `run_batch`：若存在 `collecting.locked_out`（来源采集锁被占用），先按“当前游标（或 `coverage_start`）至 `collect_until`”的未覆盖区间调用既有 `register_gap`（`reason='source_lock_busy'`，幂等）登记开放缺口，随后在 `begin_monthly_close`／`finalize_monthly_close` **之前**抛 `LockBusy` 中止——不会留下 `monthly-close:<period>` 批次或 `closing` 行；释放来源锁后再次执行月结，会通过既有缺口补采推进并将缺口置为 `resolved`。年结触发固定按“先 `seal-<year>-12`、后 `seal-<year>`”顺序加锁并逆序释放，锁冲突抛 `LockBusy`。**合并月结与 weekly 的批次锁串行化（M-12）**：合并月结（与运行分支一致的 `is_merged` 条件）在进入内层共享采集 `run_batch(cbk)` 之前，按“先月封存锁 `seal_lock_name(period)`、后批次锁 `batch_lock_name(cbk)`”顺序获取锁并逆序释放；weekly 只获取批次锁、不反向获取 seal 锁。已在双线程 Event 交错合成测试中验证：当 weekly 阻塞在适配器采集且持有同一 `cbk` 批次锁时，并发合并月结在 `LockBusy` 处失败、绝不进入内层 `run_batch`，也不留下 `monthly-close:<period>` 批次或 `closing` 行（部分获取的月封存锁同步释放）；weekly 正常完成后，串行补跑合并月结可正常进入 `closing`。该表述限于上述已验证的单机文件锁与锁目录口径，不外推为多机/NFS 等未验收环境的绝对保证。
- **逻辑只读与 WAL 文件**：`schedule preflight` 与 `metrics` 使用 `mode=ro` 只读连接，属**逻辑只读**——不写业务表、不写 `audit_record`、不修改主库数据、不执行外部进程或 HTTP。SQLite WAL 模式下只读连接仍可能创建或更新 `-shm`／`-wal` 共享内存与日志文件；本项目不使用 `immutable=1`，以避免忽略 WAL 帧造成脏读。`run_preflight` 对内置解析器可用性做非变异判断（即使内置注册项被测试 `pop` 也不会误报 `degraded`，也不改写 `PARSER_REGISTRY`）。
- **统一错误协议与秘密保护**：业务参数、装配配置（含 `scenario_path` YAML/JSON 中的秘密字段／值）、URL 安全（仅 `http` + 回环主机 + 无 userinfo + 合法端口）与互斥锁异常均输出脱敏 JSON `{"status": "error", ...}` 并以退出码 2 结束；消息只含字段路径与原因，不回显秘密值、`user:pass@...` URL 或原始非法配置值。Click 层缺少必填选项同样以退出码 2 退出（标准用法错误走 stderr）。`schedule trigger annual_close` 的月结前置于 12 月未封存时抛 `ValueError`（退出码 2），不写任何年结残留。

### 5.2 真实外部验证的已达成事实与未完成边界

- **淘宝真实接入未通过验收**：`taobao_webbridge.py` 对任何区间外订单整批拒绝（`filtered_result_contains_out_of_range_orders`），部分页、未确认末页、未解释警告均硬失败。但既有真实页面验证中日期筛选未被证明生效（多次结果作废或页数上限安全失败），因此**真实淘宝日期筛选、空结果确认与多页完整遍历均未通过**。适配器只有在完整区间覆盖证据成立时才返回成功。
- **灵光仅完成一次窄区间真实查询与原标识恢复**：真实窄区间 `[2026-12-23, 2026-12-30)` 首次查询取得 17 条观察（笔数与金额合计内部自洽，初因生命周期警告被完整性门禁拦截；窄白名单复核后凭 sidecar 恢复原 `query_id` 取答成功、未二次 `ask`，解析完整性门禁通过，见 `开发文档/M7-真实窄区间验证记录.md`——该记录仅供本地核对，不进入公开白名单）。但这**尚未做独立账单笔数/金额双轨核对，未连接正式库/游标或正式入账，也未验证无人值守**。灵光只读适配器未经重新授权和私有环境配置不应运行真实查询脚本。
- **长期验收与云端部署未完成**：M7 离线集成与本地调度通过**不等于**连续四个周批次双轨核对通过（连续四周双轨未开启、未验收）；OpenClaw 部署、真实触发与 Cron 按用户决定**暂缓**，未开发、未部署、未验收。
- 不要在公开仓库提交 `.env`、Cookie、数据库、`local-private/` 或任何运行截图。真实测试须在单独私有目录和一次性数据库中进行。

## 6. 报告编译

报告主文件为 `Agent-Final-Report/main.tex`。在 Overleaf 选择 **XeLaTeX** 编译器、**BibTeX** 参考文献工具，使用完整 TeX Live 环境。本地编译命令：

```bash
cd Agent-Final-Report
xelatex -interaction=nonstopmode main.tex
bibtex main
xelatex -interaction=nonstopmode main.tex
xelatex -interaction=nonstopmode main.tex
```

正文至第 4 章末须不超过 16 页，参考文献另起页。公开源稿保留姓名、学号、学习中心和 Overleaf 链接占位；含最终个人信息的 PDF 只向教师提交。
