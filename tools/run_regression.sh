#!/usr/bin/env bash
# M1 起各阶段统一回归验收入口。
# 任何 Schema、规则、状态机、适配器变更后必须通过本脚本（开发计划 v2.0 §7.1.8）。
set -euo pipefail
cd "$(dirname "$0")/.."

echo "== 1/3 pytest =="
python3 -m pytest tests/ -q

echo "== 2/3 严格 YAML 校验（重复键即失败） =="
python3 tools/yaml_strict_check.py

echo "== 3/3 规则—样本覆盖矩阵（只读） =="
python3 tools/generate_coverage_matrix.py --check

echo "REGRESSION OK"
