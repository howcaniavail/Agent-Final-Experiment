"""五类状态机执行器。

迁移规则在运行时从 spec/state_machines.yaml（M0 冻结基线）加载，
代码不得内置任何该文件之外的迁移；合法迁移表之外的迁移一律拒绝。
"""
from __future__ import annotations

from functools import lru_cache

import yaml

from bookkeeper.config import SPEC_DIR


class IllegalTransition(Exception):
    pass


@lru_cache(maxsize=1)
def _load() -> dict:
    with open(SPEC_DIR / "state_machines.yaml", encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    machines: dict[str, dict] = {}
    for name, spec in doc["machines"].items():
        allowed = {}
        for t in spec.get("transitions", []):
            key = (t["from"], t["to"])
            allowed.setdefault(key, []).append(t)
        machines[name] = {
            "states": set(spec["states"].keys()),
            "terminal": set(spec.get("terminal_states", [])),
            "allowed": allowed,
        }
    return machines


def states(machine: str) -> set[str]:
    return _load()[machine]["states"]


def transition(
    machine: str,
    current: str,
    target: str,
    context: dict | None = None,
) -> dict:
    """校验并返回迁移定义；非法迁移抛 IllegalTransition。

    context 携带 guard 所需的运行时事实，如：
    {"fallback_write_success": True, "validated_and_recomputed": True,
     "posting_gate": True}
    """
    spec = _load()[machine]
    if target not in spec["states"]:
        raise IllegalTransition(f"{machine}: 目标状态不存在 {target}")
    candidates = spec["allowed"].get((current, target), []) + (
        spec["allowed"].get(("*", target), []) if current != "*" else []
    )
    if not candidates:
        raise IllegalTransition(
            f"{machine}: 禁止迁移 {current} → {target}"
        )
    for t in candidates:
        guard = t.get("guard")
        if guard is None:
            return t
        if context and context.get(guard) is True:
            return t
    raise IllegalTransition(
        f"{machine}: 迁移 {current} → {target} 的 guard 未满足"
    )
