#!/usr/bin/env python3
"""规则—样本覆盖矩阵生成与复验脚本。

唯一数据源：rules/registry/*.yaml 的规则条目与 samples/**/*.yaml
中每个样本的 rule_ids 字段。矩阵文档由本脚本生成，禁止手工维护。

用法：
    python3 tools/generate_coverage_matrix.py           # 生成矩阵并复验（写文件）
    python3 tools/generate_coverage_matrix.py --check   # 只读复验：不写任何文件，
        # 覆盖缺口或既有矩阵与当前 rule_ids 不一致时退出码 1（回归验收入口）

输出：spec/coverage_matrix.md（公开契约生成物；仅无 --check 时写入）
"""
import glob
import sys
from collections import defaultdict
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
from yaml_strict_check import StrictLoader  # noqa: E402

OUT = ROOT / "spec" / "coverage_matrix.md"

CHECKLIST = [
    ("同商户、同时间、同金额的两笔真实消费", ["IDENTITY-001"]),
    ("完全重复图片与近似图片", ["IDENTITY-002"]),
    ("重叠订单与格式变化后的同一支付响应", ["IDENTITY-003", "IDENTITY-006"]),
    ("订单 100 元、支付 98 元", ["IDENTITY-004"]),
    ("普通 0 元订单与猫超卡/购物金 0 元订单", ["DUAL-002"]),
    ("无先例商户、先例冲突、用户无关回答、多次无进展",
     ["CLASS-INT-001", "CLASS-INT-002", "STATE-001", "STATE-002"]),
    ("同月全额/部分/多次退款", ["REFUND-001", "REFUND-002"]),
    ("跨月和跨年退款", ["REFUND-003", "REFUND-004"]),
    ("月结宽限期跨一次周记账", ["STATE-005"]),
    ("年初例外、年末确认入账/暂估/无法量化", ["ANNUAL-001", "ANNUAL-002", "ANNUAL-003"]),
    ("空区间、查询失败、明细截断、笔数或合计不一致", ["EXT-001", "EXT-002"]),
    ("dispatched_unknown、submission_unknown、Cookie 失效",
     ["EXT-003", "EXT-004", "EXT-005"]),
    ("Cron 重复、周月同日、手动重放与自动批次重合",
     ["CONC-001", "CONC-002", "CONC-003"]),
    ("Markdown 正常表格、非标准文本、重复月报和错误行",
     ["MD-001", "MD-002", "MD-003", "MD-004"]),
]


def load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.load(fh, Loader=StrictLoader)


def build() -> tuple[str, list[str], int, int]:
    """生成矩阵文本并返回 (文本, 错误列表, 规则数, 样本数)。不触碰文件系统。"""
    rules = {}
    for f in ["shared.yaml", "course.yaml", "personal.yaml"]:
        doc = load(ROOT / "rules" / "registry" / f)
        for r in doc.get("rules", []):
            rules[r["rule_id"]] = (f, r.get("name", ""))

    rule2samples = defaultdict(list)
    sample_ids = set()
    errors = []
    for f in sorted(glob.glob(str(ROOT / "samples" / "**" / "*.yaml"), recursive=True)):
        doc = load(f)
        for s in doc["samples"]:
            sid = s["sample_id"]
            if sid in sample_ids:
                errors.append(f"重复 sample_id: {sid}")
            sample_ids.add(sid)
            for rid in s.get("rule_ids", []):
                if rid not in rules:
                    errors.append(f"样本 {sid} 引用不存在的 rule_id: {rid}")
                rule2samples[rid].append(sid)

    uncovered = [rid for rid in rules if rid not in rule2samples]
    if uncovered:
        errors.append(f"未被任何样本覆盖的规则: {uncovered}")
    missing = [sid for _, sids in CHECKLIST for sid in sids if sid not in sample_ids]
    if missing:
        errors.append(f"必测清单映射缺失样本: {missing}")

    lines = [
        "# 规则—样本覆盖矩阵（M0）", "",
        "生成方式：由 `tools/generate_coverage_matrix.py` 依据各样本 `rule_ids` 自动生成，",
        "禁止手工维护；新增/修改样本或规则后必须重新生成并复核。",
        f"规则总数：{len(rules)}　样本总数：{len(sample_ids)}", "",
        "## 1. 规则 → 样本", "",
        "| rule_id | 规则 | 覆盖样本 |", "| --- | --- | --- |",
    ]
    for rid in sorted(rules):
        _, name = rules[rid]
        sids = rule2samples.get(rid, [])
        lines.append(f"| {rid} | {name} | {', '.join(sids) if sids else '**未覆盖**'} |")
    lines += ["", "## 2. M0 必测清单 → 样本", "",
              "| 必测项（开发计划 v2.0 §6） | 样本 |", "| --- | --- |"]
    for item, sids in CHECKLIST:
        lines.append(f"| {item} | {', '.join(sids)} |")

    return "\n".join(lines) + "\n", errors, len(rules), len(sample_ids)


def main() -> int:
    check_only = "--check" in sys.argv[1:]
    text, errors, n_rules, n_samples = build()
    print(f"规则总数: {n_rules}, 样本总数: {n_samples}")

    if check_only:
        if not OUT.exists():
            errors.append(f"矩阵文件不存在: {OUT}")
        else:
            current = OUT.read_text(encoding="utf-8")
            if current != text:
                errors.append(
                    f"既有矩阵与当前 rule_ids 不一致（需重新生成）: {OUT}"
                )
        if errors:
            print("COVERAGE CHECK FAILED（只读模式，未写文件）:")
            for e in errors:
                print(" -", e)
            return 1
        print("COVERAGE CHECK OK（只读模式，未写文件）")
        return 0

    OUT.write_text(text, encoding="utf-8")
    if errors:
        print("COVERAGE CHECK FAILED:")
        for e in errors:
            print(" -", e)
        return 1
    print(f"COVERAGE CHECK OK，矩阵已写入 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
