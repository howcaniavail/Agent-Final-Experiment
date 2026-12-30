"""来源专用解析器（M3）。

每个解析器负责一种模拟来源原始 JSON 的字段提取，按不可信输入处理：
JSON 损坏、结构违例、字段类型错误一律抛 ParseFailure（确定性失败，
同版本不重试）；缺失非关键字段显式 unknown 并记 parse_warnings。
解析器选择键为 (source_type, parser_version)，注册于
services/structuring.py；本包不建设通用插件框架。
"""
from __future__ import annotations


class ParseFailure(Exception):
    """确定性解析失败：同 parser_version 不得重试，不触发重新采集。"""
