"""时间口径：默认时区 Asia/Shanghai，账务周期按月（spec/field_dictionary.yaml time_fields）。"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")


def now() -> datetime:
    return datetime.now(TZ)


def parse(dt: str) -> datetime:
    """解析 ISO 时间；无时区信息时按 Asia/Shanghai。"""
    d = datetime.fromisoformat(dt)
    if d.tzinfo is None:
        d = d.replace(tzinfo=TZ)
    return d


def iso(dt: datetime) -> str:
    return dt.astimezone(TZ).isoformat()


def accounting_period(business_time: datetime) -> str:
    """账务归属周期 YYYY-MM，按业务时间（消费=paid_at，退款=refunded_at）。"""
    return business_time.astimezone(TZ).strftime("%Y-%m")
