#!/usr/bin/env python3
"""灵光 MCP／CLI 真实只读飞线探针——本地预检与留痕（只读、无网络、零 ask）。

用途与边界：
- 仅检查本机是否具备已安装 lingguang CLI／MCP 入口、本地登录态载体
  （只 stat 权限与存在性，绝不读取或打印 Cookie／凭据内容）以及用户是否
  明确了测试账户别名与固定历史窄区间。
- 本脚本刻意不实现真实 `ask`／`get_answer` 网络调用，避免在未授权、未指定
  区间或状态不明时误发非幂等查询。
- 留痕 JSON 仅写入项目内 `local-private/probes/lingguang/`（目录 0700、
  文件 0600），不接入正式数据库、不修改任何账本、游标或共享代码。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import stat
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PRIVATE_DIR = PROJECT_ROOT / "local-private" / "probes" / "lingguang"
UPSTREAM_SOURCE_ID = "alipay_lingguang"


def _path_fact(path: Path) -> dict:
    """只取路径存在性、类型和权限位，绝不读取文件内容。"""
    fact = {"exists": path.exists()}
    if fact["exists"]:
        st = path.lstat()
        fact["is_file"] = stat.S_ISREG(st.st_mode)
        fact["mode_octal"] = oct(stat.S_IMODE(st.st_mode))
        fact["size_bytes"] = st.st_size
    return fact


def _collect_mcp_server_names(obj, out: list[str]) -> None:
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in ("mcpServers",) and isinstance(val, dict):
                out.extend(str(k) for k in val.keys())
            elif key == "mcp" and isinstance(val, dict):
                # opencode / 部分客户端风格：仅收集 key 名，不读 command/env
                out.extend(str(k) for k in val.keys())
            else:
                _collect_mcp_server_names(val, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_mcp_server_names(item, out)


def _mcp_config_facts(home: Path) -> list[dict]:
    candidates = [
        home / ".claude.json",
        home / ".claude" / "settings.json",
        home / ".dclaude" / ".mcp.json",
        home / ".dclaude" / "settings.json",
        home / ".workbuddy" / "settings.json",
        home / "Library" / "Application Support" / "Code" / "User" / "settings.json",
        home / "Library" / "Application Support" / "Code" / "User" / "mcp.json",
        home / "Library" / "Application Support" / "Trae CN" / "User" / "settings.json",
        home / "Library" / "Application Support" / "Trae CN" / "User" / "mcp.json",
    ]
    results = []
    for p in candidates:
        item = {"path": str(p).replace(str(home), "~", 1), "exists": p.exists()}
        if p.exists() and p.is_file() and p.stat().st_size < 5_000_000:
            names: list[str] = []
            try:
                data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
                _collect_mcp_server_names(data, names)
                item["mcp_server_names"] = sorted(set(names))
                item["has_lingguang_mcp"] = any(
                    "lingguang" in n.lower() or "灵光" in n for n in names
                )
            except (ValueError, OSError) as exc:
                item["parse_error"] = type(exc).__name__
        results.append(item)
    return results


def run_preflight(range_start: str | None, range_end: str | None,
                  account_alias: str | None) -> tuple[Path, dict]:
    home = Path.home()
    probe_local_uuid = str(uuid.uuid4())
    prepared_at = datetime.now(timezone.utc).isoformat()
    # 本地时间（Asia/Shanghai）便于与探针报告核对
    local_now = datetime.now().astimezone().isoformat()

    lg_bin = shutil.which("lingguang")
    uv_bin = shutil.which("uv")
    uv_tool_list = None
    if uv_bin:
        try:
            cp = subprocess.run(
                [uv_bin, "tool", "list"], capture_output=True, text=True,
                timeout=15, check=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
            uv_tool_list = {
                "returncode": cp.returncode,
                "stdout": cp.stdout.strip()[:1000],
                "lists_lingguang": any(
                    line.lower().startswith("lingguang ")
                    or line.strip().lower() == "lingguang"
                    for line in cp.stdout.splitlines()
                ),
            }
        except (subprocess.TimeoutExpired, OSError) as exc:
            uv_tool_list = {"error": type(exc).__name__}

    cred_file = home / ".config" / "lingguang" / "credentials.json"
    pending_file = home / ".cache" / "lingguang" / "pending.jsonl"
    creds_fact = _path_fact(cred_file)
    mcp_facts = _mcp_config_facts(home)

    entry_available = bool(lg_bin)
    auth_material_present = bool(
        creds_fact.get("exists") or os.environ.get("LG_COOKIE")
    )
    range_specified = bool(range_start and range_end)
    account_specified = bool(account_alias and account_alias.strip())

    missing = []
    if not entry_available:
        missing.append("lingguang_cli_binary_not_installed_or_not_on_path")
    mcp_registered = any(m.get("has_lingguang_mcp") for m in mcp_facts)
    if not mcp_registered:
        missing.append("lingguang_mcp_server_not_registered_in_checked_configs")
    if not auth_material_present:
        missing.append("local_credential_carrier_absent_login_validity_unverified")
    if not account_specified:
        missing.append("user_designated_payment_account_alias_missing")
    if not range_specified:
        missing.append("user_designated_fixed_historical_range_missing")
    missing.append("expected_result_for_fixed_range_not_provided")

    source_id = UPSTREAM_SOURCE_ID
    account_id_for_hash = account_alias or ""
    if range_specified:
        request_hash = hashlib.sha256(
            f"{source_id}|{account_id_for_hash}|{range_start}|{range_end}".encode()
        ).hexdigest()
    else:
        request_hash = None

    payload = {
        "schema": "lingguang-readonly-probe-preflight-v1",
        "probe_local_uuid": probe_local_uuid,
        "prepared_at_utc": prepared_at,
        "prepared_at_local": local_now,
        "source_id": source_id,
        "account_alias": account_alias if account_specified else None,
        "account_alias_status": "user_specified" if account_specified else "unspecified_not_invented",
        "range_start": range_start if range_specified else None,
        "range_end": range_end if range_specified else None,
        "range_status": "user_specified" if range_specified else "unspecified_not_invented",
        "request_hash": request_hash,
        "request_hash_formula": "sha256(source_id|account_id|range_start|range_end), same as services/query.py when inputs supplied; null otherwise",
        "batch_key": None,
        "database_connected": False,
        "entry": {
            "lingguang_which": lg_bin.replace(str(home), "~", 1) if lg_bin else None,
            "uv_which": uv_bin.replace(str(home), "~", 1) if uv_bin else None,
            "uv_tool_list": uv_tool_list,
            "local_bin_lingguang": _path_fact(home / ".local" / "bin" / "lingguang"),
            "local_bin_in_path": str(home / ".local" / "bin") in os.environ.get("PATH", "").split(os.pathsep),
            "lingguang_mcp_registered_in_checked_configs": mcp_registered,
            "mcp_configs_checked": mcp_facts,
            "note_current_kimi_session_tools": "no mcp__*lingguang* tool exposed to this agent session",
        },
        "auth_carrier_metadata_only_no_secret_read": {
            "lg_cookie_env_set": bool(os.environ.get("LG_COOKIE")),
            "credentials_json": creds_fact,
            "cache_dir": _path_fact(home / ".cache" / "lingguang"),
            "pending_jsonl_metadata_only": _path_fact(pending_file),
            "login_validity_verified_by_network_probe": False,
        },
        "preconditions": {
            "entry_available": entry_available,
            "auth_material_present": auth_material_present,
            "account_alias_specified": account_specified,
            "range_specified": range_specified,
            "expected_result_known": False,
        },
        "missing_items": missing,
        "decision": "STOP_BEFORE_REAL_CALL" if missing else "READY_FOR_MANUAL_AUTHORIZED_CALL",
        "real_call_counters": {
            "ask_count": 0,
            "get_answer_count": 0,
            "recover_call_count": 0,
        },
        "public_upstream_reference_only_not_executed": {
            "pypi_package": "lingguang",
            "pypi_version_observed": "1.0.0",
            "github_repo": "Tokisaki-Galaxy/lingguang-mcp",
            "console_script": "lingguang = lingguang.cli.main:app",
            "mcp_serve_command": "lingguang serve (stdio)",
            "mcp_tools_relevant": ["ask", "get_answer"],
        },
    }

    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PRIVATE_DIR, 0o700)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_path = PRIVATE_DIR / f"preflight_{stamp}_{probe_local_uuid[:8]}.json"
    raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
    finally:
        os.chmod(out_path, 0o600)
    return out_path, payload


def main() -> None:
    parser = argparse.ArgumentParser(description="灵光只读探针本地预检（无网络、零 ask）")
    parser.add_argument("--range-start", default=None, help="用户明确指定的左闭日期 YYYY-MM-DD")
    parser.add_argument("--range-end", default=None, help="用户明确指定的右开日期 YYYY-MM-DD")
    parser.add_argument("--account-alias", default=None, help="用户指定的账户别名（非账号/凭据）")
    args = parser.parse_args()
    out_path, payload = run_preflight(args.range_start, args.range_end, args.account_alias)
    digest = hashlib.sha256(out_path.read_bytes()).hexdigest()
    summary = {
        "private_evidence_path": str(out_path.relative_to(PROJECT_ROOT)),
        "private_evidence_sha256": digest,
        "decision": payload["decision"],
        "missing_items": payload["missing_items"],
        "real_call_counters": payload["real_call_counters"],
        "probe_local_uuid": payload["probe_local_uuid"],
        "request_hash": payload["request_hash"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
