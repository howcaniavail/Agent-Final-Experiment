"""来源装配（M7 离线共享集成）：显式配置 → RunContext。

安全与边界：
- 支持 `lingguang_cli`、`taobao_webbridge`、`mock_lingguang`、`mock_taobao` 四种 kind；
- 构建适配器/transport 不执行外部 CLI、不发 HTTP、不读取 Cookie 文件；
- 拒绝任何秘密字段/值（含 scenario 与 scenario_path 外部文件内容），ValueError
  只包含字段路径与稳定原因，不回显秘密值或原始非法值；
- 纯校验（类型/范围/秘密/重复/回环 URL/项目边界）在创建目录与适配器之前完成，
  与 `normalize_sources_pure`（preflight 路径）共用同一校验函数；
- 真实 kind 的 `runtime_dir` 必须在项目根之外，或位于已 gitignore 的
  `<项目根>/local-private/` 内；真实来源目录以 0700 创建；
- `adapter_overrides` 约定键为 `source_id`（字符串）。
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from bookkeeper.adapters.lingguang_cli import (
    DEFAULT_GET_ANSWER_WAIT_SECONDS,
    DEFAULT_PROCESS_TIMEOUT_SECONDS,
    LingguangCliPaymentAdapter,
)
from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.adapters.taobao_webbridge import (
    DEFAULT_SESSION,
    WEBBRIDGE_COMMAND_URL,
    TaobaoWebBridgeAdapter,
    WebBridgeHttpTransport,
)
from bookkeeper.config import PROJECT_ROOT as _CONFIG_PROJECT_ROOT
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.parsers import (
    lingguang_payment,
    mock_lingguang_payment,
    mock_taobao_order,
    taobao_order,
)
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    register_parser,
)

# 模块级别名（测试可用 monkeypatch 替换 PROJECT_ROOT 做纯临时目录验证）
PROJECT_ROOT = _CONFIG_PROJECT_ROOT

SUPPORTED_KINDS = frozenset({
    "lingguang_cli", "taobao_webbridge", "mock_lingguang", "mock_taobao",
})
REAL_KINDS = frozenset({"lingguang_cli", "taobao_webbridge"})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})

# 非变异内置解析器版本映射：(source_type, parser_version) → 模块
BUILTIN_PARSER_MODULES = {
    (lingguang_payment.SOURCE_TYPE, lingguang_payment.PARSER_VERSION): lingguang_payment,
    (taobao_order.SOURCE_TYPE, taobao_order.PARSER_VERSION): taobao_order,
    (mock_lingguang_payment.SOURCE_TYPE, mock_lingguang_payment.PARSER_VERSION): mock_lingguang_payment,
    (mock_taobao_order.SOURCE_TYPE, mock_taobao_order.PARSER_VERSION): mock_taobao_order,
}
_BUILTIN_VERSIONS = frozenset(pv for (_st, pv) in BUILTIN_PARSER_MODULES)

_SECRET_KEY_PARTS = (
    "cookie", "authorization", "password", "secret", "token", "api_key",
)
_SECRET_VALUE_PARTS = ("cookie:", "set-cookie:")
_SAFE_SOURCE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def check_secret_free(value: Any, path: str = "config") -> None:
    """递归拒绝秘密字段名/秘密值；异常只含字段路径不含秘密值。"""
    if isinstance(value, dict):
        for key, sub in value.items():
            key_str = str(key)
            key_l = key_str.lower()
            child_path = f"{path}.{key_str}" if path else key_str
            if any(part in key_l for part in _SECRET_KEY_PARTS):
                raise ValueError(f"配置字段含禁止的秘密键: {child_path}")
            check_secret_free(sub, child_path)
    elif isinstance(value, (list, tuple)):
        for idx, sub in enumerate(value):
            check_secret_free(sub, f"{path}[{idx}]")
    elif isinstance(value, str):
        val_l = value.lower()
        if any(part in val_l for part in _SECRET_VALUE_PARTS):
            raise ValueError(f"配置字段含禁止的秘密值: {path}")


def ensure_real_parser_registered(source_type: str, parser_version: str) -> None:
    """幂等补缺注册内置解析器（default=False，绝不改变 mock 默认解析器）。"""
    if (source_type, parser_version) in PARSER_REGISTRY:
        return
    mod = BUILTIN_PARSER_MODULES.get((source_type, parser_version))
    if mod is not None:
        register_parser(source_type, parser_version, mod.parse, default=False)


def is_parser_available(source_type: str, parser_version: str) -> bool:
    """非变异判断解析器可用性：内置版本即使被测试 pop 也视为可用，不改 dict。"""
    return ((source_type, parser_version) in PARSER_REGISTRY
            or (source_type, parser_version) in BUILTIN_PARSER_MODULES)


def _is_loopback_url(base_url: Any) -> bool:
    if not isinstance(base_url, str) or not base_url:
        return False
    try:
        parsed = urlparse(base_url)
        port = parsed.port  # :abc / :99999 会抛 ValueError
    except ValueError:
        return False
    if parsed.scheme != "http":
        return False
    if parsed.hostname not in LOOPBACK_HOSTS:
        return False
    if (parsed.username is not None or parsed.password is not None
            or "@" in parsed.netloc):
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def check_cli_path_available(cli_path: str) -> bool:
    """纯本地只读检查 CLI 路径/命令是否存在（绝不执行子进程）。"""
    if not isinstance(cli_path, str) or not cli_path.strip():
        return False
    if os.path.isabs(cli_path) or os.sep in cli_path or (
            os.altsep and os.altsep in cli_path):
        return Path(cli_path).expanduser().is_file()
    return shutil.which(cli_path) is not None


def _type_err(label_field: str) -> ValueError:
    return ValueError(f"{label_field}: 类型或取值不合法")


def _check_optional_str(item: dict, field: str, label: str) -> None:
    if field in item and item[field] is not None:
        v = item[field]
        if not isinstance(v, str) or not v.strip():
            raise _type_err(f"{label}.{field}")


def _check_number(val: Any, label_field: str, *, integer: bool,
                  min_value: float, strictly_positive: bool = False) -> None:
    if integer:
        ok = type(val) is int
    else:
        ok = isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)
    if not ok:
        raise _type_err(label_field)
    if strictly_positive:
        if not val > min_value:
            raise _type_err(label_field)
    elif val < min_value:
        raise _type_err(label_field)


def _require_str(item: dict, field: str, label: str) -> str:
    val = item.get(field)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{label}.{field}: 必须为非空字符串")
    return val


def _validate_coverage_date(value: str, label: str) -> None:
    from datetime import date
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError(f"{label}.coverage_start: 必须为 YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label}.coverage_start: 非法日期") from None


def _load_and_validate_scenario(item: dict, *, config_dir: Path, label: str) -> dict:
    """在纯校验阶段加载 scenario_path 或内联 scenario，检查 dict 与秘密字段。"""
    if "scenario_path" in item and item["scenario_path"] is not None:
        rel = item["scenario_path"]
        if not isinstance(rel, str) or not rel.strip():
            raise _type_err(f"{label}.scenario_path")
        p = Path(rel)
        if not p.is_absolute():
            p = (config_dir / p).resolve()
        try:
            scenario = yaml.safe_load(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            raise ValueError(f"{label}.scenario_path: 无法读取或解析 scenario 文件") from None
    else:
        scenario = item.get("scenario")
        if scenario is None:
            scenario = {}
    if not isinstance(scenario, dict):
        raise ValueError(f"{label}.scenario: scenario 必须为对象")
    check_secret_free(scenario, path=f"{label}.scenario")
    return scenario


def normalize_source_item(item: dict, *, index: int,
                          config_dir: Path,
                          runtime_dir: Path) -> dict:
    """纯函数式字段校验与归一化：不建目录、不建适配器、不发请求。

    所有类型/数值/秘密错误只输出字段路径，不回显原始值。
    """
    label = f"sources[{index}]"
    if not isinstance(item, dict):
        raise ValueError(f"{label}: 来源配置必须为 JSON 对象")
    kind = item.get("kind")
    if kind not in SUPPORTED_KINDS:
        raise ValueError(f"{label}.kind: 不支持的来源 kind")

    account_id = _require_str(item, "account_id", label)
    coverage_start = _require_str(item, "coverage_start", label)
    _validate_coverage_date(coverage_start, label)

    if "source_id" in item and item["source_id"] is not None:
        source_id = item["source_id"]
    elif kind == "lingguang_cli":
        source_id = "alipay_lingguang"
    elif kind == "taobao_webbridge":
        source_id = "taobao"
    else:
        source_id = kind
    if (not isinstance(source_id, str) or not source_id
            or "/" in source_id or "\\" in source_id
            or not _SAFE_SOURCE_ID.match(source_id)):
        raise ValueError(f"{label}.source_id: 非空且不含路径分隔符或非法字符")

    _check_optional_str(item, "parser_version", label)

    order_account_scope = None
    if item.get("order_account_scope") is not None:
        raw_scope = item["order_account_scope"]
        if not isinstance(raw_scope, list):
            raise _type_err(f"{label}.order_account_scope")
        scope: list[tuple[str, str]] = []
        for j, pair in enumerate(raw_scope):
            if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                    or not all(isinstance(x, str) and x.strip() for x in pair)):
                raise _type_err(f"{label}.order_account_scope[{j}]")
            scope.append((pair[0], pair[1]))
        order_account_scope = scope

    spec: dict[str, Any] = {
        "_label": label,
        "kind": kind,
        "source_id": source_id,
        "account_id": account_id,
        "coverage_start": coverage_start,
        "order_account_scope": order_account_scope,
        "raw": item,
    }

    if kind == "lingguang_cli":
        if "source_type" in item and item["source_type"] != "payment":
            raise ValueError(f"{label}.source_type: lingguang_cli 强制为 payment")
        pv = item.get("parser_version") or lingguang_payment.PARSER_VERSION
        if pv != lingguang_payment.PARSER_VERSION:
            raise ValueError(f"{label}.parser_version: 仅允许 {lingguang_payment.PARSER_VERSION}")
        overlap = item.get("overlap_days", 0)
        _check_number(overlap, f"{label}.overlap_days", integer=True,
                      min_value=0, strictly_positive=False)
        if overlap != 0:
            raise ValueError(f"{label}.overlap_days: lingguang_cli 仅允许 0")
        _check_optional_str(item, "sidecar_dir", label)
        _check_optional_str(item, "cli_path", label)
        sidecar = item.get("sidecar_dir") or str(runtime_dir / "lingguang-sidecar")
        cli_path = item.get("cli_path") or "lingguang"
        get_wait = item.get("get_answer_wait_seconds", DEFAULT_GET_ANSWER_WAIT_SECONDS)
        proc_timeout = item.get("process_timeout_seconds", DEFAULT_PROCESS_TIMEOUT_SECONDS)
        _check_number(get_wait, f"{label}.get_answer_wait_seconds", integer=True,
                      min_value=0, strictly_positive=True)
        _check_number(proc_timeout, f"{label}.process_timeout_seconds",
                      integer=False, min_value=0, strictly_positive=True)
        spec.update({
            "source_type": "payment",
            "parser_version": pv,
            "overlap_days": 0,
            "sidecar_dir": sidecar,
            "cli_path": cli_path,
            "get_answer_wait_seconds": get_wait,
            "process_timeout_seconds": proc_timeout,
        })
        return spec

    if kind == "taobao_webbridge":
        if "source_type" in item and item["source_type"] != "order":
            raise ValueError(f"{label}.source_type: taobao_webbridge 强制为 order")
        pv = item.get("parser_version") or taobao_order.PARSER_VERSION
        if pv != taobao_order.PARSER_VERSION:
            raise ValueError(f"{label}.parser_version: 仅允许 {taobao_order.PARSER_VERSION}")
        _check_optional_str(item, "base_url", label)
        _check_optional_str(item, "session", label)
        _check_optional_str(item, "private_dir", label)
        base_url = item.get("base_url") or WEBBRIDGE_COMMAND_URL
        if not _is_loopback_url(base_url):
            raise ValueError(f"{label}.base_url: 仅允许本机回环 http 地址且无 userinfo/非法端口")
        private_dir = item.get("private_dir") or str(runtime_dir / "taobao-private")
        max_pages = item.get("max_pages", 50)
        time_budget = item.get("time_budget_seconds", 120.0)
        _check_number(max_pages, f"{label}.max_pages", integer=True,
                      min_value=0, strictly_positive=True)
        _check_number(time_budget, f"{label}.time_budget_seconds", integer=False,
                      min_value=0, strictly_positive=True)
        overlap = item.get("overlap_days", 1)
        _check_number(overlap, f"{label}.overlap_days", integer=True, min_value=0)
        spec.update({
            "source_type": "order",
            "parser_version": pv,
            "overlap_days": overlap,
            "base_url": base_url,
            "session": item.get("session") or DEFAULT_SESSION,
            "private_dir": private_dir,
            "max_pages": max_pages,
            "time_budget_seconds": time_budget,
        })
        return spec

    # mock_taobao / mock_lingguang
    expected_st = "order" if kind == "mock_taobao" else "payment"
    if "source_type" in item and item["source_type"] != expected_st:
        raise ValueError(f"{label}.source_type: {kind} 必须为 {expected_st}")
    default_pv = (mock_taobao_order.PARSER_VERSION if kind == "mock_taobao"
                  else mock_lingguang_payment.PARSER_VERSION)
    pv = item.get("parser_version") or default_pv
    if pv in _BUILTIN_VERSIONS and (expected_st, pv) not in BUILTIN_PARSER_MODULES:
        raise ValueError(f"{label}.parser_version: 类型或取值不合法")
    if not is_parser_available(expected_st, pv):
        raise ValueError(f"{label}.parser_version: 未注册或类型不匹配")
    overlap = item.get("overlap_days", 1)
    _check_number(overlap, f"{label}.overlap_days", integer=True, min_value=0)
    scenario = _load_and_validate_scenario(item, config_dir=config_dir, label=label)
    spec.update({
        "source_type": expected_st,
        "parser_version": pv,
        "overlap_days": overlap,
        "scenario": scenario,
    })
    return spec


def _load_raw_config(config: Any, config_dir: Path | None) -> tuple[list, Path, dict]:
    top_dict: dict = {}
    if isinstance(config, (str, Path)):
        p = Path(config).expanduser()
        resolved_dir = Path(config_dir) if config_dir is not None else p.resolve().parent
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError(f"sources_config: 无法读取或解析 JSON 配置文件 {p.name}") from None
    else:
        data = config
        resolved_dir = Path(config_dir) if config_dir is not None else Path.cwd()
    check_secret_free(data)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        top_dict = data
        items = data.get("sources")
        if not isinstance(items, list):
            raise ValueError("sources: 顶层配置必须为 {'sources': [...]} 对象或列表")
    else:
        raise ValueError("sources_config: 必须为 JSON 文件路径、dict 或 list")
    return items, resolved_dir.resolve(), top_dict


def _validate_spec_list(specs: list[dict]) -> None:
    """装配与 preflight 共用的列表级纯校验（重复、mock parser 类型）。"""
    pairs = [(s["source_id"], s["account_id"]) for s in specs]
    if len(pairs) != len(set(pairs)):
        raise ValueError("sources: 同一配置内 (source_id, account_id) 不得重复")
    for s in specs:
        if s["kind"].startswith("mock_"):
            key = (s["source_type"], s["parser_version"])
            if not is_parser_available(*key):
                raise ValueError(f"{s['_label']}.parser_version: 未注册或类型不匹配")


def _check_runtime_containment(rt_path: Path, has_real: bool) -> None:
    if not has_real:
        return
    proj = Path(PROJECT_ROOT).resolve()
    lp = (proj / "local-private").resolve()
    inside_proj = rt_path == proj or proj in rt_path.parents
    inside_lp = rt_path == lp or lp in rt_path.parents
    if inside_proj and not inside_lp:
        raise ValueError("runtime_dir: 真实来源目录不得位于项目根内（local-private/ 除外）")


def normalize_sources_pure(config: Any, *, runtime_dir: str | Path | None = None,
                           config_dir: str | Path | None = None) -> list[dict]:
    """纯只读归一化来源配置（不建目录、不建适配器），与 build_run_context 共用校验。"""
    raw_items, resolved_cfg_dir, _top = _load_raw_config(
        config, Path(config_dir) if config_dir is not None else None)
    rt_given = runtime_dir is not None
    rt_path = Path(runtime_dir).expanduser().resolve() if rt_given \
        else Path("/nonexistent-preflight-runtime")
    specs: list[dict] = []
    for i, item in enumerate(raw_items):
        spec = normalize_source_item(item, index=i, config_dir=resolved_cfg_dir,
                                     runtime_dir=rt_path)
        specs.append(spec)
    _validate_spec_list(specs)
    has_real = any(s["kind"] in REAL_KINDS for s in specs)
    if rt_given and has_real:
        _check_runtime_containment(rt_path, True)
    return specs


def _build_adapter_for_spec(spec: dict, *, config_dir: Path,
                            rt_path: Path) -> Any:
    item = spec["raw"]
    kind = spec["kind"]
    if kind == "lingguang_cli":
        return LingguangCliPaymentAdapter(
            sidecar_dir=spec["sidecar_dir"],
            cli_path=spec["cli_path"],
            process_timeout_seconds=spec["process_timeout_seconds"],
            get_answer_wait_seconds=spec["get_answer_wait_seconds"],
        )
    if kind == "taobao_webbridge":
        transport = WebBridgeHttpTransport(
            base_url=spec["base_url"], session=spec["session"])
        return TaobaoWebBridgeAdapter(
            transport=transport,
            private_dir=spec["private_dir"],
            max_pages=spec["max_pages"],
            time_budget_seconds=spec["time_budget_seconds"],
        )
    # mock kinds：scenario 已在纯校验阶段加载并检查秘密，此处只做内存构造
    if kind == "mock_taobao":
        return MockTaobaoAdapter(dict(spec["scenario"]))
    return MockLingguangAdapter(dict(spec["scenario"]))


def build_run_context(registry, config, *, runtime_dir: str | Path | None,
                      adapter_overrides: dict[str, Any] | None = None,
                      config_dir: str | Path | None = None) -> RunContext:
    """按显式配置构建 RunContext（先纯校验后建目录/适配器）。

    `adapter_overrides`：键为 `source_id`（字符串）的适配器覆盖字典，仅用于离线测试与受控注入。
    """
    if runtime_dir is None:
        raise ValueError("runtime_dir: 必须显式传入")
    raw_items, resolved_cfg_dir, top = _load_raw_config(
        config, Path(config_dir) if config_dir is not None else None)
    rt_path = Path(runtime_dir).expanduser().resolve()

    specs = []
    for i, item in enumerate(raw_items):
        specs.append(normalize_source_item(item, index=i,
                                           config_dir=resolved_cfg_dir,
                                           runtime_dir=rt_path))
    _validate_spec_list(specs)

    overrides = adapter_overrides or {}
    sids = [s["source_id"] for s in specs]
    if overrides and len(sids) != len(set(sids)):
        raise ValueError("adapter_overrides: source_id 重复时无法唯一注入")

    has_real = any(s["kind"] in REAL_KINDS for s in specs)
    _check_runtime_containment(rt_path, has_real)

    rt_path.mkdir(parents=True, exist_ok=True)
    if has_real:
        os.chmod(rt_path, 0o700)

    # 内置解析器幂等补缺（default=False，保持 mock 默认）
    for spec in specs:
        ensure_real_parser_registered(spec["source_type"], spec["parser_version"])

    sources: list[SourceConfig] = []
    for spec in specs:
        sid = spec["source_id"]
        if sid in overrides:
            adapter = overrides[sid]
        else:
            adapter = _build_adapter_for_spec(spec, config_dir=resolved_cfg_dir,
                                              rt_path=rt_path)
        sources.append(SourceConfig(
            source_id=sid,
            account_id=spec["account_id"],
            source_type=spec["source_type"],
            adapter=adapter,
            coverage_start=spec["coverage_start"],
            overlap_days=spec["overlap_days"],
            parser_version=spec["parser_version"],
            order_account_scope=spec["order_account_scope"],
        ))

    ev_raw = top.get("evidence_root")
    lk_raw = top.get("lock_dir")
    evidence_root = Path(ev_raw) if ev_raw else rt_path / "evidence"
    lock_dir = Path(lk_raw) if lk_raw else rt_path / "locks"
    if not evidence_root.is_absolute():
        evidence_root = (rt_path / evidence_root).resolve()
    if not lock_dir.is_absolute():
        lock_dir = (rt_path / lock_dir).resolve()

    return RunContext(
        registry=registry,
        evidence_store=EvidenceStore(evidence_root),
        lock_dir=lock_dir,
        sources=sources,
    )
