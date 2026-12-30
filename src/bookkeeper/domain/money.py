"""金额口径：整数分存储，禁止二进制浮点直接汇总（spec/field_dictionary.yaml globals）。"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


def to_minor(amount: str | int | Decimal) -> int:
    """'98.00' / Decimal('98.00') -> 9800（分）。"""
    d = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(d * 100)


def to_yuan(minor: int) -> Decimal:
    return (Decimal(minor) / 100).quantize(Decimal("0.01"))


def sum_minor(amounts: list[int]) -> int:
    return sum(amounts)  # 整数分求和，无浮点误差
