# 周期性个人支出记账智能体

本地优先、可恢复、可审计的多源支出管理实验项目。确定性账务内核负责金额、事务、唯一约束、核账、分类、入账、退款和周期报告；适配器与受限解析器只提供候选观察。公开仓库默认使用合成样本和 mock 路径，不依赖真实账户、Cookie、浏览器会话或云端服务。

## 1. 公开内容范围

- `src/`：业务内核、SQLite 迁移、CLI（含 `run-batch` 来源装配扩展、`schedule` 与 `metrics`）、解析器、真实/模拟来源显式装配与本地调度实现。
- `rules/`、`spec/`、`samples/`：双配置规则、字段与状态契约、合成样本及本 README 的演示载荷。
- `tests/`：离线合成测试和对抗测试；不会主动访问真实账户。
- `tools/`：统一回归、YAML／覆盖矩阵检查和只读探针脚本。
- `llm.example.yaml`：可选 OpenAI 兼容文本／视觉模型的无密钥配置模板；真实配置仅放 `local-private/llm.yaml`。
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

脚本不会生成覆盖文件。**当前含可选 M9 大模型接入与 `issues chat` 的版本已完成最新离线全量回归**：实测全量 pytest **`1070 passed`**（2026-12-31 复冻快照实测 `1070 passed in 47.89s`；构成为 M7/M8 离线基线 **927** 项＋四个 `test_llm_*.py` 合计 **79** 项（含新增 4 个温度参数化用例）＋`test_feedback_chat.py` **64** 项）。其中 `1066 passed` 是第 3 轮本地离线独立审查时的历史基线；后续因真实视觉模型只接受 `temperature=1` 的用户授权最小解冻增加了 4 个 `test_client_temperature_by_feature` 参数化用例并重新通过独立离线复核。严格 YAML **32／32** 通过、39 条规则与 190 个样本覆盖检查通过、`python -m pip check` 输出 `No broken requirements found.`、`git diff --check` 无错误。

**基线快照区分（勿混写）**：`927 passed` 是 M7/M8 离线阶段的历史离线基线；`1066 passed` 是 M9 第 3 轮离线独立审查基线；当前同步公开代码按 **`1070`** 离线回归口径表述。`public-v2` 保持为不含 M9 的历史 927 基线。离线测试通过本身不替代真实平台长期双轨或云端部署验收。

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
- 不要在公开仓库提交 `.env`、Cookie、数据库或 `local-private/`。真实平台账单截图、含私有信息的运行截图不得进入公开仓库；仅 `Agent-Final-Report/` 内经白名单审查的合成或脱敏说明图可按报告白名单收录。真实测试须在单独私有目录和一次性数据库中进行。

## 6. 统一大模型配置与使用边界

大模型能力是**可选增强**，不是账务内核的前提。公开仓库仍默认离线；没有 `local-private/llm.yaml`、文件不存在或 `enabled: false` 时，合成演示、mock 截图和全部确定性功能照旧运行。HTTP 客户端使用 Python 标准库，没有新增 SDK 依赖。

### 6.1 哪些环节使用模型

| 入口类别 | 当前命令与状态 | 模型能做什么 | 模型不能做什么／写边界 |
| --- | --- | --- | --- |
| 视觉候选 | 已接入 `vision ingest` / `vision retry` | 从实际处理后的图片提取商户、时间、金额等候选字段及置信度 | 只产出 `VisualCandidate`，不能直接创建经济事项、分录或绕过人工确认；retry 受实质视觉输入变化与最多 2 次尝试约束 |
| 通用工具规划 | 已接入 `agent ask` | 默认调用 5 个 `permission="read"` 工具；`--allow-write` 时额外声明且只额外声明 `batch_run_or_resume`、`pack_deliver` | 永不向模型声明或执行 `feedback_submit`；2 个写工具每次执行前须终端确认（默认否），未确认/EOF/中断均不执行。只读工具仍按既有机制写 `agent_tool` 审计 |
| 互动包只读解读 | 已接入 `issues explain` | 把既有互动包 JSON 转成易读文字 | 只改派生文字展示，不投递、不回答、不修改问题状态或 `no_progress_count` |
| 本地自然语言反馈会话 | 已接入 `issues chat` | 对当前 `pending`、已在本批投递且属于 5 个可答问题类型的候选抽取自然语言答案 | 人工确认后经内核 `submit_feedback` 写入；可保存本笔／场景先例（经内核 `_save_precedent`，不写规则注册表）、对警告过的未触及本批 pending 项记无进展并触发内核兜底／批次恢复；部分失败按本包审计如实对账 |
| 报告解读 | 已接入 `reports explain` | 基于既有月报／年报 JSON 生成摘要、亮点和限制说明 | 不重算金额、补造数据、新增或修改报告快照 |
| 分类建议 | 暂不自动接入 | 未来只能提供候选建议 | 自动确认分类、生成长期先例或规则 |
| 订单／灵光／Markdown 解析 | 保持确定性解析 | 无需为“智能化”强行改用模型 | 用模型猜测代替完整性校验 |

金额、分类规则、退款分配、核账、重复判断、游标、覆盖缺口、周期封存和调度恢复始终由确定性服务负责。真实视觉模型失败会记录受控失败，**不会回退 mock 并伪装识别成功**。

### 6.2 只配置一个 YAML

复制公开模板到已被 Git 忽略的私有目录：

```bash
cp llm.example.yaml local-private/llm.yaml
chmod 600 local-private/llm.yaml
export BOOKKEEPER_LLM_API_KEY='你的真实Key'
```

编辑 `local-private/llm.yaml`，至少设置：

```yaml
version: 1
enabled: true
provider: openai_compatible
base_url: "https://your-provider.example/v1"
api_key: "${BOOKKEEPER_LLM_API_KEY}"
models:
  text: "你的文本模型名"
  vision: "你的视觉模型名"
features:
  vision: true
  agent: true
  interaction: true
  report: true
request:
  timeout_seconds: 45
  max_response_bytes: 1048576
  max_output_tokens: 2048
agent_max_steps: 8
```

`api_key` 也可以直接写在私有 YAML 中，但环境变量引用更容易避免误提交。为了兼容不同供应商，本仓库不擅自固定某家的 endpoint 或模型名，因此除了 Key，还需填写该供应商的 `base_url` 和模型名。接口须兼容 `POST <base_url>/chat/completions`；视觉功能还须支持 `image_url` 的 PNG data URL 和纯 JSON 文本输出。远程地址只允许 HTTPS，HTTP 仅限本机回环地址。

也可通过 `BOOKKEEPER_LLM_CONFIG` 或命令的 `--llm-config` 指定其他私有配置路径。重复 YAML 键、未知字段、非回环 HTTP、URL userinfo 和非法超时／响应上限会安全失败，错误不会回显 Key。

只检查配置、不访问网络：

```bash
PYTHONPATH=src python -m bookkeeper.cli.main llm preflight
```

输出只包含 `api_key_configured` 和各功能 `configuration_ready` 状态；`online_verified` 固定为 `false`，因为预检不发请求，不能把“字段已填写”冒充“供应商在线调用成功”。

### 6.3 五类模型使用入口

以下 5 类入口职责不同，尤其不要把只读解读、通用工具规划与写反馈会话混为一谈。

**1）视觉候选：`vision ingest` / `vision retry`**

`--extractor auto` 是默认值：配置启用视觉功能就用模型，否则沿用 mock；强制 `--extractor llm` 时配置不完整会直接失败。

```bash
PYTHONPATH=src python -m bookkeeper.cli.main vision ingest payment.png \
  --db local-private/vision.db \
  --evidence-root local-private/vision-evidence \
  --source-id personal-alipay --platform alipay --account-id my-account \
  --storage-period 2026-12 --profile personal --extractor auto
```

识别结果只是 `VisualCandidate`。仍须检查候选，并沿用 `vision promote ... --confirm-personal-consumption` 或 `supplement-event` 的显式提交路径；金额置信度、必填字段、重复与分类门禁不变。

`vision retry` 严格沿用 M6 门禁，**不是换模型或失败后原样再调一次的捷径**：

- 相同终态输入指纹直接报 `same_input_rejected`，且不调用提取器；
- 第 1 次终态后，新 manifest 与上一次相比必须在 `crop` / `rotation` / `preprocess` 等实质视觉输入上真实变化，否则报 `material_input_unchanged`；仅切换提取器（mock→LLM 或 LLM→mock）、模型名或 `prompt_version` 不算实质变化；
- 最多 2 条尝试记录（`failed` 失败终态同样占次数），第 3 次报 `attempt_limit_reached`；
- `--input-manifest` 接收 **JSON 文件路径**，不是内联 JSON 字符串；LLM 提取器本身不读取 `local_candidate`，不要靠乱改 `local_candidate` 试图绕过门禁；
- 网络／HTTP／输出合同失败后不会自动回退 mock；running 崩溃接管应走服务层 `recover_visual_attempt` 的租约与 token CAS 恢复语义（当前 CLI 没有对应子命令），不要用 `retry` 重复消费相同输入。

合法的 `retry-manifest.json` 内容（`contrast` 范围 `(0, 10]`，`grayscale` 为布尔值，`brightness` 同样在 `(0, 10]`；若改用 `crop`，坐标必须在原图边界内）：

```json
{"preprocess": {"contrast": 1.2}}
```

第 1 次尝试终态后，可用上面保存好的 JSON 文件执行（把 `ASSET_ID` 换成实际资产 ID，三个路径换成你的本地路径）：

```bash
PYTHONPATH=src python -m bookkeeper.cli.main vision retry ASSET_ID \
  --db vision.db \
  --evidence-root vision-evidence \
  --extractor llm \
  --llm-config llm.yaml \
  --input-manifest retry-manifest.json
```

**2）通用工具规划：`agent ask`**

默认只暴露 5 个只读工具 `pack_preview`、`batch_status`、`event_show`、`issues_list`、`coverage_status`（工具调用仍按现有机制写 `agent_tool` 审计）：

```bash
PYTHONPATH=src python -m bookkeeper.cli.main agent ask \
  "查看当前开放问题和覆盖缺口" --db local-private/bookkeeper.db --profile personal
```

只有用户明确附加 `--allow-write`，规划器才**额外**暴露且只额外暴露 `batch_run_or_resume`、`pack_deliver` 两个写工具；每次执行前都会在终端展示规范化参数预览（过长截断并提示）与风险说明，要求 `typer.confirm`（默认否）确认。未确认、非交互 EOF 或中断均拒绝执行并返回 `aborted_write_denied`。任何情况下都不向模型开放 `feedback_submit`：自然语言反馈请使用下面的 `issues chat`，或使用显式确定性命令 `issues feedback`。若模型配置未启用或缺失，`agent ask` 在连接／迁移 `--db` 前预检失败（退出码 2，不创建或迁移该数据库文件）。

**3）本地自然语言反馈会话：`issues chat`**

```bash
PYTHONPATH=src python -m bookkeeper.cli.main issues chat \
  --batch-key weekly-2026-W52 --profile course \
  --db local-private/bookkeeper.db --llm-config local-private/llm.yaml
```

只有当前数据库状态为 `pending`、本批存在 `deliver_issue` 投递审计且属于 5 个可答问题类型（映射到 3 个主答案字段）的问题进入 LLM 候选。`open` 项仅作“待投递／待后续投递处理”只读提示；不支持文字直答的 `pending` 项在“本命令不直接接收文字答案”区展示。若无可文字回答项，完成只读展示后直接以 `stopped_reason="no_open_questions"`、`rounds_used=0` 结束，不读输入、不调模型。

只有用户确认并经提交前复检后才调用 `submit_feedback`：内核可能保存本笔／场景先例（只经 `_save_precedent`，不写规则注册表）、对未触及的本批 `pending` 项记无进展、触发兜底与批次恢复。确认前无进展警告覆盖**所有将被内核标记的本批 pending 项**，包括 `link_ambiguous` 等不支持文字直答的问题（这些项只提示计数、不接收其文字答案）。若 `submit_feedback` 抛出 `ValueError`，会话按本次 `feedback_batch_id` 的守卫审计对账，区分“首条前未写入”“部分已应用（未关闭）”与“内容已关闭但批次恢复未完成”，不会笼统说“全部拒绝／未写入”。

**4）互动包只读解读与 5）报告解读：`issues explain` / `reports explain`**

这两个命令只生成派生文字，不修改业务状态、问题计数或报告快照，并使用只读数据库连接：

```bash
PYTHONPATH=src python -m bookkeeper.cli.main issues explain \
  --batch-key weekly-2026-W52 --db local-private/bookkeeper.db --profile personal

PYTHONPATH=src python -m bookkeeper.cli.main reports explain \
  --kind monthly --period 2026-12 --db local-private/bookkeeper.db --profile personal
```

### 6.4 隐私与验证边界

启用云端模型后，上传内容会离开本机：截图功能发送处理后的图片；`agent ask` 发送用户请求、工具 Schema 和后续工具结果；`issues chat` 发送当前可答候选摘要、当前配置类目选项和用户当轮原话；`issues explain`／`reports explain` 发送对应互动包／报告 JSON。API Key 仅用于请求头，不进入提示词、状态输出或受控错误。使用前应确认供应商的数据保留策略，敏感数据可改用支持兼容接口的本机模型服务。

`tests/test_llm_config_client.py`、`test_llm_vision.py`、`test_llm_agent_narrative.py`、`test_llm_cli.py` 和 `test_feedback_chat.py` 使用合成密钥、假 client 或模拟 transport 离线验证配置、脱敏、超时／响应上限、候选合同、工具与写确认权限、反馈预检／对账和无 mock 回退。**M9 大模型接入与 `issues chat` 的本地离线独立审查已于 2026-12-31 完成第 3 轮定向复验并结论为“通过（仅限本地离线代码里程碑范围）”**：三轮共发现的 P1 R-01、P2 R-02～R-06／R2-01、P3 R-07 组与 R2-02 全部 `fixed_verified`。随后针对真实视觉模型温度限制的最小解冻改动也通过了全新上下文独立审查子代理离线复核（P0／P1／P2＝0），最新全量离线回归为 **`1070 passed`**。

**2026-12-31 真实模型小样本在线验证（合成数据＋一次性私有数据库）已完成**：文本模型 `deepseek-chat`（上游根地址 `https://api.deepseek.com`）与视觉模型 `kimi-for-coding`（上游根地址 `https://api.kimi.com/coding/v1`）经本机回环计数代理转发实测。因 `kimi-for-coding` 明确拒绝 `temperature=0`（HTTP 400：`only 1 is allowed for this model`），经用户明确授权走最小解冻流程：`vision` 请求发送 `temperature=1`，agent／interaction／report 文本请求仍发送 `temperature=0`。五类模型入口均完成真实验证：S0 默认离线闭环（0 调用）、`agent ask` 默认只读规划与 `--allow-write` 写确认拒绝／确认执行、`vision ingest --extractor llm` 真实候选与 `vision promote` 门禁后续链路、`issues explain` 只读派生解读、`issues chat` 部分回答警告后 `n` 取消零写入与两轮全答后 `y` 确认恢复批次、无关闲聊空答案不写库、`reports explain` 月报派生文字与快照哈希不变。在线全流程结论为 **PASS**（图面 6 个目标字段在正式 S2 中全部吻合；样本量小，不代表统计准确率）。

请求经本机回环代理只是为了跨进程硬限流与计数，临时 YAML 的 `base_url` 写 `127.0.0.1`，生产代码的 `base_url` 仍按所配置的 OpenAI 兼容端点拼接 `/chat/completions`。全测试过程代理实测真实转发上游请求 **21 次**（其中模型名为 `kimi-for-coding` 的请求 **4 次**，包含 2 次预检/探针失败请求与 2 次成功真实视觉提取），守住 40／6 硬上限；未获取精确 token 计费值，费用记为未知（预算以次数硬上限兜底）。`llm preflight` 输出的 `online_verified` 字段在代码里仍有意固定为 `false`（仅表示预检不发请求），在线验证事实以上述实测与验证记录为准；详细本地验证记录未纳入公开包，验证范围与边界见报告第 3 章。

## 7. 报告编译

报告主文件为 `Agent-Final-Report/main.tex`。在 Overleaf 选择 **XeLaTeX** 编译器、**BibTeX** 参考文献工具，使用完整 TeX Live 环境。本地编译命令：

```bash
cd Agent-Final-Report
xelatex -interaction=nonstopmode main.tex
bibtex main
xelatex -interaction=nonstopmode main.tex
xelatex -interaction=nonstopmode main.tex
```

正文至第 4 章末须不超过 16 页，参考文献另起页。公开源稿保留姓名、学号、学习中心和 Overleaf 链接占位；含最终个人信息的 PDF 只向教师提交。
