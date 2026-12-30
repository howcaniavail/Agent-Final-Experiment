"""taobao_order 专用订单解析器合成测试（M7 隔离实现）。

所有订单号（99 开头虚构号段）、商户、商品、金额均为虚构数据，
不读取、不复制 local-private 下任何真实探针文件。
"""
from __future__ import annotations

import copy
import json
import os
import time

import pytest

from bookkeeper.adapters.base import CaptureRequest  # noqa: F401 (类型参考)
from bookkeeper.services.parsers import ParseFailure
from bookkeeper.services.parsers import mock_taobao_order
from bookkeeper.services.parsers import taobao_order as tbo
from bookkeeper.services.reconcile import EXCLUDED_ORDER_STATUSES
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    _integrity_problems,
    compute_identity_key,
    default_parser_version,
)

R = ("2026-12-10", "2026-12-21")


_UNSET = object()


def make_rec(idx: int, *, page_no: int = 1, order_id=_UNSET,
             day: str = "2026-12-15", merchant: str | None = "虚构文具店",
             product: str | None = "合成商品A",
             amount: int = 1990, status_raw: str | None = "卖家已发货") -> dict:
    if order_id is _UNSET:
        # 19 位虚构订单号字符串，不以 int 形式生成；显式 order_id=None 表示缺失
        order_id = "99" + str(10**16 + idx + 1)
    return {
        "order_id": order_id,
        "merchant": merchant,
        "product": product,
        "ordered_at": day,
        "date_only_order_time": len(day) == 10 if isinstance(day, str) else False,
        "display_amount_minor": amount,
        "amount_basis": "actual_paid",
        "order_status_raw": status_raw,
        "page_no": page_no,
        "page_index": idx,
    }


def build_envelope(records: list[dict] | None = None, *,
                   range_pair: tuple[str, str] = R) -> dict:
    if records is None:
        records = [make_rec(0), make_rec(1, order_id=None, day="2026-12-16")]
    # 按连续 page_no 分组构造 coverage.pages 骨架
    groups: list[list[dict]] = []
    distinct_pnos: list[int] = []
    for rec in records:
        pn = rec.get("page_no") if isinstance(rec, dict) else None
        if not groups or distinct_pnos[-1] != pn:
            groups.append([])
            distinct_pnos.append(pn)
        groups[-1].append(rec)

    pages = []
    if not records:
        pages.append({
            "page_no": 1,
            "page_cursor": "cursor-1",
            "next_cursor": None,
            "status": "ok",
            "card_count": 0,
            "parsed_count": 0,
            "kept_count": 0,
            "filtered_count": 0,
        })
    for i, grp in enumerate(groups):
        pn = distinct_pnos[i] if type(distinct_pnos[i]) is int else i + 1
        next_pn = (
            distinct_pnos[i + 1]
            if i < len(groups) - 1 and type(distinct_pnos[i + 1]) is int
            else i + 2
        )
        pages.append({
            "page_no": pn,
            "page_cursor": f"cursor-{pn}",
            "next_cursor": f"cursor-{next_pn}" if i < len(groups) - 1 else None,
            "status": "ok",
            "card_count": len(grp),
            "parsed_count": len(grp),
            "kept_count": len(grp),
            "filtered_count": 0,
        })

    start_day, end_day = tbo.local_day_bounds(range_pair[0], range_pair[1])
    empty = len(records) == 0
    return {
        "schema": tbo.ENVELOPE_SCHEMA,
        "parser_version": tbo.PARSER_VERSION,
        "adapter": "taobao_webbridge",
        "range": list(range_pair),
        "declared_count": len(records),
        "empty_declared": empty,
        "warnings": [],
        "coverage": {
            "requested_range": list(range_pair),
            "filter_range": [start_day, end_day],
            "filter_applied": True,
            "loading_complete": True,
            "reached_last_page": True,
            "has_next_page": False,
            "unexplained_warnings": [],
            "errors": [],
            "pages": pages,
            "filtered_out_count": 0,
            "empty_confirmed": empty,
        },
        "records": records,
    }


def to_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def test_constants_and_no_mock_reuse_or_default_override():
    assert tbo.PARSER_VERSION == "taobao-order-1.0"
    assert tbo.SOURCE_TYPE == "order"
    assert tbo.PARSER_VERSION != mock_taobao_order.PARSER_VERSION
    assert tbo.parse is not mock_taobao_order.parse
    # M7 统一集成后允许非默认注册，但默认 order 仍必须为 mock（不得覆盖默认）
    assert ("order", "taobao-order-1.0") in PARSER_REGISTRY
    assert PARSER_REGISTRY[("order", "taobao-order-1.0")] is tbo.parse
    assert default_parser_version("order") == mock_taobao_order.PARSER_VERSION


def test_parse_valid_envelope_fields_and_integrity_pass():
    recs = [
        make_rec(0, order_id="999999999999999999", amount=6650,
                 merchant="虚构星河文具店", product="星际本 | 月球笔"),
        make_rec(1, page_no=1, order_id=None, amount=0, status_raw="交易成功"),
    ]
    payload = build_envelope(recs)
    result = tbo.parse(to_bytes(payload), platform="taobao", account="acc-1")

    assert result.parser_version == "taobao-order-1.0"
    assert result.source_type == "order"
    assert result.declared_range == list(R)
    assert result.declared_count == 2
    assert result.source_total_minor is None
    assert result.empty_declared is False
    assert result.adapter_warnings == []
    assert len(result.observations) == 2

    o0, o1 = result.observations
    assert o0.record_type == "order"
    assert o0.platform_record_id == "999999999999999999"
    assert type(o0.platform_record_id) is str
    assert o0.normalized_fields == {
        "merchant": "虚构星河文具店",
        "product": "星际本 | 月球笔",
        "ordered_at": "2026-12-15",
        "display_amount_minor": 6650,
        "order_status": "paid",
    }
    assert o0.raw_location == "page:1:record:0"
    assert o0.raw_fields["date_only_order_time"] is True
    assert o0.raw_fields["amount_basis"] == "actual_paid"
    assert "date_only_order_time" in o0.parse_warnings

    assert o1.platform_record_id is None
    assert "missing_platform_record_id:order_id" in o1.parse_warnings
    assert o1.normalized_fields["display_amount_minor"] == 0
    assert o1.raw_fields["is_zero_paid"] is True

    # 非关键警告（日期精度）不阻断核心完整性门禁
    assert _integrity_problems(
        result, range_start=R[0], range_end=R[1], source_type="order") == []


def test_integrity_problems_detects_declared_count_or_warnings_mismatch():
    # 直接验证核心 _integrity_problems 对本解析器输出的兜底语义
    result = tbo.parse(to_bytes(build_envelope()), platform="p", account="a")
    result.declared_range = ["2026-12-01", "2026-12-02"]
    assert "range_mismatch" in _integrity_problems(
        result, range_start=R[0], range_end=R[1], source_type="order")

    result2 = tbo.parse(to_bytes(build_envelope()), platform="p", account="a")
    result2.adapter_warnings = ["single_page_not_full_interval"]
    assert "unexplained_warnings" in _integrity_problems(
        result2, range_start=R[0], range_end=R[1], source_type="order")


@pytest.mark.parametrize("bad_raw", [
    b"",
    b"\xff\xfe",
    b"{not json",
    b'{"schema": "taobao-order-capture-v1", "x": NaN}',
    b"[1, 2, 3]",
])
def test_invalid_json_or_schema_tag_rejected(bad_raw: bytes):
    with pytest.raises(ParseFailure):
        tbo.parse(bad_raw, platform="p", account="a")


@pytest.mark.parametrize("mutate", [
    lambda p: p.update({"schema": "wrong-schema"}),
    lambda p: p.pop("schema"),
    lambda p: p.update({"parser_version": "mock-taobao-order-1.0"}),
    lambda p: p.update({"records": "not-a-list"}),
    lambda p: p.update({"records": ["not-a-dict"]}),
    lambda p: p.update({"range": None}),
    lambda p: p.update({"range": ["2026-12-10"]}),
    lambda p: p.update({"range": ["2026-12-10", 20261221]}),
    lambda p: p.update({"warnings": "success"}),
    lambda p: p.update({"warnings": [123]}),
])
def test_envelope_structure_violations_raise_parse_failure(mutate):
    p = build_envelope()
    mutate(p)
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(p), platform="p", account="a")


@pytest.mark.parametrize("mutate", [
    lambda p: p.update({"declared_count": None}),          # None 不能绕过核心 count 检查
    lambda p: p.update({"declared_count": "2"}),
    lambda p: p.update({"declared_count": True}),
    lambda p: p.update({"declared_count": 99}),
    lambda p: p.pop("declared_count"),
    lambda p: p.update({"empty_declared": "false"}),
    lambda p: p.update({"empty_declared": 0}),
])
def test_declared_count_and_empty_declared_strict(mutate):
    p = build_envelope()
    mutate(p)
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(p), platform="p", account="a")


def test_empty_declared_contract():
    empty_p = build_envelope([])
    res = tbo.parse(to_bytes(empty_p), platform="p", account="a")
    assert res.observations == [] and res.empty_declared is True
    assert res.declared_count == 0
    assert _integrity_problems(
        res, range_start=R[0], range_end=R[1], source_type="order") == []

    for mutator in (
        lambda q: q.update({"empty_declared": False}),
        lambda q: q["coverage"].update({"empty_confirmed": False}),
    ):
        q = copy.deepcopy(empty_p)
        mutator(q)
        with pytest.raises(ParseFailure):
            tbo.parse(to_bytes(q), platform="p", account="a")

    non_empty = build_envelope()
    non_empty["empty_declared"] = True
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(non_empty), platform="p", account="a")


def _would_fool_naive_core_check_if_parser_lax(p: dict) -> bool:
    """证明：若解析器不校验 coverage 而直接透传 range/declared_count，
    核心 _integrity_problems 会被骗过。"""
    return (p["range"] == list(R) and p["declared_count"] == len(p["records"]))


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("coverage"),
    lambda p: p.update({"coverage": None}),
    lambda p: p.update({"coverage": "complete"}),
    lambda p: p["coverage"].update({"filter_applied": False}),
    lambda p: p["coverage"].update({"loading_complete": False}),
    lambda p: p["coverage"].update({"reached_last_page": False}),
    lambda p: p["coverage"].update({"has_next_page": True}),
    lambda p: p["coverage"].update({"filter_range": ["2026-12-12", "2026-12-21"]}),
    lambda p: p["coverage"].update({"requested_range": ["2026-12-11", "2026-12-21"]}),
    lambda p: p["coverage"].update({"unexplained_warnings": ["partial_dom"]}),
    lambda p: p["coverage"].update({"errors": ["page2_timeout"]}),
    lambda p: p["coverage"].update({"pages": []}),
    lambda p: p["coverage"].update({"empty_confirmed": True}),  # 非空记录
    # 页码不连续：页号跳跃
    lambda p: p["coverage"]["pages"][0].update({"page_no": 2}),
    # 游标链断裂 / 重复游标 / 末页 next_cursor 非空
    lambda p: p["coverage"]["pages"][0].update({"next_cursor": "wrong-cursor"}),
    lambda p: p["coverage"]["pages"][-1].update({"next_cursor": "cursor:extra"}),
    lambda p: p["coverage"]["pages"][0].update({"status": "partial_error"}),
    # 页内计数不守恒：卡片 10 张只解析 5 张
    lambda p: p["coverage"]["pages"][0].update({"card_count": 10}),
    lambda p: p["coverage"]["pages"][0].update({"kept_count": 99}),
    lambda p: p["coverage"]["pages"][0].update({"parsed_count": "x"}),
    lambda p: p["coverage"]["pages"][0].update({"page_cursor": ""}),
    lambda p: p["coverage"].update({"filtered_out_count": 5}),
])
def test_incomplete_or_adversarial_coverage_fails_deterministically(mutate):
    # 构造两页合成记录，使多页游标链相关断言生效
    recs = [
        make_rec(0, page_no=1, order_id="990000000000000101"),
        make_rec(1, page_no=1, order_id="990000000000000102"),
        make_rec(0, page_no=2, order_id="990000000000000103"),
        make_rec(1, page_no=2, order_id="990000000000000104"),
    ]
    base = build_envelope(recs)
    # 手动修正第二页游标链
    base["coverage"]["pages"][0]["next_cursor"] = "cursor-2"
    p = copy.deepcopy(base)
    mutate(p)
    # 验证本用例确实属于“若解析器只透传则核心会误通过”的对抗形态（除 pages=[] 外）
    if isinstance(p.get("coverage"), dict) and p["coverage"].get("pages") != []:
        assert _would_fool_naive_core_check_if_parser_lax(p)
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(p), platform="p", account="a")


def test_coverage_cursor_duplicate_and_record_page_mismatch():
    recs = [
        make_rec(0, page_no=1, order_id="990000000000000101"),
        make_rec(0, page_no=2, order_id="990000000000000102"),
        make_rec(1, page_no=3, order_id="990000000000000103"),
    ]
    base = build_envelope(recs)

    q = copy.deepcopy(base)
    q["coverage"]["pages"][1]["page_cursor"] = q["coverage"]["pages"][0]["page_cursor"]
    q["coverage"]["pages"][0]["next_cursor"] = q["coverage"]["pages"][1]["page_cursor"]
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(q), platform="p", account="a")

    q2 = copy.deepcopy(base)
    q2["records"][2]["page_no"] = 2  # 第三页记录伪装成第二页
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(q2), platform="p", account="a")

    # 跳页 [1, 3]
    q3 = copy.deepcopy(base)
    q3["coverage"]["pages"][1]["page_no"] = 3
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(q3), platform="p", account="a")


def test_order_id_19_digit_string_preserved_int_rejected_missing_warns():
    big_id = "100200300400500678"  # 19 位虚构纯数字订单号
    recs = [
        make_rec(0, order_id=big_id),
        make_rec(1, order_id=None),
        make_rec(2, order_id=""),
    ]
    res = tbo.parse(to_bytes(build_envelope(recs)), platform="p", account="a")
    assert res.observations[0].platform_record_id == big_id
    assert isinstance(res.observations[0].platform_record_id, str)
    for o in res.observations[1:]:
        assert o.platform_record_id is None
        assert "missing_platform_record_id:order_id" in o.parse_warnings
    # 缺失 ID 时回退身份键依赖 evidence_ref+raw_location，raw_location 各自稳定
    k1 = compute_identity_key("p", "a", "order", None,
                              evidence_ref="ev1", raw_location=res.observations[1].raw_location)
    k2 = compute_identity_key("p", "a", "order", None,
                              evidence_ref="ev1", raw_location=res.observations[2].raw_location)
    assert k1 != k2

    for bad in (123456789012345678, 19, 12.0, True, ["id"]):
        p = build_envelope([make_rec(0)])
        p["records"][0]["order_id"] = bad
        with pytest.raises(ParseFailure, match="type_error:order_id"):
            tbo.parse(to_bytes(p), platform="p", account="a")


@pytest.mark.parametrize("good_val,expected_zero", [
    (0, True), (1, False), (6650, False), (123456, False),
])
def test_amount_valid_int_and_zero_tag(good_val, expected_zero):
    p = build_envelope([make_rec(0, amount=good_val)])
    o = tbo.parse(to_bytes(p), platform="p", account="a").observations[0]
    assert o.normalized_fields["display_amount_minor"] == good_val
    assert o.raw_fields["is_zero_paid"] is expected_zero
    assert o.field_confidence["display_amount_minor"] == 1.0


@pytest.mark.parametrize("bad_val", [
    12.5, 1990.0, "1990", "19.90", True, False, -1, [100], {"yuan": 19},
])
def test_amount_wrong_type_or_negative_parse_failure(bad_val):
    p = build_envelope([make_rec(0)])
    p["records"][0]["display_amount_minor"] = bad_val
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(p), platform="p", account="a")


def test_amount_missing_and_wrong_amount_basis():
    p = build_envelope([make_rec(0)])
    p["records"][0]["display_amount_minor"] = None
    o = tbo.parse(to_bytes(p), platform="p", account="a").observations[0]
    assert o.normalized_fields["display_amount_minor"] is None
    assert "missing_field:display_amount_minor" in o.parse_warnings

    p2 = build_envelope([make_rec(0)])
    p2["records"][0]["amount_basis"] = "goods_total_from_unit_price"
    with pytest.raises(ParseFailure):
        tbo.parse(to_bytes(p2), platform="p", account="a")


def test_ordered_at_date_precision_and_timezones_independent_of_system_tz(monkeypatch):
    old_tz = os.environ.get("TZ")
    try:
        monkeypatch.setenv("TZ", "UTC")
        if hasattr(time, "tzset"):
            time.tzset()
        # UTC 16:00 即次日 Asia/Shanghai 00:00，按上海时区折算边界日
        utc_range = ("2026-12-09T16:00:00+00:00", "2026-12-20T16:00:00+00:00")
        assert tbo.local_day_bounds(*utc_range) == ("2026-12-10", "2026-12-21")
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        if hasattr(time, "tzset"):
            time.tzset()

    # 非午夜边界对日精度列表不可证明
    with pytest.raises(ValueError):
        tbo.local_day_bounds("2026-12-10T12:00:00+08:00", "2026-12-11")

    # ordered_at 仅日期时原样保留 YYYY-MM-DD，不补造秒级时间
    p = build_envelope([make_rec(0, day="2026-12-15")])
    o = tbo.parse(to_bytes(p), platform="p", account="a").observations[0]
    assert o.normalized_fields["ordered_at"] == "2026-12-15"
    assert o.raw_fields["date_only_order_time"] is True
    assert "date_only_order_time" in o.parse_warnings
    res = tbo.parse(to_bytes(p), platform="p", account="a")
    assert _integrity_problems(
        res, range_start=R[0], range_end=R[1], source_type="order") == []

    # 自带时间保留秒级时间且无 date_only 警告
    pt = build_envelope([make_rec(0)])
    pt["records"][0]["ordered_at"] = "2026-12-15 13:04:05"
    pt["records"][0]["date_only_order_time"] = False
    ot = tbo.parse(to_bytes(pt), platform="p", account="a").observations[0]
    assert ot.normalized_fields["ordered_at"] == "2026-12-15 13:04:05"
    assert "date_only_order_time" not in ot.parse_warnings

    for bad_day in ("2026-02-30", "2026/12/15", "not-a-date", 20261215):
        pb = build_envelope([make_rec(0)])
        pb["records"][0]["ordered_at"] = bad_day
        with pytest.raises(ParseFailure):
            tbo.parse(to_bytes(pb), platform="p", account="a")

    pm = build_envelope([make_rec(0)])
    pm["records"][0]["ordered_at"] = None
    om = tbo.parse(to_bytes(pm), platform="p", account="a").observations[0]
    assert om.normalized_fields["ordered_at"] is None
    assert "missing_field:ordered_at" in om.parse_warnings


@pytest.mark.parametrize("raw_status,expected,warn", [
    ("交易成功", "paid", False),
    ("卖家已发货", "paid", False),
    ("等待买家收货", "paid", False),
    ("等待买家付款", "unpaid", False),
    ("交易关闭", "cancelled", False),
    ("支付失败", "pay_failed", False),
    ("付款失败", "pay_failed", False),
    ("某未见过的新状态", "unknown", True),
    ("退款/售后", "unknown", True),      # 按钮文案不识别为退款
    ("退款成功", "unknown", True),       # 本解析器只产出 order，不推断退款
    ("", "unknown", True),
    (None, "unknown", True),
])
def test_chinese_status_mapping_and_refund_button_not_refund(raw_status, expected, warn):
    p = build_envelope([make_rec(0, status_raw=raw_status)])
    o = tbo.parse(to_bytes(p), platform="p", account="a").observations[0]
    assert o.record_type == "order"
    assert o.normalized_fields["order_status"] == expected
    assert ("unknown_order_status" in o.parse_warnings) is warn
    if expected in EXCLUDED_ORDER_STATUSES:
        assert expected in {"cancelled", "unpaid", "pay_failed"}

    # 枚举排除集语义不变：paid 不在排除集
    assert "paid" not in EXCLUDED_ORDER_STATUSES


def test_missing_fields_explicit_unknown_and_type_errors():
    p = build_envelope([make_rec(0, merchant=None, product=None, status_raw=None)])
    o = tbo.parse(to_bytes(p), platform="p", account="a").observations[0]
    assert o.normalized_fields["merchant"] == "unknown"
    assert o.normalized_fields["product"] == "unknown"
    assert o.normalized_fields["order_status"] == "unknown"
    assert "missing_field:merchant" in o.parse_warnings
    assert "missing_field:product" in o.parse_warnings
    assert o.field_confidence["merchant"] == 0.0

    for field, bad in (("merchant", 123), ("product", ["x"]),
                       ("order_status_raw", 99)):
        pb = build_envelope([make_rec(0)])
        pb["records"][0][field] = bad
        with pytest.raises(ParseFailure):
            tbo.parse(to_bytes(pb), platform="p", account="a")


def test_raw_fields_whitelist_no_pii_html_cookie_or_link_leak():
    rec = make_rec(0)
    rec.update({
        "recipient_name": "虚构收件人张三",
        "shipping_address": "虚构省虚构市幸福路99号",
        "mobile_phone": "13812345678",
        "cookie": "cookie2=verysecretcookievalue",
        "outer_html": "<div class='trade-bought-list-order-container'>PII</div>",
        "detail_href": "https://trade.tmall.com/detail/orderDetail.htm?bizOrderId=999999999999999999&token=SECRET",
        "biz_order_id": "999999999999999999",
        "link_key": "tok-secret-link",
        "card_text": "整卡 innerText 含收件地址与手机号 13812345678",
        "price_blocks": [{"text": "￥999"}],
        "item_titles": ["附带链接键"],
    })
    raw_bytes = to_bytes(build_envelope([rec]))
    # raw_bytes 本身可能含伪造测试注入的脏键，但解析后的 raw_fields / normalized_fields 必须完全剥离
    result = tbo.parse(raw_bytes, platform="p", account="a")
    o = result.observations[0]
    serialized = json.dumps(
        {"raw_fields": o.raw_fields, "normalized_fields": o.normalized_fields},
        ensure_ascii=False,
    )
    for leak in (
        "recipient_name", "虚构收件人张三", "shipping_address", "幸福路99号",
        "mobile_phone", "13812345678", "cookie", "verysecretcookievalue",
        "outer_html", "<div", "trade-bought-list-order-container",
        "detail_href", "https://", "token=SECRET", "biz_order_id",
        "link_key", "card_text", "price_blocks", "item_titles", "￥999",
    ):
        assert leak not in serialized
    assert set(o.normalized_fields) == {
        "merchant", "product", "ordered_at", "display_amount_minor", "order_status",
    }
