# 周期性个人支出记账智能体

本地优先、可恢复、可审计的多源支出管理实验项目。确定性账务内核负责金额、事务、唯一约束、核账、分类、入账、退款和周期报告；适配器与受限解析器只提供候选观察。公开仓库默认使用合成样本和 mock 路径，不依赖真实账户、Cookie、浏览器会话或云端服务。

## 1. 公开内容范围

- `src/`：业务内核、SQLite 迁移、CLI、解析器与隔离适配器实现。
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

脚本不会生成覆盖文件。当前公开基线在本机验收环境下为 **878 项 pytest 通过**、32／32 个 YAML 文件通过、39 条规则与 190 个样本覆盖检查通过；其中 878 项包含 239 项淘宝／灵光离线适配与解析测试。这些数字代表离线测试，不代表真实平台长期双轨或云端部署验收。

## 5. 真实适配器的边界

- `taobao_webbridge.py` 与 `lingguang_cli.py` 是隔离实现；共享注册、CLI 真实来源装配和长期验收须以项目当前状态为准，不能由离线测试推断。
- 淘宝真实页面测试曾因筛选不可信而失败，因此适配器对任何区间外订单执行整批拒绝。
- 灵光只读适配器支持 `submit → get_answer` 两阶段协议、sidecar 原查询恢复和窄范围已解释警告；未经重新授权和私有环境配置，不应运行真实查询脚本。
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
