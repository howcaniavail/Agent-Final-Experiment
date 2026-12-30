"""M7 真实窄区间一次性验证运行器。

只打印脱敏元数据；原始响应、账户字段和账单正文只写 local-private。
不连接正式数据库、游标或账本，不执行 Git。灵光重复运行使用同一
local_uuid，由 sidecar 恢复原 query_id，绝不因取答失败重新 ask。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path

from bookkeeper.adapters.base import CaptureRequest, QueryReference
from bookkeeper.adapters.lingguang_cli import LingguangCliPaymentAdapter
from bookkeeper.adapters.taobao_webbridge import (
    TaobaoWebBridgeAdapter,
    WebBridgeHttpTransport,
)
from bookkeeper.services.parsers import lingguang_payment, taobao_order
from bookkeeper.services.structuring import _integrity_problems


def _request(args: argparse.Namespace, source_id: str) -> CaptureRequest:
    account_alias = f"authorized-{source_id}-session"
    request_hash = hashlib.sha256(
        f"{source_id}|{account_alias}|{args.range_start}|{args.range_end}".encode()
    ).hexdigest()
    return CaptureRequest(
        source_id=source_id,
        account_id=account_alias,
        batch_key=f"m7-real-validation-{args.range_start}-{args.range_end}",
        range_start=args.range_start,
        range_end=args.range_end,
        local_uuid=args.run_id,
        request_hash=request_hash,
        overlap_policy={"days": 0},
    )


def _private_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    path.write_bytes(data)
    os.chmod(path, 0o600)


def _error_summary(exc: Exception) -> dict:
    # 当前适配器异常均为稳定错误码；仍限制长度，且绝不附原始响应。
    return {
        "outcome": "failed",
        "error_type": type(exc).__name__,
        "error": str(exc)[:160],
    }


def _finish(args: argparse.Namespace, source: str, summary: dict) -> None:
    summary.update({
        "source": source,
        "requested_range": [args.range_start, args.range_end],
        "run_id": args.run_id,
        "formal_database_connected": False,
        "raw_payload_printed": False,
    })
    encoded = json.dumps(summary, ensure_ascii=False, sort_keys=True).encode("utf-8")
    _private_write(args.private_root / source / args.run_id / "summary.json", encoded)
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))


def run_taobao(args: argparse.Namespace) -> None:
    request = _request(args, "taobao")
    private_dir = args.private_root / "taobao" / args.run_id
    transport = WebBridgeHttpTransport(
        session="m7-real-validation",
        group_title="支出智能体真实验证",
    )
    adapter = TaobaoWebBridgeAdapter(
        transport=transport,
        private_dir=private_dir,
        max_pages=args.max_pages,
        time_budget_seconds=args.time_budget,
    )
    try:
        raw = adapter.capture(request)
        raw_path = private_dir / "capture.json"
        _private_write(raw_path, raw.raw_bytes)
        parsed = taobao_order.parse(
            raw.raw_bytes, platform="taobao", account=request.account_id)
        problems = _integrity_problems(
            parsed, range_start=args.range_start, range_end=args.range_end,
            source_type="order")
        payload = json.loads(raw.raw_bytes)
        summary = {
            "outcome": "captured" if not problems else "integrity_failed",
            "integrity_problems": problems,
            "observation_count": len(parsed.observations),
            "declared_count": parsed.declared_count,
            "empty_declared": parsed.empty_declared,
            "page_count": len(payload.get("coverage", {}).get("pages", [])),
            "raw_sha256": hashlib.sha256(raw.raw_bytes).hexdigest(),
            "private_capture_saved": raw_path.is_file(),
        }
    except Exception as exc:
        summary = _error_summary(exc)
    _finish(args, "taobao", summary)


def run_lingguang(args: argparse.Namespace) -> None:
    request = _request(args, "alipay_lingguang")
    private_dir = args.private_root / "lingguang" / args.run_id
    adapter = LingguangCliPaymentAdapter(
        sidecar_dir=private_dir / "sidecar",
        cli_path=str(args.lingguang_cli),
        process_timeout_seconds=args.time_budget,
        get_answer_wait_seconds=45,
    )
    reused = adapter.recover_by_local_uuid(request.local_uuid) is not None
    try:
        receipt = adapter.submit(request)
        raw = adapter.get_answer(QueryReference(
            local_uuid=request.local_uuid, query_id=receipt.query_id))
        raw_path = private_dir / "capture.json"
        _private_write(raw_path, raw.raw_bytes)
        parsed = lingguang_payment.parse(
            raw.raw_bytes, platform="alipay_lingguang",
            account=request.account_id)
        problems = _integrity_problems(
            parsed, range_start=args.range_start, range_end=args.range_end,
            source_type="payment")
        summary = {
            "outcome": "captured" if not problems else "integrity_failed",
            "integrity_problems": problems,
            "observation_count": len(parsed.observations),
            "declared_count": parsed.declared_count,
            "empty_declared": parsed.empty_declared,
            "count_total_reconciled": not any(
                p in {"count_mismatch", "total_mismatch"} for p in problems),
            "existing_query_reused": reused,
            "query_id_persisted": True,
            "raw_sha256": hashlib.sha256(raw.raw_bytes).hexdigest(),
            "private_capture_saved": raw_path.is_file(),
        }
    except Exception as exc:
        summary = _error_summary(exc)
        summary["existing_query_reused"] = reused
        summary["query_id_persisted"] = (
            adapter.recover_by_local_uuid(request.local_uuid) is not None)
    _finish(args, "lingguang", summary)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", choices=["taobao", "lingguang"])
    parser.add_argument("--range-start", required=True)
    parser.add_argument("--range-end", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--private-root", type=Path,
                        default=Path("local-private/validation"))
    parser.add_argument("--max-pages", type=int, default=5)
    parser.add_argument("--time-budget", type=float, default=120.0)
    parser.add_argument("--lingguang-cli", type=Path,
                        default=Path("local-private/runtime/lingguang-venv/bin/lingguang"))
    args = parser.parse_args()
    args.private_root.mkdir(parents=True, exist_ok=True)
    os.chmod(args.private_root, 0o700)
    if args.source == "taobao":
        run_taobao(args)
    else:
        run_lingguang(args)


if __name__ == "__main__":
    main()
