"""M5B 周报、月报与追加式报告快照。

金额投影只遍历原 expense 分录和 refund_allocation → ledger_entry_id。
refund_offset、已关联的 cross_period_adjustment 不再独立累计；重分类只
改变 latest_analysis 的展示类目，不改变净额。preview 与默认 latest_analysis
均不写数据库。
"""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import re
import sqlite3

from bookkeeper.config import Profile
from bookkeeper.domain.timeutil import TZ, iso, now, parse
from bookkeeper.services.helpers import new_id
from bookkeeper.services.posting import PostingConflictError
from bookkeeper.services.rules import Registry

_PERIOD = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_YEAR = re.compile(r"^\d{4}$")
_SNAPSHOT_METADATA = {"snapshot_id", "snapshot_source", "revision", "reused"}


def _canonical_content(payload: dict) -> dict:
    return {
        key: value for key, value in payload.items()
        if key not in _SNAPSHOT_METADATA
    }


def _canonical_json(payload: dict) -> str:
    return json.dumps(
        _canonical_content(payload), ensure_ascii=False,
        sort_keys=True, separators=(",", ":"),
    )


def _content_hash(payload: dict) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _stored_payload(row: sqlite3.Row) -> dict:
    try:
        payload = json.loads(row["payload"])
    except (json.JSONDecodeError, TypeError) as exc:
        raise PostingConflictError("报告快照 payload 不可解析") from exc
    if not isinstance(payload, dict) or _content_hash(payload) != row["content_hash"]:
        raise PostingConflictError("报告快照内容哈希校验失败")
    result = dict(payload)
    result.update({
        "snapshot_id": row["snapshot_id"],
        "snapshot_source": "stored",
        "revision": row["revision"],
    })
    return result


def _latest_categories(conn: sqlite3.Connection) -> dict[str, str]:
    """按原事项 adjustment_version 最大的 reclass 链取最新类目。"""
    rows = conn.execute(
        "SELECT event_id,category_id FROM ledger_entry"
        " WHERE entry_type='reclass_adjustment'"
        " ORDER BY event_id,adjustment_version,entry_id"
    ).fetchall()
    return {row["event_id"]: row["category_id"] for row in rows}


def _event_names(conn: sqlite3.Connection) -> dict[str, str]:
    result: dict[str, str] = {}
    rows = conn.execute(
        "SELECT eo.event_id,o.normalized_fields FROM event_observation eo"
        " JOIN observation o ON o.observation_id=eo.observation_id"
        " WHERE o.record_type='payment' ORDER BY eo.event_id,o.observation_id"
    ).fetchall()
    for row in rows:
        if row["event_id"] in result:
            continue
        try:
            fields = json.loads(row["normalized_fields"] or "{}")
        except json.JSONDecodeError:
            fields = {}
        names = [
            str(fields[key]) for key in ("merchant", "product")
            if fields.get(key) and fields.get(key) != "unknown"
        ]
        result[row["event_id"]] = " · ".join(names) or row["event_id"]
    return result


def _coverage(
    conn: sqlite3.Connection, registry: Registry, *, period: str,
) -> dict:
    start = f"{period}-01"
    if period.endswith("-12"):
        end = f"{int(period[:4]) + 1}-01-01"
    else:
        end = f"{period[:4]}-{int(period[5:7]) + 1:02d}-01"
    contracts = conn.execute(
        "SELECT * FROM source_coverage_contract WHERE profile=?"
        " AND superseded_at IS NULL AND coverage_start<?"
        " AND (coverage_end IS NULL OR coverage_end>=?)"
        " ORDER BY source_id,account_id",
        (registry.profile.value, end, start),
    ).fetchall()
    gaps = conn.execute(
        "SELECT gap_id FROM coverage_gap WHERE status IN ('open','refilling')"
        " AND range_start<? AND range_end>=? ORDER BY gap_id",
        (end, start),
    ).fetchall()
    if not contracts:
        status = "unknown"
    elif gaps or any(row["coverage_status"] != "declared_complete"
                     for row in contracts):
        status = "partial"
    else:
        # 来源合同只证明其声明作用域；当前没有明确的全范围覆盖证据，
        # 不能凭单一来源或合同数量推断全局 declared_complete。
        status = "unknown"
    return {
        "status": status,
        "declaration_ids": sorted({row["declaration_id"] for row in contracts}),
        "scoped_declarations": [{
            "declaration_id": row["declaration_id"],
            "source_id": row["source_id"],
            "account_id": row["account_id"],
            "coverage_start": row["coverage_start"],
            "coverage_end": row["coverage_end"],
            "coverage_status": row["coverage_status"],
        } for row in contracts],
        "open_gap_ids": [row["gap_id"] for row in gaps],
        "claim": "仅汇总已知金额，不声称完整收支",
    }


def _exceptions(conn: sqlite3.Connection, *, period: str) -> dict:
    rows = conn.execute(
        "SELECT event_id,status,amount_minor,amount_status FROM economic_event"
        " WHERE origin_period=? ORDER BY event_id", (period,),
    ).fetchall()
    return {
        "unknown_amount_event_ids": [
            row["event_id"] for row in rows
            if row["amount_status"] == "unknown" or row["amount_minor"] is None
        ],
        "deferred_unposted_event_ids": [
            row["event_id"] for row in rows if row["status"] == "deferred_unposted"
        ],
    }


def _display(registry: Registry) -> dict:
    personal = registry.profile == Profile.PERSONAL
    return {
        "same_period_refund": ("双行冲销净结果" if personal else "同周期退款净结果"),
        "cross_period_refund": ("存钱金额区·退款栏目" if personal
                                else "跨期退款调整视图"),
        "reserve_provisional": "备用金暂记，待后续核实",
    }


def _projection(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    period: str | None = None,
    range_start: datetime | None = None,
    range_end: datetime | None = None,
    limit: int | None = None,
) -> dict:
    if (period is None) == (range_start is None):
        raise ValueError("投影必须且只能指定周期或业务时间区间")
    latest = _latest_categories(conn)
    names = _event_names(conn)

    expense_rows = conn.execute(
        "SELECT le.*,e.business_time,e.classification_status"
        " FROM ledger_entry le JOIN economic_event e ON e.event_id=le.event_id"
        " WHERE le.adjustment_version=0 AND (le.entry_type IN ('expense','income')"
        " OR le.entry_type='annual_settlement_adjustment') ORDER BY le.entry_id"
    ).fetchall()
    refund_rows = conn.execute(
        "SELECT a.*,le.accounting_period,le.entry_type,le.amount_minor AS entry_amount,"
        " r.business_time AS refund_business_time,r.origin_period AS refund_period,"
        " o.origin_period AS original_period"
        " FROM refund_allocation a JOIN ledger_entry le"
        " ON le.entry_id=a.ledger_entry_id"
        " JOIN economic_event r ON r.event_id=a.refund_event_id"
        " JOIN economic_event o ON o.event_id=a.original_event_id"
        " ORDER BY a.allocation_id"
    ).fetchall()

    def selected(business_time: str, accounting_period: str) -> bool:
        if period is not None:
            return accounting_period == period
        current = parse(business_time).astimezone(TZ)
        return range_start <= current < range_end

    original_expense = 0
    backfilled = 0
    same_period_refund = 0
    cross_period_adjustment = 0
    category_amounts: dict[str, int] = {}
    category_directions: dict[str, str] = {}
    category_events: dict[str, set[str]] = {}
    category_statuses: dict[str, set[str]] = {}
    largest: dict[str, dict] = {}
    cross_adjustments = []
    unknown_ids = set()

    for row in expense_rows:
        annual_backfill = row["entry_type"] == "annual_settlement_adjustment"
        # 年结补录只按 accounting_period 进入 12 月月报；周报仍按原经济时间。
        if annual_backfill and period is None:
            continue
        direction = "expense" if annual_backfill else row["entry_type"]
        # income v0 只进入周报业务时间投影，不进入月报 expense net。
        if direction == "income" and period is not None:
            continue
        if not selected(row["business_time"], row["accounting_period"]):
            continue
        amount = row["amount_minor"]
        if direction == "expense":
            original_expense += amount
        if annual_backfill:
            backfilled += amount
        category_id = latest.get(row["event_id"], row["category_id"])
        previous_direction = category_directions.setdefault(category_id, direction)
        if previous_direction != direction:
            raise PostingConflictError("同一报告类目不能混用收支方向")
        category_amounts[category_id] = category_amounts.get(category_id, 0) + amount
        category_events.setdefault(category_id, set()).add(row["event_id"])
        category_statuses.setdefault(category_id, set()).add(
            row["classification_status"])
        candidate = {
            "event_id": row["event_id"],
            "name": names.get(row["event_id"], row["event_id"]),
            "amount_minor": amount,
        }
        previous = largest.get(category_id)
        if (previous is None or amount > previous["amount_minor"]
                or (amount == previous["amount_minor"]
                    and row["event_id"] < previous["event_id"])):
            largest[category_id] = candidate

    for row in refund_rows:
        if not selected(row["refund_business_time"], row["accounting_period"]):
            continue
        amount = row["allocated_amount_minor"]
        if amount != row["entry_amount"]:
            raise PostingConflictError("退款分配金额与勾稽分录不一致")
        original_id = row["original_event_id"]
        category_id = latest.get(original_id)
        if category_id is None:
            original = conn.execute(
                "SELECT category_id FROM economic_event WHERE event_id=?",
                (original_id,),
            ).fetchone()
            category_id = original["category_id"]
        category_amounts[category_id] = category_amounts.get(category_id, 0) - amount
        category_events.setdefault(category_id, set()).add(original_id)
        cross = row["adjustment_type"] == "cross_period_adjustment"
        if cross:
            cross_period_adjustment += amount
            cross_adjustments.append({
                "refund_event_id": row["refund_event_id"],
                "original_event_id": original_id,
                "category_id": category_id,
                "amount_minor": amount,
                "accounting_period": row["accounting_period"],
                "origin_period": row["original_period"],
            })
        else:
            same_period_refund += amount

    if period is not None:
        unknown_rows = conn.execute(
            "SELECT event_id FROM economic_event WHERE origin_period=?"
            " AND (amount_status='unknown' OR amount_minor IS NULL)"
            " ORDER BY event_id", (period,),
        ).fetchall()
    else:
        unknown_rows = conn.execute(
            "SELECT event_id,business_time FROM economic_event"
            " WHERE amount_status='unknown' OR amount_minor IS NULL"
            " ORDER BY event_id"
        ).fetchall()
    for row in unknown_rows:
        if period is not None or selected(row["business_time"], ""):
            unknown_ids.add(row["event_id"])

    ordered = sorted(
        category_amounts,
        key=lambda key: (-abs(category_amounts[key]), key or ""),
    )
    if limit is not None:
        ordered = ordered[:limit]
    categories = []
    reserve_disclosures = []
    for category_id in ordered:
        statuses = category_statuses.get(category_id, set())
        provisional = "provisional" in statuses
        classification_status = "provisional" if provisional else "confirmed"
        item = {
            "category_id": category_id,
            "category_name": registry.categories.get(category_id, category_id),
            "amount_minor": category_amounts[category_id],
            "direction": category_directions.get(category_id, "expense"),
            "classification_status": classification_status,
            "provisional": provisional,
        }
        if registry.profile == Profile.PERSONAL and category_id == "PE-RESERVE" and provisional:
            item["disclosure"] = "备用金暂记，待后续核实"
            for event_id in sorted(category_events.get(category_id, set())):
                reserve_disclosures.append({
                    "event_id": event_id,
                    "category_id": category_id,
                    "classification_status": "provisional",
                })
        if range_start is not None:
            item["largest_expense"] = largest.get(category_id)
        categories.append(item)

    net = original_expense - same_period_refund - cross_period_adjustment
    return {
        "totals": {
            "original_expense_minor": original_expense,
            "same_period_refund_minor": same_period_refund,
            "cross_period_adjustment_minor": cross_period_adjustment,
            "net_expense_minor": net,
        },
        "categories": categories,
        "cross_period_adjustments": cross_adjustments,
        "reserve_disclosures": reserve_disclosures,
        "unknown_amount_event_ids": sorted(unknown_ids),
        "reconciliation": {
            "integer_minor": True,
            "occurred_minor": original_expense - backfilled,
            "posted_minor": original_expense,
            "backfilled_minor": backfilled,
            "adjustment_minor": -(same_period_refund + cross_period_adjustment),
            "net_expense_minor": net,
        },
    }


def _month_to_date_income(
    conn: sqlite3.Connection, *, start: datetime, end: datetime,
) -> int:
    rows = conn.execute(
        "SELECT le.amount_minor,e.business_time FROM ledger_entry le"
        " JOIN economic_event e ON e.event_id=le.event_id"
        " WHERE le.entry_type='income' AND le.adjustment_version=0"
    ).fetchall()
    return sum(
        row["amount_minor"] for row in rows
        if start <= parse(row["business_time"]).astimezone(TZ) < end
    )


def build_weekly_report(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    week_start: str,
    week_end: str,
    version: str = "preview",
) -> dict:
    """构建纯派生周报；周区间为 Asia/Shanghai 的左闭右开区间。"""
    start = parse(week_start).astimezone(TZ)
    end = parse(week_end).astimezone(TZ)
    if start >= end:
        raise ValueError("week_start 必须早于 week_end")
    projected = _projection(
        conn, registry, range_start=start, range_end=end, limit=3,
    )
    month_start = end.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    mtd = _projection(conn, registry, range_start=month_start, range_end=end)
    period = end.strftime("%Y-%m")
    coverage = _coverage(conn, registry, period=period)
    totals = {
        "week_original_expense_minor": projected["totals"]["original_expense_minor"],
        "week_net_expense_minor": projected["totals"]["net_expense_minor"],
        "month_to_date_expense_minor": mtd["totals"]["original_expense_minor"],
        "month_to_date_net_expense_minor": mtd["totals"]["net_expense_minor"],
        "month_to_date_income_minor": _month_to_date_income(
            conn, start=month_start, end=end),
        "month_to_date_refund_adjustment_minor": (
            mtd["totals"]["same_period_refund_minor"]
            + mtd["totals"]["cross_period_adjustment_minor"]
        ),
    }
    return {
        "report_kind": "weekly",
        "period": period,
        "profile": registry.profile.value,
        "version": version,
        "revision": None,
        "snapshot_source": "derived",
        "week_start": iso(start),
        "week_end": iso(end),
        "timezone": "Asia/Shanghai",
        "totals": totals,
        "categories": projected["categories"],
        "cross_period_adjustments": projected["cross_period_adjustments"],
        "reserve_disclosures": projected["reserve_disclosures"],
        "coverage": coverage,
        "amount_scope": "known_amounts_only",
        "exceptions": {
            "unknown_amount_event_ids": sorted(set(
                projected["unknown_amount_event_ids"]
                + mtd["unknown_amount_event_ids"]
            )),
        },
        "display": _display(registry),
        "reconciliation": projected["reconciliation"],
    }


def build_monthly_report(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    period: str,
    version: str = "preview",
) -> dict:
    """读取已存原始快照，或纯派生 preview/latest_analysis 月报。"""
    if not _PERIOD.fullmatch(period):
        raise ValueError(f"非法月度周期: {period}")
    if version not in ("preview", "latest_analysis", "sealed_original"):
        raise ValueError(f"未知报告版本: {version}")
    if version == "sealed_original":
        row = conn.execute(
            "SELECT * FROM report_snapshot WHERE period=? AND profile=?"
            " AND report_kind='monthly' AND version='sealed_original'"
            " ORDER BY revision DESC LIMIT 1",
            (period, registry.profile.value),
        ).fetchone()
        if row is None:
            raise PostingConflictError(f"月度原始快照不存在: {period}")
        return _stored_payload(row)

    projected = _projection(conn, registry, period=period)
    return {
        "report_kind": "monthly",
        "period": period,
        "profile": registry.profile.value,
        "version": version,
        "revision": None,
        "snapshot_source": "derived",
        "totals": projected["totals"],
        "categories": projected["categories"],
        "cross_period_adjustments": projected["cross_period_adjustments"],
        "reserve_disclosures": projected["reserve_disclosures"],
        "coverage": _coverage(conn, registry, period=period),
        "amount_scope": "known_amounts_only",
        "exceptions": _exceptions(conn, period=period),
        "display": _display(registry),
        "reconciliation": projected["reconciliation"],
    }


def _annual_coverage(
    conn: sqlite3.Connection, registry: Registry, *, year: str,
) -> dict:
    start, end = f"{year}-01-01", f"{int(year) + 1}-01-01"
    contracts = conn.execute(
        "SELECT * FROM source_coverage_contract WHERE profile=?"
        " AND superseded_at IS NULL AND coverage_start<?"
        " AND (coverage_end IS NULL OR coverage_end>=?)"
        " ORDER BY source_id,account_id",
        (registry.profile.value, end, start),
    ).fetchall()
    gaps = conn.execute(
        "SELECT gap_id FROM coverage_gap WHERE status IN ('open','refilling')"
        " AND range_start<? AND range_end>=? ORDER BY gap_id",
        (end, start),
    ).fetchall()
    if not contracts:
        status = "unknown"
    elif gaps or any(row["coverage_status"] != "declared_complete"
                     for row in contracts):
        status = "partial"
    else:
        status = "unknown"  # 来源合同不证明全范围完整
    return {
        "status": status,
        "declaration_ids": sorted({row["declaration_id"] for row in contracts}),
        "scoped_declarations": [{
            "declaration_id": row["declaration_id"],
            "source_id": row["source_id"],
            "account_id": row["account_id"],
            "coverage_start": row["coverage_start"],
            "coverage_end": row["coverage_end"],
            "coverage_status": row["coverage_status"],
        } for row in contracts],
        "open_gap_ids": [row["gap_id"] for row in gaps],
        "claim": "仅汇总已知金额，不声称完整收支",
    }


def _annual_checkpoint(conn: sqlite3.Connection, year: str) -> dict:
    row = conn.execute(
        "SELECT exception_summary FROM period_ledger WHERE period=?", (year,)
    ).fetchone()
    if row is None:
        return {}
    try:
        summary = json.loads(row["exception_summary"] or "{}")
    except json.JSONDecodeError as exc:
        raise PostingConflictError("年度例外摘要不可解析") from exc
    checkpoint = summary.get("annual_checkpoint", {})
    return checkpoint if isinstance(checkpoint, dict) else {}


def _annual_projection(
    conn: sqlite3.Connection, registry: Registry, *, year: str,
) -> dict:
    """从底层分录与退款分配重算年度净额，不读取或二次扣减月报。"""
    latest = _latest_categories(conn)
    expense_rows = conn.execute(
        "SELECT le.*,e.classification_status FROM ledger_entry le"
        " JOIN economic_event e ON e.event_id=le.event_id"
        " WHERE le.adjustment_version=0 AND le.origin_period LIKE ?"
        " AND ((le.entry_type='expense')"
        " OR (le.entry_type='annual_settlement_adjustment'"
        " AND le.accounting_period=?)) ORDER BY le.entry_id",
        (f"{year}-%", f"{year}-12"),
    ).fetchall()
    refund_rows = conn.execute(
        "SELECT a.*,le.accounting_period,le.amount_minor AS entry_amount,"
        " r.origin_period AS refund_period,o.origin_period AS original_period"
        " FROM refund_allocation a JOIN ledger_entry le"
        " ON le.entry_id=a.ledger_entry_id"
        " JOIN economic_event r ON r.event_id=a.refund_event_id"
        " JOIN economic_event o ON o.event_id=a.original_event_id"
        " WHERE a.allocated_amount_minor>0 ORDER BY a.allocation_id"
    ).fetchall()

    gross = 0
    annual_settlement = 0
    same_year_refund = 0
    cross_year_refund = 0
    category_amounts: dict[str, int] = {}
    category_statuses: dict[str, set[str]] = {}
    cross_year_adjustments = []
    for row in expense_rows:
        amount = row["amount_minor"]
        gross += amount
        if row["entry_type"] == "annual_settlement_adjustment":
            annual_settlement += amount
        category_id = latest.get(row["event_id"], row["category_id"])
        category_amounts[category_id] = category_amounts.get(category_id, 0) + amount
        category_statuses.setdefault(category_id, set()).add(
            row["classification_status"])

    for row in refund_rows:
        refund_year = row["refund_period"][:4]
        original_year = row["original_period"][:4]
        if refund_year != year:
            continue
        amount = row["allocated_amount_minor"]
        if amount != row["entry_amount"]:
            raise PostingConflictError("年度退款分配与勾稽分录金额不一致")
        if original_year != year:
            cross_year_refund += amount
            category_id = latest.get(row["original_event_id"])
            if category_id is None:
                original = conn.execute(
                    "SELECT category_id FROM economic_event WHERE event_id=?",
                    (row["original_event_id"],),
                ).fetchone()
                category_id = original["category_id"]
            cross_year_adjustments.append({
                "refund_event_id": row["refund_event_id"],
                "original_event_id": row["original_event_id"],
                "category_id": category_id,
                "amount_minor": amount,
                "accounting_period": row["accounting_period"],
                "origin_period": row["original_period"],
            })
            continue
        same_year_refund += amount
        category_id = latest.get(row["original_event_id"])
        if category_id is None:
            original = conn.execute(
                "SELECT category_id FROM economic_event WHERE event_id=?",
                (row["original_event_id"],),
            ).fetchone()
            category_id = original["category_id"]
        category_amounts[category_id] = category_amounts.get(category_id, 0) - amount

    categories = []
    for category_id in sorted(
            category_amounts, key=lambda key: (-abs(category_amounts[key]), key or "")):
        statuses = category_statuses.get(category_id, set())
        provisional = "provisional" in statuses
        categories.append({
            "category_id": category_id,
            "category_name": registry.categories.get(category_id, category_id),
            "amount_minor": category_amounts[category_id],
            "direction": "expense",
            "classification_status": "provisional" if provisional else "confirmed",
            "provisional": provisional,
        })
    net = gross - same_year_refund
    return {
        "totals": {
            "original_expense_minor": gross,
            "same_year_refund_minor": same_year_refund,
            "net_expense_minor": net,
            "cross_year_refund_adjustment_minor": cross_year_refund,
        },
        "categories": categories,
        "cross_year_adjustments": cross_year_adjustments,
        "reconciliation": {
            "integer_minor": True,
            "occurred_minor": gross - annual_settlement,
            "posted_minor": gross,
            "backfilled_minor": annual_settlement,
            "adjustment_minor": -same_year_refund,
            "net_expense_minor": net,
        },
    }


def _annual_exceptions(conn: sqlite3.Connection, *, year: str) -> dict:
    events = conn.execute(
        "SELECT event_id,status,amount_minor,amount_status FROM economic_event"
        " WHERE origin_period LIKE ? ORDER BY event_id", (f"{year}-%",),
    ).fetchall()
    checkpoint = _annual_checkpoint(conn, year)
    dispositions = checkpoint.get("dispositions", {})
    memo_ids = sorted({
        event_id for event_id, item in dispositions.items()
        if isinstance(item, dict) and item.get("disposition") == "unquantified"
    })
    deferred = [row["event_id"] for row in events
                if row["status"] == "deferred_unposted"]
    refund_issues = conn.execute(
        "SELECT issue_id,status FROM issue WHERE origin_period LIKE ?"
        " AND issue_type IN ('refund_unlinked','refund_excess')"
        " AND status IN ('open','pending','answered','deferred')"
        " ORDER BY issue_id", (f"{year}-%",),
    ).fetchall()
    return {
        "unknown_amount_event_ids": [
            row["event_id"] for row in events
            if row["amount_status"] == "unknown" or row["amount_minor"] is None
        ],
        "deferred_unposted_event_ids": deferred,
        "unquantified_event_ids": sorted(set(memo_ids) | set(deferred)),
        "refund_exception_issue_ids": [row["issue_id"] for row in refund_issues],
        "open_coverage_gap_ids": [],
    }


def build_annual_report(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    year: str,
    version: str = "preview",
) -> dict:
    """构建年度 preview/latest_analysis，或读取不可变年度原始快照。"""
    if not _YEAR.fullmatch(year):
        raise ValueError(f"非法年度: {year}")
    if version not in ("preview", "latest_analysis", "sealed_original"):
        raise ValueError(f"未知报告版本: {version}")
    if version == "sealed_original":
        row = conn.execute(
            "SELECT * FROM report_snapshot WHERE period=? AND profile=?"
            " AND report_kind='annual' AND version='sealed_original'"
            " ORDER BY revision DESC LIMIT 1",
            (year, registry.profile.value),
        ).fetchone()
        if row is None:
            raise PostingConflictError(f"年度原始快照不存在: {year}")
        return _stored_payload(row)
    projected = _annual_projection(conn, registry, year=year)
    coverage = _annual_coverage(conn, registry, year=year)
    exceptions = _annual_exceptions(conn, year=year)
    exceptions["open_coverage_gap_ids"] = coverage["open_gap_ids"]
    return {
        "report_kind": "annual",
        "period": year,
        "year": year,
        "profile": registry.profile.value,
        "version": version,
        "revision": None,
        "snapshot_source": "derived",
        "totals": projected["totals"],
        "categories": projected["categories"],
        "cross_year_adjustments": projected["cross_year_adjustments"],
        "coverage": coverage,
        "amount_scope": "known_amounts_only",
        "exceptions": exceptions,
        "display": _display(registry),
        "reconciliation": projected["reconciliation"],
    }


def save_report_snapshot(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    period: str,
    report_kind: str,
    version: str,
    payload: dict,
    revision: int | None = None,
    manage_transaction: bool = True,
) -> dict:
    """显式追加快照；同内容复用，同键不同内容拒绝。"""
    if report_kind not in ("monthly", "annual"):
        raise ValueError("仅支持月度或年度快照")
    if version not in ("sealed_original", "latest_analysis"):
        raise ValueError("仅 sealed_original 或 latest_analysis 可显式保存")
    if payload.get("period") != period or payload.get("report_kind") != report_kind:
        raise ValueError("快照 payload 与保存键不一致")
    if payload.get("profile") not in (None, registry.profile.value):
        raise ValueError("快照 payload 与配置档案不一致")
    content = _canonical_content(payload)
    content["version"] = version
    digest = _content_hash(content)
    if manage_transaction:
        conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            "SELECT * FROM report_snapshot WHERE period=? AND profile=?"
            " AND report_kind=? AND version=? ORDER BY revision",
            (period, registry.profile.value, report_kind, version),
        ).fetchall()
        if version == "sealed_original":
            target_revision = 1
            if rows:
                row = rows[0]
                if row["content_hash"] != digest:
                    raise PostingConflictError("同一原始快照键对应不同内容")
                result = _stored_payload(row)
                result["reused"] = True
                if manage_transaction:
                    conn.execute("COMMIT")
                return result
        else:
            same_content = [row for row in rows if row["content_hash"] == digest]
            if same_content:
                row = same_content[-1]
                if revision is not None and row["revision"] != revision:
                    raise PostingConflictError("同内容快照与指定 revision 不一致")
                result = _stored_payload(row)
                result["reused"] = True
                if manage_transaction:
                    conn.execute("COMMIT")
                return result
            target_revision = revision if revision is not None else (
                max((row["revision"] for row in rows), default=0) + 1
            )
            if target_revision < 1:
                raise ValueError("revision 必须为正整数")
            existing_key = [row for row in rows if row["revision"] == target_revision]
            if existing_key:
                raise PostingConflictError("同一快照键对应不同内容")

        stored = dict(content)
        stored.update({
            "version": version,
            "revision": target_revision,
            "snapshot_source": "stored",
        })
        snapshot_id = new_id("snap")
        conn.execute(
            "INSERT INTO report_snapshot (snapshot_id,period,profile,report_kind,"
            " version,revision,content_hash,payload,created_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (snapshot_id, period, registry.profile.value, report_kind, version,
             target_revision, digest, json.dumps(stored, ensure_ascii=False,
                                                sort_keys=True,
                                                separators=(",", ":")),
             iso(now())),
        )
        result = dict(stored)
        result.update({"snapshot_id": snapshot_id, "reused": False})
        if manage_transaction:
            conn.execute("COMMIT")
        return result
    except Exception:
        if manage_transaction:
            conn.execute("ROLLBACK")
        raise
