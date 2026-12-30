"""ScriptedPlanner（M4-D 本地测试夹具，不接真实 LLM）。

按预置动作脚本顺序调用授权工具；非法工具/非法参数安全终止；
规划步数有明确上限（防御性，脚本本身为固定列表）。
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping

from bookkeeper.agent.tools import ToolError, call_tool
from bookkeeper.services.rules import Registry

DEFAULT_MAX_STEPS = 50


class ScriptedPlanner:
    def __init__(self, script: list[dict],
                 max_steps: int = DEFAULT_MAX_STEPS) -> None:
        self.script = list(script)
        self.max_steps = max_steps

    def run(self, conn: sqlite3.Connection, registry: Registry) -> dict:
        trace: list[dict] = []
        if len(self.script) > self.max_steps:
            return {"status": "aborted_max_steps",
                    "planned": len(self.script),
                    "max_steps": self.max_steps, "trace": trace}
        for action in self.script:
            if not isinstance(action, dict):
                trace.append({
                    "tool": None, "ok": False,
                    "error": f"非法动作: 期望 dict，实际 {type(action).__name__}",
                })
                return {"status": "aborted_invalid_action", "trace": trace}
            tool = action.get("tool")
            args = action.get("args", {})
            if not isinstance(tool, str) or not isinstance(args, Mapping):
                trace.append({
                    "tool": tool if isinstance(tool, str) else None,
                    "ok": False,
                    "error": "非法动作: tool 必须为字符串，args 必须为 mapping",
                })
                return {"status": "aborted_invalid_action", "trace": trace}
            try:
                result = call_tool(conn, registry, tool, args)
            except ToolError as exc:
                trace.append({"tool": tool, "ok": False, "error": str(exc)})
                return {"status": "aborted_invalid_action", "trace": trace}
            trace.append({"tool": tool, "ok": True, "result": result})
        return {"status": "completed", "trace": trace}
