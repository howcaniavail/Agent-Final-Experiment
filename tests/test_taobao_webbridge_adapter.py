"""淘宝 WebBridge 隔离适配器合成测试（M7）。

全部 transport 均为 fake：不访问真实浏览器、WebBridge 端口或真实账户；
所有订单号（99 开头号段）、商户、商品、金额、电话与地址均为虚构；
私有诊断目录一律使用 tmp_path，绝不写入 local-private。
"""
from __future__ import annotations

import copy
import json
import stat
from pathlib import Path

import pytest

from bookkeeper.adapters.base import AdapterError, CaptureRequest, OrderCaptureAdapter
from bookkeeper.adapters.taobao_webbridge import (
    TaobaoWebBridgeAdapter,
    _parse_price_real_text,
)
from bookkeeper.config import Profile
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import (
    _gap_reason,
    get_or_create_capture,
    run_capture,
)
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.parsers import taobao_order
from bookkeeper.services.rules import load_registry
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    _integrity_problems,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "taobao_order"

R_START = "2026-12-10"
R_END = "2026-12-21"
F_START = "2026-12-10"
F_END = "2026-12-21"


def make_card_html(*, oid: str | None = "990000000000000101",
                   day: str = "2026-12-15",
                   merchant: str = "虚构文具店",
                   titles: tuple[str, ...] = ("合成商品A",),
                   amount_text: str = "实付款￥23.45",
                   status: str = "卖家已发货",
                   include_price_real: bool = True,
                   extra_html: str = "") -> str:
    oid_part = (
        f'<span class="shopInfoOrderId--x">订单号: {oid}</span>' if oid else ""
    )
    titles_html = "".join(
        f'<div class="itemRow"><span class="titleText--t">{t}</span></div>'
        for t in titles
    )
    real_html = (
        f'<span class="priceReal--pr">{amount_text}</span>'
        if include_price_real else ""
    )
    return (
        f'<div class="trade-bought-list-order-container--abc">'
        f'<span class="shopInfoOrderTime--t">{day}</span>'
        f'<div class="shopInfoNameContainer--c">'
        f'<span class="shopInfoName--n">{merchant}</span></div>'
        f'{oid_part}'
        f'<span class="shopInfoStatus--s">{status}</span>'
        f'{titles_html}'
        f'<div class="trade-bought-col-order-payment--p">{real_html}</div>'
        f'{extra_html}'
        f'</div>'
    )


def make_page(page_no: int, cards: list[str], *,
              has_next_page: bool = False,
              is_last_page: bool = True,
              still_loading: bool = False,
              ready_state: str = "complete",
              dom_count: int | None = None,
              parse_status: str = "ok",
              errors: list | None = None,
              warnings: list | None = None,
              empty_text_matched: bool = False,
              page_cursor: str | None = None,
              next_cursor: str | None = None) -> dict:
    cursor = page_cursor if page_cursor is not None else f"cursor-{page_no}"
    if next_cursor is None and has_next_page:
        next_cursor = f"cursor-{page_no + 1}"
    return {
        "page_no": page_no,
        "page_cursor": cursor,
        "next_cursor": next_cursor,
        "has_next_page": has_next_page,
        "is_last_page": is_last_page,
        "still_loading": still_loading,
        "ready_state": ready_state,
        "card_count_dom": len(cards) if dom_count is None else dom_count,
        "cards_html": list(cards),
        "parse_status": parse_status,
        "errors": list(errors) if errors is not None else [],
        "warnings": list(warnings) if warnings is not None else [],
        "empty_text_matched": empty_text_matched,
        "url_origin_path": "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm",
    }


def make_result(pages: list[dict], **overrides) -> dict:
    result = {
        "login_status": "LOGGED_IN",
        "filter_applied": True,
        "filter_range": [F_START, F_END],
        "pages": pages,
        "warnings": [],
        "errors": [],
        "unexplained_warnings": [],
        "hit_page_limit": False,
        "timed_out": False,
        "complete": True,  # 上游自报 complete=true，适配器不得盲信
    }
    result.update(overrides)
    return result


class FakeTransport:
    """记录调用参数与次数的纯内存 fake transport。"""

    def __init__(self, result: dict | None = None, exc: Exception | None = None,
                 hook=None) -> None:
        self.result = result
        self.exc = exc
        self.hook = hook
        self.calls: list[dict] = []

    def collect(self, **kwargs):
        self.calls.append(kwargs)
        if self.hook is not None:
            self.hook(kwargs)
        if self.exc is not None:
            raise self.exc
        return copy.deepcopy(self.result)


def make_request(start: str = R_START, end: str = R_END,
                 local_uuid: str = "cap-synth-0001") -> CaptureRequest:
    return CaptureRequest(
        source_id="taobao", account_id="acc-synth-1",
        batch_key="batch-synth-1", range_start=start, range_end=end,
        local_uuid=local_uuid, request_hash="deadbeef" * 8,
        overlap_policy={"days": 1},
    )


def make_adapter(tmp_path, transport, **kwargs) -> TaobaoWebBridgeAdapter:
    return TaobaoWebBridgeAdapter(
        transport=transport,
        private_dir=tmp_path / "private_taobao",
        **kwargs,
    )


def assert_private_perms(private_dir: Path) -> list[Path]:
    assert stat.S_IMODE(private_dir.stat().st_mode) == 0o700
    files = [p for p in private_dir.iterdir() if p.is_file()]
    assert files, "expected private diagnostic files"
    for f in files:
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    return files


# ---------------------------------------------------------------------------
# 1. 完整单页 / 多页正常路径
# ---------------------------------------------------------------------------

def test_protocol_and_complete_single_page_success(tmp_path):
    cards = [
        make_card_html(oid="990000000000000101", day="2026-12-10", amount_text="实付款￥10.00"),
        make_card_html(oid="990000000000000102", day="2026-12-15", amount_text="实付款￥66.50"),
        make_card_html(oid="990000000000000103", day="2026-12-20", amount_text="实付款￥1,234.05"),
    ]
    fake = FakeTransport(make_result([make_page(1, cards)]))
    adapter = make_adapter(tmp_path, fake)
    assert callable(adapter.capture)  # 结构化满足 OrderCaptureAdapter.capture 协议

    raw = adapter.capture(make_request())
    assert raw.capture_id == "cap-synth-0001"
    assert raw.local_uuid == "cap-synth-0001"
    assert raw.source_record_count is None  # 页面无权威总笔数
    assert raw.source_total_minor is None
    assert raw.warnings == []
    assert raw.observed_range_start == R_START and raw.observed_range_end == R_END

    payload = json.loads(raw.raw_bytes.decode("utf-8"))
    assert payload["declared_count"] == 3
    assert payload["warnings"] == []
    assert payload["range"] == [R_START, R_END]
    amounts = [r["display_amount_minor"] for r in payload["records"]]
    assert amounts == [1000, 6650, 123405]

    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="acc-1")
    assert _integrity_problems(
        parsed, range_start=R_START, range_end=R_END, source_type="order") == []
    assert_private_perms(tmp_path / "private_taobao")


def test_complete_multi_page_cursors_counts_and_locations(tmp_path):
    p1 = make_page(1, [
        make_card_html(oid="990000000000000201", day="2026-12-18"),
        make_card_html(oid="990000000000000202", day="2026-12-17"),
    ], has_next_page=True, is_last_page=False)
    p2 = make_page(2, [
        make_card_html(oid="990000000000000203", day="2026-12-15"),
    ], has_next_page=True, is_last_page=False)
    p3 = make_page(3, [
        make_card_html(oid="990000000000000204", day="2026-12-12"),
        make_card_html(oid="990000000000000205", day="2026-12-10"),
    ], has_next_page=False, is_last_page=True, next_cursor=None)
    fake = FakeTransport(make_result([p1, p2, p3], max_page_num_seen=999))
    adapter = make_adapter(tmp_path, fake)

    raw = adapter.capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="acc-1")
    assert raw.source_record_count is None
    assert parsed.declared_count == 5 and len(parsed.observations) == 5
    assert parsed.declared_range == [R_START, R_END]
    assert [o.raw_location for o in parsed.observations] == [
        "page:1:record:0", "page:1:record:1", "page:2:record:0",
        "page:3:record:0", "page:3:record:1",
    ]
    assert [o.platform_record_id for o in parsed.observations] == [
        "990000000000000201", "990000000000000202", "990000000000000203",
        "990000000000000204", "990000000000000205",
    ]
    assert _integrity_problems(
        parsed, range_start=R_START, range_end=R_END, source_type="order") == []
    assert fake.calls[0]["start_day"] == F_START
    assert fake.calls[0]["end_day"] == F_END


# ---------------------------------------------------------------------------
# 2 & 3. 部分页、自报全区间、页码/游标/筛选/加载/警告异常全部阻断
# ---------------------------------------------------------------------------

def test_probe_style_first_5_cards_self_declared_complete_blocked(tmp_path):
    # 复刻探针场景：DOM 有 30 个容器，仅截断抽取前 5 条，分页最大页码 193
    five = [make_card_html(oid=f"9900000000000003{i:02d}", day="2026-12-19")
            for i in range(5)]
    page = make_page(1, five, has_next_page=True, is_last_page=False, dom_count=30)
    fake = FakeTransport(make_result([page], max_page_num_seen=193))
    with pytest.raises(AdapterError) as ei:
        make_adapter(tmp_path, fake).capture(make_request())
    assert ei.value.failure_scope == "source_range"
    assert_private_perms(tmp_path / "private_taobao")

    # 变体：card_count_dom 谎报为 5，但仍有下一页 → 仍被拦截
    page2 = make_page(1, five, has_next_page=True, is_last_page=True, dom_count=5)
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, FakeTransport(make_result([page2]))).capture(make_request())

    # 变体：无下一页标志但 DOM 容器 30 > 抽取 5 → 被 dom_card_count_mismatch 拦截
    page3 = make_page(1, five, has_next_page=False, is_last_page=True, dom_count=30)
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, FakeTransport(make_result([page3]))).capture(make_request())


@pytest.mark.parametrize("pages_mod", [
    # 最后一页存在下一页
    lambda ps: ps[-1].update({"has_next_page": True, "is_last_page": True}),
    lambda ps: ps[-1].update({"has_next_page": False, "is_last_page": False}),
    # 页码跳跃 [1, 2, 4]
    lambda ps: ps[2].update({"page_no": 4}),
    # 页码从 0 或 2 开始
    lambda ps: ps[0].update({"page_no": 2}),
    # 中间页自称末页却又取了下一页（分页状态矛盾）
    lambda ps: ps[0].update({"has_next_page": False, "is_last_page": True}),
])
def test_pagination_inconsistencies_blocked(tmp_path, pages_mod):
    ps = [
        make_page(1, [make_card_html(oid="990000000000000101", day="2026-12-18")],
                  has_next_page=True, is_last_page=False),
        make_page(2, [make_card_html(oid="990000000000000102", day="2026-12-15")],
                  has_next_page=True, is_last_page=False),
        make_page(3, [make_card_html(oid="990000000000000103", day="2026-12-12")],
                  has_next_page=False, is_last_page=True, next_cursor=None),
    ]
    # 页码跳跃测试需要让游标链先对上（只改 page_no）
    ps[2]["page_cursor"] = "cursor-3"
    pages_mod(ps)
    fake = FakeTransport(make_result(ps))
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(make_request())


@pytest.mark.parametrize("cursor_mutator", [
    lambda p1, p2: p2.update({"page_cursor": "cursor-99"}),      # 游标与上页 next 不接
    lambda p1, p2: p2.update({"page_cursor": p1["page_cursor"]}),  # 游标重复（分页死循环）
    lambda p1, p2: p1.update({"next_cursor": None}),               # 非末页缺游标
])
def test_page_cursor_chain_broken_blocked(tmp_path, cursor_mutator):
    p1 = make_page(1, [make_card_html(oid="990000000000000101")],
                   has_next_page=True, is_last_page=False)
    p2 = make_page(2, [make_card_html(oid="990000000000000102")],
                   has_next_page=False, is_last_page=True)
    cursor_mutator(p1, p2)
    fake = FakeTransport(make_result([p1, p2]))
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(make_request())


def test_max_pages_safety_cap_blocks(tmp_path):
    p1 = make_page(1, [make_card_html(oid="990000000000000101")],
                   has_next_page=True, is_last_page=False)
    p2 = make_page(2, [make_card_html(oid="990000000000000102")],
                   has_next_page=False, is_last_page=True)
    # 即使第 2 页自报末页，只要页数达到 max_pages 上限也一律失败
    fake = FakeTransport(make_result([p1, p2], hit_page_limit=False))
    with pytest.raises(AdapterError, match="reached_max_pages_safety_cap|page_number"):
        make_adapter(tmp_path, fake, max_pages=2).capture(make_request())

    fake2 = FakeTransport(make_result([p1, p2], hit_page_limit=True))
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake2, max_pages=10).capture(make_request())


@pytest.mark.parametrize("mutator", [
    lambda r: r.update({"filter_applied": False}),
    lambda r: r.update({"filter_range": ["2026-12-11", F_END]}),       # 实际筛选区间不符
    lambda r: r.update({"filter_range": None}),
    lambda r: r.update({"filter_range_exact": ["2026-12-10", "2026-12-20"]}),
    lambda r: r.update({"still_loading": True}),
    lambda r: r["pages"][0].update({"still_loading": True}),           # 仍在加载
    lambda r: r["pages"][0].update({"ready_state": "interactive"}),    # DOM 未加载完
    lambda r: r["pages"][0].update({"warnings": ["selector_fallback_used"]}),
    lambda r: r.update({"warnings": ["unexpected_banner_text"]}),      # 未解释警告
    lambda r: r.update({"unexplained_warnings": ["mystery"]}),
    lambda r: r.update({"errors": ["http_error"]}),
    lambda r: r["pages"][0].update({"errors": ["partial_card_error"]}),
    lambda r: r["pages"][0].update({"parse_status": "partial"}),
    lambda r: r.update({"timed_out": True}),
    lambda r: r.update({"pages": []}),
])
def test_filter_loading_warnings_partial_never_return_capture(tmp_path, mutator):
    cards = [make_card_html(oid="990000000000000101"), make_card_html(oid="990000000000000102")]
    r = make_result([make_page(1, cards)])
    mutator(r)
    fake = FakeTransport(r)
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(make_request())
    # 没有任何 RawCapture 返回，双游标不可能经本适配器返回值推进


def test_partial_page_card_field_failure_blocks_whole_batch(tmp_path):
    good = make_card_html(oid="990000000000000101", day="2026-12-15")
    bad_amount = make_card_html(
        oid="990000000000000102", day="2026-12-16",
        amount_text="实付款￥--",
    )
    bad_date = make_card_html(
        oid="990000000000000103", day="2026-02-30",
    )
    no_price_in_pay_col = make_card_html(
        oid="990000000000000104", include_price_real=False,
        extra_html='<div class="trade-price-container">商品总价￥99.00</div>',
    )
    for bad_card in (bad_amount, bad_date, no_price_in_pay_col):
        fake = FakeTransport(make_result([
            make_page(1, [good], has_next_page=True, is_last_page=False),
            make_page(2, [bad_card], has_next_page=False, is_last_page=True),
        ]))
        with pytest.raises(AdapterError) as ei:
            make_adapter(tmp_path, fake).capture(make_request())
        assert "page_field_parse_failed" in str(ei.value)
        # 公共异常文本不得泄露订单号或金额原文
        assert "990000000000000" not in str(ei.value)
        assert "99.00" not in str(ei.value)


def test_missing_order_time_blocks_because_range_membership_unprovable(tmp_path):
    card_no_time = make_card_html().replace(
        '<span class="shopInfoOrderTime--t">2026-12-15</span>', "")
    fake = FakeTransport(make_result([make_page(1, [card_no_time])]))
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(make_request())


# ---------------------------------------------------------------------------
# 4. 登录与验证状态：绝不返回空记录、绝不自动处理验证
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", [
    "NEED_VERIFY", "NEED_LOGIN", "UNKNOWN", "SOME_UNRECOGNIZED_STATE",
])
def test_login_states_raise_non_retryable_auth_error_no_empty_capture(tmp_path, status):
    # 即使 transport 偷偷带了卡片，非 LOGGED_IN 也必须拒绝
    r = make_result(
        [make_page(1, [make_card_html()])], login_status=status)
    fake = FakeTransport(r)
    adapter = make_adapter(tmp_path, fake)
    with pytest.raises(AdapterError) as ei:
        adapter.capture(make_request())
    exc = ei.value
    assert "login" in str(exc) and "auth" in str(exc)
    assert exc.retryable is False
    assert exc.failure_scope == "source_range"
    assert _gap_reason(exc) == "auth_expired"  # capture.py 缺口分类契约
    assert len(fake.calls) == 1               # 不自动重试、不自动点击滑块/短信
    assert_private_perms(tmp_path / "private_taobao")


# ---------------------------------------------------------------------------
# 5. 空区间确认 vs 空正文/失败不解释为零支出
# ---------------------------------------------------------------------------

def test_confirmed_empty_interval_returns_empty_declared(tmp_path):
    p = make_page(1, [], has_next_page=False, is_last_page=True, empty_text_matched=True)
    fake = FakeTransport(make_result([p]))
    raw = make_adapter(tmp_path, fake).capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    assert raw.source_record_count is None
    assert parsed.observations == []
    assert parsed.declared_count == 0
    assert parsed.empty_declared is True
    assert _integrity_problems(
        parsed, range_start=R_START, range_end=R_END, source_type="order") == []


def test_unconfirmed_empty_or_blank_body_never_treated_as_zero_spend(tmp_path):
    # 0 容器但无确认空文案（空正文 / 页面白屏 / 改版）
    p_blank = make_page(1, [], has_next_page=False, is_last_page=True, empty_text_matched=False)
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, FakeTransport(make_result([p_blank]))).capture(make_request())

    # 筛选区间下有卡片但全部被区间过滤排除 → 筛选语义矛盾，不得当空区间
    out_card = make_card_html(day="2027-01-01")
    p_out = make_page(1, [out_card], empty_text_matched=False)
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, FakeTransport(make_result([p_out]))).capture(make_request())

    # transport 异常 / 超时也不得返回空结果
    fake_exc = FakeTransport(exc=TimeoutError("read timeout cookie=supersecret"))
    with pytest.raises(AdapterError) as ei:
        make_adapter(tmp_path, fake_exc).capture(make_request())
    assert "supersecret" not in str(ei.value)
    assert ei.value.retryable is True


# ---------------------------------------------------------------------------
# 6 & 7. 订单号字符串 / 缺失警告；实付款金额口径与 0 元 / 非法金额
# ---------------------------------------------------------------------------

def test_order_id_string_and_missing_and_biz_mismatch(tmp_path):
    cards = [
        make_card_html(oid="100000000000000001", day="2026-12-15"),  # 20 位边界也保持字符串
        make_card_html(oid="000000000000000077", day="2026-12-15"),  # 前导零保留
        make_card_html(oid=None, day="2026-12-15"),                  # 缺失订单号
    ]
    raw = make_adapter(tmp_path, FakeTransport(
        make_result([make_page(1, cards)]))).capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    assert parsed.observations[0].platform_record_id == "100000000000000001"
    assert parsed.observations[1].platform_record_id == "000000000000000077"
    assert parsed.observations[2].platform_record_id is None
    assert "missing_platform_record_id:order_id" in parsed.observations[2].parse_warnings

    # 列表订单号与详情链接 bizOrderId 不一致 → 身份歧义阻断
    mismatched = make_card_html(
        oid="990000000000000101",
        extra_html='<a href="https://trade.tmall.com/detail/orderDetail.htm?bizOrderId=990000000000000999">详情</a>',
    )
    with pytest.raises(AdapterError) as ei:
        make_adapter(tmp_path, FakeTransport(
            make_result([make_page(1, [mismatched])]))).capture(make_request())
    assert "990000000000000" not in str(ei.value)
    assert "http" not in str(ei.value)


@pytest.mark.parametrize("raw_text,expected_minor", [
    ("实付款￥0.01", 1),
    ("实付款 ￥0.00", 0),
    ("实付款￥66.5", 6650),
    ("实付款￥1,234.56", 123456),
    ("￥88", 8800),
])
def test_decimal_amount_conversion_exact(raw_text, expected_minor):
    assert _parse_price_real_text(raw_text) == expected_minor


@pytest.mark.parametrize("raw_text", [
    "实付款￥12.345",       # 超两位小数（分以下精度歧义，不静默四舍五入）
    "实付款￥1,2.00",       # 非法千分位
    "实付款￥19.90 或 ￥20.00",  # 同一 priceReal 内多个歧义金额
    "实付款￥abc",
    "实付款￥-5.00",
    "实付款",
])
def test_invalid_amount_strings_rejected(raw_text):
    with pytest.raises(Exception):
        _parse_price_real_text(raw_text)


def test_goods_total_or_unit_price_never_substituted_for_price_real(tmp_path):
    # payment 列 priceReal 缺失，仅有商品单价与商品总价汇总块
    html = (
        '<div class="trade-bought-list-order-container">'
        '<span class="shopInfoOrderTime">2026-12-15</span>'
        '<span class="shopInfoOrderId">订单号: 990000000000000101</span>'
        '<span class="titleText">商品一</span><span class="itemInfoColPrice">￥20.00</span>'
        '<span class="titleText">商品二</span><span class="itemInfoColPrice">￥30.00</span>'
        '<div class="trade-price-container">商品总价￥50.00</div>'
        '<div class="trade-bought-col-order-payment"><span>含运费￥5.00</span></div>'
        '</div>'
    )
    fake = FakeTransport(make_result([make_page(1, [html])]))
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(make_request())


def test_ambiguous_price_real_elements_block(tmp_path):
    card = make_card_html().replace(
        '<div class="trade-bought-col-order-payment--p"><span class="priceReal--pr">实付款￥23.45</span></div>',
        '<div class="trade-bought-col-order-payment--p">'
        '<span class="priceReal--pr">实付款￥23.45</span>'
        '<span class="priceReal--pr2">实付款￥99.00</span></div>',
    )
    fake = FakeTransport(make_result([make_page(1, [card])]))
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(make_request())


# ---------------------------------------------------------------------------
# 8. 多商品、推荐流价格与标题隔离、商户容器重复命中隔离（合成 HTML 夹具）
# ---------------------------------------------------------------------------

def test_fixture_multi_item_recommendation_and_merchant_isolation(tmp_path):
    html = (FIXTURES / "card_multi_item_recommendation.html").read_text(encoding="utf-8")
    raw = make_adapter(tmp_path, FakeTransport(
        make_result([make_page(1, [html])]))).capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    o = parsed.observations[0]
    assert o.normalized_fields["merchant"] == "虚构星河文具店"
    assert o.normalized_fields["product"] == "合成商品·星际笔记本 | 合成商品·月球中性笔"
    assert o.normalized_fields["display_amount_minor"] == 6650  # 非单价累加 90，非推荐 8888
    assert o.normalized_fields["order_status"] == "paid"
    assert o.record_type == "order"
    assert o.platform_record_id == "990000000000000001"
    assert "火星模型" not in json.dumps(o.raw_fields, ensure_ascii=False)
    assert "外层标题" not in json.dumps(o.raw_fields, ensure_ascii=False)


def test_fixture_zero_paid_and_bad_amount_no_fallback(tmp_path):
    zero_html = (FIXTURES / "card_zero_paid.html").read_text(encoding="utf-8")
    raw = make_adapter(tmp_path, FakeTransport(
        make_result([make_page(1, [zero_html])]))).capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    o = parsed.observations[0]
    assert o.normalized_fields["display_amount_minor"] == 0
    assert o.raw_fields["is_zero_paid"] is True

    bad_html = (FIXTURES / "card_bad_amount_no_fallback.html").read_text(encoding="utf-8")
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, FakeTransport(
            make_result([make_page(1, [bad_html])]))).capture(make_request())


# ---------------------------------------------------------------------------
# 9. 日期精度、左闭右开边界；任何区间外订单都使筛选结果失效
# ---------------------------------------------------------------------------

def test_date_precision_half_open_boundaries_and_private_audit(tmp_path):
    cards = [
        make_card_html(oid="990000000000000902", day="2026-12-10"),  # 左闭：保留
        make_card_html(oid="990000000000000903", day="2026-12-19"),  # 区间内：保留
        make_card_html(oid="990000000000000904", day="2026-12-20"),  # 右端前一天：保留
    ]
    fake = FakeTransport(make_result(
        [make_page(1, cards)],
        filter_range=[R_START, "2026-12-21"],
        filter_range_exact=[R_START, "2026-12-21"],
    ))
    adapter = make_adapter(tmp_path, fake)
    raw = adapter.capture(make_request(R_START, "2026-12-21"))
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")

    assert [o.platform_record_id for o in parsed.observations] == [
        "990000000000000902", "990000000000000903", "990000000000000904",
    ]
    assert [o.normalized_fields["ordered_at"] for o in parsed.observations] == [
        "2026-12-10", "2026-12-19", "2026-12-20",
    ]
    for o in parsed.observations:
        assert len(o.normalized_fields["ordered_at"]) == 10  # 未补造 T00:00:00
        assert o.raw_fields["date_only_order_time"] is True
        assert "date_only_order_time" in o.parse_warnings
    assert _integrity_problems(
        parsed, range_start=R_START, range_end="2026-12-21", source_type="order") == []

    audit_files = list((tmp_path / "private_taobao").glob("*_private_audit.json"))
    assert len(audit_files) == 1
    audit = json.loads(audit_files[0].read_text(encoding="utf-8"))
    assert audit["extracted_count"] == 3
    assert audit["included_count"] == 3
    assert audit["filtered_out_count"] == 0


def test_mixed_in_range_and_out_of_range_orders_fail_whole_capture(tmp_path):
    # 旧列表可能恰好包含部分区间内订单；本地过滤不能把该子集冒充完整区间。
    cards = [
        make_card_html(oid="990000000000000911", day="2026-12-10"),
        make_card_html(oid="990000000000000912", day="2026-12-19"),
        make_card_html(oid="990000000000000913", day="2026-12-21"),  # 右开边界
        make_card_html(oid="990000000000000914", day="2026-12-09"),
    ]
    fake = FakeTransport(make_result(
        [make_page(1, cards)],
        filter_range=[R_START, "2026-12-21"],
        filter_range_exact=[R_START, "2026-12-21"],
    ))
    with pytest.raises(AdapterError, match="filtered_result_contains_out_of_range_orders"):
        make_adapter(tmp_path, fake).capture(make_request(R_START, "2026-12-21"))

    private_dir = tmp_path / "private_taobao"
    assert not list(private_dir.glob("*_private_audit.json"))
    failed_files = list(private_dir.glob("*_failed.json"))
    assert len(failed_files) == 1
    diagnostic = json.loads(failed_files[0].read_text(encoding="utf-8"))
    assert diagnostic["failure_code"] == "filtered_result_contains_out_of_range_orders"


def test_utc_iso_range_converted_to_shanghai_local_days(tmp_path):
    # 2026-12-09T16:00:00Z = 上海 2026-12-10 00:00，右端同理为上海 12-21 00:00
    fake = FakeTransport(make_result([make_page(1, [make_card_html(day="2026-12-10")])]))
    req = make_request("2026-12-09T16:00:00+00:00", "2026-12-20T16:00:00+00:00")
    raw = make_adapter(tmp_path, fake).capture(req)
    payload = json.loads(raw.raw_bytes.decode("utf-8"))
    assert payload["coverage"]["filter_range"] == ["2026-12-10", "2026-12-21"]
    assert payload["range"] == [req.range_start, req.range_end]
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    assert _integrity_problems(
        parsed, range_start=req.range_start, range_end=req.range_end,
        source_type="order") == []


def test_non_midnight_range_bounds_rejected_conservatively(tmp_path):
    fake = FakeTransport(make_result([make_page(1, [make_card_html()])]))
    req = make_request("2026-12-10T08:00:00+08:00", "2026-12-21")
    with pytest.raises(AdapterError):
        make_adapter(tmp_path, fake).capture(req)


# ---------------------------------------------------------------------------
# 10. 中文状态映射、未知状态、退款按钮不触发退款（端到端卡片级）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status_text,expected", [
    ("交易成功", "paid"),
    ("卖家已发货", "paid"),
    ("等待买家收货", "paid"),
    ("等待买家付款", "unpaid"),
    ("交易关闭", "cancelled"),
    ("支付失败", "pay_failed"),
    ("页面新增文案XYZ", "unknown"),
])
def test_status_mapping_via_cards_and_refund_button(tmp_path, status_text, expected):
    cards = [
        make_card_html(status=status_text, extra_html='<button>退款/售后</button>'),
        make_card_html(oid="990000000000000102", status="交易成功",
                       extra_html='<button>退款/售后</button>'),
    ]
    raw = make_adapter(tmp_path, FakeTransport(
        make_result([make_page(1, cards)]))).capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    assert [o.record_type for o in parsed.observations] == ["order", "order"]
    assert [o.normalized_fields["order_status"] for o in parsed.observations] == [
        expected, "paid",
    ]
    if expected == "unknown":
        assert "unknown_order_status" in parsed.observations[0].parse_warnings
    for o in parsed.observations:
        assert o.normalized_fields["order_status"] != "refund"
        assert "退款" not in json.dumps(o.raw_fields, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 11. 时间预算与核心 run_capture 双游标对抗测试
# ---------------------------------------------------------------------------

class FakeClock:
    def __init__(self, values):
        self._values = list(values)
        self._i = 0

    def __call__(self):
        v = self._values[min(self._i, len(self._values) - 1)]
        self._i += 1
        return v


def test_time_budget_exceeded_blocks_capture(tmp_path):
    fake = FakeTransport(make_result([make_page(1, [make_card_html()])]))
    clock = FakeClock([100.0, 130.5])  # 超过 10s 时间预算
    adapter = make_adapter(tmp_path, fake, time_budget_seconds=10.0, clock=clock)
    with pytest.raises(AdapterError) as ei:
        adapter.capture(make_request())
    assert "time" in str(ei.value)


def _run_core_capture(conn, tmp_path, monkeypatch, transport):
    monkeypatch.setitem(
        PARSER_REGISTRY,
        (taobao_order.SOURCE_TYPE, taobao_order.PARSER_VERSION),
        taobao_order.parse,
    )
    adapter = make_adapter(tmp_path, transport)
    source = SourceConfig(
        source_id="taobao", account_id="acc-1", source_type="order",
        adapter=adapter, coverage_start="2026-12-01",
        parser_version=taobao_order.PARSER_VERSION,
    )
    ctx = RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence"),
        lock_dir=tmp_path / "locks",
        sources=[source],
    )
    batch_key = "batch-m7-adversarial"
    get_or_create_batch(conn, batch_key, "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key=batch_key, source_id="taobao", account_id="acc-1",
        range_start=R_START, range_end=R_END, capture_purpose="scheduled",
        parser_version=taobao_order.PARSER_VERSION,
    )
    return run_capture(conn, ctx, source, cid), cid


def test_core_run_capture_partial_page_never_advances_cursors(conn, tmp_path, monkeypatch):
    # 对抗场景：若适配器把首页 5 条当完整区间返回，核心会推进双游标；
    # 本测试验证真实适配器在适配器层直接抛错 → capture failed、游标不动、无观察入库。
    five = [make_card_html(oid=f"9900000000000007{i:02d}", day="2026-12-19")
            for i in range(5)]
    partial = make_result(
        [make_page(1, five, has_next_page=True, is_last_page=False, dom_count=30)])
    status, cid = _run_core_capture(
        conn, tmp_path, monkeypatch, FakeTransport(partial))
    assert status == "failed"
    cur = conn.execute(
        "SELECT capture_cursor, validated_cursor FROM source_cursor"
        " WHERE source_id='taobao' AND account_id='acc-1'"
    ).fetchone()
    assert cur is None or cur["validated_cursor"] is None
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    gap = conn.execute("SELECT reason, status FROM coverage_gap").fetchone()
    assert gap is not None and gap["status"] == "open"


def test_core_run_capture_complete_and_login_failure_paths(conn, tmp_path, monkeypatch):
    # 完整区间 → 采集与解析成功、游标推进（先在无历史开放缺口的干净来源上验证）
    monkeypatch.setitem(
        PARSER_REGISTRY, (taobao_order.SOURCE_TYPE, taobao_order.PARSER_VERSION),
        taobao_order.parse)
    cards = [make_card_html(oid="990000000000000111", day="2026-12-15")]
    ok_transport = FakeTransport(make_result([make_page(1, cards)]))
    adapter = make_adapter(tmp_path / "ok_case", ok_transport)
    source = SourceConfig(
        source_id="taobao", account_id="acc-ok", source_type="order",
        adapter=adapter, coverage_start=R_START,
        parser_version=taobao_order.PARSER_VERSION,
    )
    ctx = RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence_ok"),
        lock_dir=tmp_path / "locks_ok",
        sources=[source],
    )
    get_or_create_batch(conn, "batch-m7-ok", "weekly")
    cid, _ = get_or_create_capture(
        conn, batch_key="batch-m7-ok", source_id="taobao", account_id="acc-ok",
        range_start=R_START, range_end=R_END, capture_purpose="scheduled",
        parser_version=taobao_order.PARSER_VERSION,
    )
    assert run_capture(conn, ctx, source, cid) == "captured"
    cur = conn.execute(
        "SELECT validated_cursor FROM source_cursor"
        " WHERE source_id='taobao' AND account_id='acc-ok'"
    ).fetchone()
    assert cur is not None and cur["validated_cursor"] == R_END

    # 独立来源上跑登录失效 → auth_expired 缺口、validated_cursor 不推进、观察为 0
    src_login = SourceConfig(
        source_id="taobao", account_id="acc-login", source_type="order",
        adapter=make_adapter(tmp_path / "login_case", FakeTransport(
            make_result([], login_status="NEED_LOGIN"))),
        coverage_start="2026-12-01",
        parser_version=taobao_order.PARSER_VERSION,
    )
    ctx_login = RunContext(
        registry=load_registry(Profile.COURSE),
        evidence_store=EvidenceStore(tmp_path / "evidence_login"),
        lock_dir=tmp_path / "locks_login",
        sources=[src_login],
    )
    get_or_create_batch(conn, "batch-m7-login-fail", "weekly")
    cid_login, _ = get_or_create_capture(
        conn, batch_key="batch-m7-login-fail", source_id="taobao",
        account_id="acc-login", range_start=R_START, range_end=R_END,
        capture_purpose="scheduled", parser_version=taobao_order.PARSER_VERSION,
    )
    assert run_capture(conn, ctx_login, src_login, cid_login) == "failed"
    cur_login = conn.execute(
        "SELECT validated_cursor FROM source_cursor"
        " WHERE source_id='taobao' AND account_id='acc-login'"
    ).fetchone()
    assert cur_login is None or cur_login["validated_cursor"] is None
    assert conn.execute(
        "SELECT COUNT(*) c FROM coverage_gap WHERE reason='auth_expired'"
        " AND account_id='acc-login'"
    ).fetchone()["c"] == 1
    # 只有 acc-ok 那 1 条成功观察，登录失败未产生任何观察
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 1


# ---------------------------------------------------------------------------
# 12 & 13. 隐私、秘密不泄露、fixture 全合成
# ---------------------------------------------------------------------------

def test_privacy_raw_fields_and_exceptions_do_not_leak_pii_cookie_url_or_html(tmp_path):
    decoy_pii = (
        '<div class="receiverArea--x">收货人: 合成测试员，手机号 13900001111，'
        '收货地址：虚构市虚构区测试街 88 号</div>'
        '<a href="https://trade.taobao.com/detail/orderDetail.htm'
        '?bizOrderId=990000000000000101&amp;token=TOPSECRETTOKEN">查看</a>'
    )
    card = make_card_html(
        oid="990000000000000101",
        merchant="虚构隐私测试店",
        extra_html=decoy_pii,
    )
    page = make_page(1, [card])
    # transport 夹带秘密字段（真实 transport 绝不传，模拟被污染上游）
    page["cookie"] = "cookie2=COOKIEVALSECRET"
    page["body_innerText"] = "收件人 13900001111 13811112222 完整地址"
    r = make_result([page], cookie="session=ANOTHERSECRET")

    raw = make_adapter(tmp_path, FakeTransport(r)).capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    env_text = raw.raw_bytes.decode("utf-8")

    for secret in (
        "13900001111", "13811112222", "合成测试员", "测试街", "收货地址",
        "COOKIEVALSECRET", "ANOTHERSECRET", "TOPSECRETTOKEN",
        "cookie2=", "cookie", "<div", "<span", "outer_html", "detail_href",
        "trade-bought-list-order-container",
    ):
        assert secret.lower() not in env_text.lower(), f"leaked in envelope: {secret}"
        obs_json = json.dumps(
            {"raw": parsed.observations[0].raw_fields,
             "norm": parsed.observations[0].normalized_fields},
            ensure_ascii=False,
        )
        assert secret.lower() not in obs_json.lower()

    # 私有审计文件也不写 Cookie 或整卡 HTML（仅白名单统计与过滤计数审计）
    for f in assert_private_perms(tmp_path / "private_taobao"):
        content = f.read_text(encoding="utf-8")
        assert "COOKIEVALSECRET" not in content and "<div" not in content

    # 异常路径：transport 抛含秘密信息的异常 → 对外 AdapterError 消息完全脱敏
    secret_exc = RuntimeError(
        "POST https://buyertrade.taobao.com/x?cookie=COOKIEVALSECRET failed "
        "phone=13900001111 order=990000000000000101")
    with pytest.raises(AdapterError) as ei:
        make_adapter(tmp_path, FakeTransport(exc=secret_exc)).capture(make_request())
    msg = str(ei.value)
    for secret in ("COOKIEVALSECRET", "13900001111", "990000000000000101", "http"):
        assert secret not in msg
    # 失败诊断文件权限同样为 0600，目录 0700
    assert_private_perms(tmp_path / "private_taobao")


def test_transport_contract_no_hardcoded_paths_or_cookie_access_in_adapter_code():
    import inspect
    import bookkeeper.adapters.taobao_webbridge as mod
    src = inspect.getsource(mod)
    for forbidden in (
        "/root/.openclaw", ".openclaw/cookies", "keychain", "钥匙串读取",
        "playwright", "sync_playwright", "webdriver", "Chrome DevTools",
    ):
        assert forbidden not in src
    # 生产 transport 默认 session 非探针硬编码会话，且无历史硬编码 home 路径
    assert "/Users/" not in src


def test_all_fixture_files_are_synthetic_only():
    assert FIXTURES.is_dir()
    html_files = list(FIXTURES.glob("*.html"))
    assert len(html_files) >= 3
    for f in html_files:
        text = f.read_text(encoding="utf-8")
        # 夹具中虚构订单号统一使用 99 开头的号段
        import re
        ids = re.findall(r"\d{15,25}", text)
        assert ids, f"expected synthetic order id in {f.name}"
        assert all(i.startswith("99") for i in ids)


# ---------------------------------------------------------------------------
# TB-01 / TB-02：生产 WebBridgeHttpTransport 的本地 fake _call 测试
# （子类只覆盖 _call，不访问网络；transport.collect 的筛选、轮询、时钟与
# 游标追加逻辑全部真实执行）
# ---------------------------------------------------------------------------

from bookkeeper.adapters.taobao_webbridge import (  # noqa: E402
    JS_CLICK_NEXT_PAGE,
    JS_EXTRACT_PAGE,
    WebBridgeHttpTransport,
    _cards_fingerprint,
)


class ManualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def make_obs(cards: list[str], *, login: str = "LOGGED_IN",
             ready: str = "complete", loading: bool = False,
             active_no: int | None = 1, has_next: bool = False,
             empty: bool = False, sv: str | None = None,
             ev: str | None = None, has_filter: bool = True,
             has_btn: bool = True) -> dict:
    return {
        "login_status": login,
        "url_origin_path": "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm",
        "ready_state": ready,
        "card_count_dom": len(cards),
        "cards_html": list(cards),
        "still_loading": loading,
        "has_next_page": has_next,
        "is_last_page": not has_next,
        "active_page_no": active_no,
        "empty_text_matched": empty,
        "has_date_filter": has_filter,
        "query_button_found": has_btn,
        "filter_start_value": sv,
        "filter_end_value": ev,
    }


class FakeCallTransport(WebBridgeHttpTransport):
    """覆盖 _call 的生产 transport；所有响应由测试脚本回调提供。"""

    def __init__(self, *, on_extract, on_apply_filter=None, on_click_next=None,
                 on_open_filter=None, filter_timeout=4.0, page_load_timeout=3.0,
                 poll_interval=0.5, clock: ManualClock | None = None) -> None:
        self.clock = clock or ManualClock()
        super().__init__(
            filter_timeout_seconds=filter_timeout,
            page_load_timeout_seconds=page_load_timeout,
            poll_interval_seconds=poll_interval,
            page_wait_seconds=poll_interval,
            sleep=self.clock.advance,
            clock=self.clock,
        )
        self.on_extract = on_extract
        self.on_apply_filter = on_apply_filter
        self.on_click_next = on_click_next
        self.on_open_filter = on_open_filter
        self.calls_log: list[tuple[str, str]] = []
        self.filter_open_count = 0
        self.filter_apply_count = 0
        self.next_click_count = 0
        self.post_filter_extracts = 0

    def _call(self, action: str, args: dict) -> dict:
        if action == "navigate":
            self.calls_log.append(("navigate", "order_list"))
            return {"url": "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm"}
        if action != "evaluate":
            raise AssertionError(f"unexpected webbridge action: {action}")
        code = args["code"]
        if "// op:open_date_filter" in code:
            self.filter_open_count += 1
            if self.on_open_filter is None:
                return {"value": {"clicked": False, "reason": "not_configured"}}
            return {"value": self.on_open_filter()}
        if code == JS_APPLY_DATE_FILTER_MARKER_CODE or "// op:apply_date_filter" in code:
            self.filter_apply_count += 1
            assert self.on_apply_filter is not None
            return {"value": self.on_apply_filter(code)}
        if code == JS_CLICK_NEXT_PAGE or "// op:click_next_page" in code:
            self.next_click_count += 1
            if self.on_click_next is None:
                return {"value": {"clicked": False, "reason": "not_configured"}}
            return {"value": self.on_click_next()}
        if code == JS_EXTRACT_PAGE or "// op:extract_page" in code:
            self.calls_log.append(("evaluate", "extract_page"))
            return {"value": copy.deepcopy(self.on_extract())}
        raise AssertionError("unexpected evaluate JS code")


# 仅用于测试路由标记（脚本常量本身带有 // op: 前缀）
JS_APPLY_DATE_FILTER_MARKER_CODE = "\0unused"


def _base_prod_transport_kwargs():
    return dict(
        start_day=F_START, end_day=F_END,
        range_start=R_START, range_end=R_END,
        max_pages=20, time_budget_seconds=120.0,
    )


def test_tb01_no_date_control_stops_before_pagination(tmp_path):
    cards = [make_card_html()]
    obs = make_obs(cards, sv=None, ev=None, has_filter=False, has_btn=False)
    tr = FakeCallTransport(on_extract=lambda: obs)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is False
    assert result["filter_failure_reason"] == "no_date_filter_control"
    assert result["pages"] == [] and result["filter_range"] is None
    assert tr.filter_apply_count == 0 and tr.next_click_count == 0

    # 缺少查询按钮同样不执行筛选与翻页
    obs2 = make_obs(cards, sv=F_START, ev=F_END, has_filter=True, has_btn=False)
    tr2 = FakeCallTransport(on_extract=lambda: obs2)
    r2 = tr2.collect(**_base_prod_transport_kwargs())
    assert r2["filter_applied"] is False
    assert r2["filter_failure_reason"] == "no_filter_query_button"
    assert r2["pages"] == [] and tr2.filter_apply_count == 0 and tr2.next_click_count == 0

    # 经完整适配器 capture() 调用时硬门禁抛 filter_not_applied，不返回 RawCapture
    tr3 = FakeCallTransport(on_extract=lambda: obs)
    adapter = make_adapter(tmp_path, tr3)
    with pytest.raises(AdapterError, match="filter_not_applied"):
        adapter.capture(make_request())
    assert tr3.next_click_count == 0


def test_tb01_filter_value_mismatch_stops_before_pagination(tmp_path):
    unfiltered = [make_card_html(oid="990000000000000551", day="2026-12-01")]
    state = {"applied": False}

    def on_extract():
        if not state["applied"]:
            return make_obs(unfiltered, sv="2026-11-01", ev="2026-11-30")
        # 点击了查询，但回读起止值不匹配（例如控件校验拒绝后回退为旧日期）
        return make_obs(unfiltered, sv="2026-11-01", ev="2026-11-30",
                        active_no=1)

    def on_apply(code):
        assert json.dumps(F_START) in code and json.dumps(F_END) in code
        state["applied"] = True
        return {"attempted": True, "clicked": True, "start_set": F_START,
                "end_set": F_END, "reason": "clicked"}

    tr = FakeCallTransport(on_extract=on_extract, on_apply_filter=on_apply)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is False
    assert result["filter_failure_reason"] == "filter_verify_timeout"
    assert result["pages"] == []
    assert tr.filter_apply_count == 1 and tr.next_click_count == 0

    with pytest.raises(AdapterError):
        make_adapter(tmp_path, tr).capture(make_request())


def test_tb01_filter_apply_click_not_confirmed_stops_immediately(tmp_path):
    obs = make_obs([make_card_html()], sv="2026-11-01", ev="2026-11-30")

    def on_apply(code):
        return {"attempted": True, "clicked": False, "start_set": F_START,
                "end_set": F_END, "reason": "input_value_not_set"}

    tr = FakeCallTransport(on_extract=lambda: obs, on_apply_filter=on_apply)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is False
    assert result["filter_failure_reason"] == "filter_apply_not_confirmed"
    assert result["pages"] == []
    # 未进入筛选后验证轮询，只做了初次 1 次抽取
    assert len([c for c in tr.calls_log if c[1] == "extract_page"]) == 1
    assert tr.next_click_count == 0


def test_tb01_filter_input_set_but_results_not_refreshed_times_out(tmp_path):
    unfiltered = [make_card_html(oid="990000000000000551", day="2026-11-05")]
    state = {"applied": False, "post_apply_polls": 0}

    def on_extract():
        sv = F_START if state["applied"] else "2026-11-01"
        ev = F_END if state["applied"] else "2026-11-30"
        if state["applied"]:
            state["post_apply_polls"] += 1
        # 真实回归：日期值先变化并出现一次加载态，但旧订单卡始终未刷新。
        # 曾经出现 loading 不得被当作筛选成功证明。
        transient_loading = state["applied"] and state["post_apply_polls"] == 1
        return make_obs(unfiltered, sv=sv, ev=ev, loading=transient_loading,
                        ready="interactive" if transient_loading else "complete",
                        active_no=1, has_next=True)

    def on_apply(code):
        state["applied"] = True
        return {"attempted": True, "clicked": True, "start_set": F_START,
                "end_set": F_END, "reason": "clicked"}

    tr = FakeCallTransport(on_extract=on_extract, on_apply_filter=on_apply)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is False
    assert result["filter_failure_reason"] == "filter_verify_timeout"
    assert result["pages"] == []          # 未翻页、未返回未确认筛选的页记录
    assert tr.next_click_count == 0


def _make_filtered_two_page_transport(
    *, immediate: bool = True, stale: bool = False,
    page_no_jump: bool = False, click_ok: bool = True,
    content_never_changes: bool = False, initially_collapsed: bool = False,
    initially_loading_unknown: bool = False,
) -> FakeCallTransport:
    """构造筛选成功后两页列表的可编程 fake _call transport。"""
    c1 = make_card_html(oid="990000000000000601", day="2026-12-18")
    c2 = make_card_html(oid="990000000000000602", day="2026-12-12")
    unfiltered_cards = [make_card_html(oid="990000000000000699", day="2026-12-29")]
    p1_cards = [c1]
    p2_cards = [c1 if content_never_changes else c2]
    state = {
        "expanded": not initially_collapsed,
        "initial_unknown_pending": initially_loading_unknown,
        "filtered": False,
        "filter_poll": 0,
        "clicked_next": False,
        "page_poll": 0,
    }

    def on_extract():
        if state["initial_unknown_pending"]:
            state["initial_unknown_pending"] = False
            return make_obs([], login="UNKNOWN", ready="interactive", loading=True,
                            active_no=None, has_next=False,
                            has_filter=False, has_btn=False)
        if not state["expanded"]:
            return make_obs(unfiltered_cards, sv=None, ev=None,
                            active_no=1, has_next=True,
                            has_filter=False, has_btn=False)
        if not state["filtered"]:
            # 筛选前列表默认展示最新订单（12-29，在请求区间之外）
            return make_obs(unfiltered_cards, sv=None, ev=None,
                            active_no=1, has_next=True)
        if not state["clicked_next"]:
            # 筛选后的第 1 页：首次仍在加载、第二次就绪（或立即就绪）
            state["filter_poll"] += 1
            if not immediate and state["filter_poll"] == 1:
                return make_obs(p1_cards, sv=F_START, ev=F_END, loading=True,
                                ready="interactive", active_no=1, has_next=True)
            return make_obs(p1_cards, sv=F_START, ev=F_END, loading=False,
                            ready="complete", active_no=1, has_next=True)

        state["page_poll"] += 1
        if stale:
            return make_obs(p1_cards, sv=F_START, ev=F_END, loading=False,
                            ready="complete", active_no=1, has_next=True)
        # 延迟加载：前两次轮询分别处于旧页加载中 / ready_state 未完成
        if not immediate and state["page_poll"] == 1:
            return make_obs(p1_cards, sv=F_START, ev=F_END, loading=True,
                            ready="complete", active_no=1, has_next=True)
        if not immediate and state["page_poll"] == 2:
            return make_obs(p1_cards, sv=F_START, ev=F_END, loading=False,
                            ready="interactive", active_no=1, has_next=True)
        target_no = 5 if page_no_jump else 2
        return make_obs(p2_cards, sv=F_START, ev=F_END, loading=False,
                        ready="complete", active_no=target_no, has_next=False)

    def on_apply(code):
        state["filtered"] = True
        return {"attempted": True, "clicked": True, "start_set": F_START,
                "end_set": F_END, "reason": "clicked"}

    def on_click():
        if not click_ok:
            return {"clicked": False, "reason": "next_disabled"}
        state["clicked_next"] = True
        return {"clicked": True, "reason": "clicked"}

    def on_open():
        state["expanded"] = True
        return {"clicked": True, "reason": "clicked"}

    return FakeCallTransport(
        on_extract=on_extract, on_apply_filter=on_apply, on_click_next=on_click,
        on_open_filter=on_open)


def test_tb01_correct_filter_and_end_to_end_adapter_capture(tmp_path):
    tr = _make_filtered_two_page_transport(immediate=True)
    adapter = make_adapter(tmp_path, tr)
    raw = adapter.capture(make_request())
    parsed = taobao_order.parse(raw.raw_bytes, platform="taobao", account="a")
    assert [o.platform_record_id for o in parsed.observations] == [
        "990000000000000601", "990000000000000602",
    ]
    assert parsed.declared_count == 2
    assert tr.filter_apply_count == 1 and tr.next_click_count == 1
    assert _integrity_problems(
        parsed, range_start=R_START, range_end=R_END, source_type="order") == []


def test_tb01_initial_navigation_waits_for_ready_login_before_filter():
    tr = _make_filtered_two_page_transport(initially_loading_unknown=True)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is True
    assert len(result["pages"]) == 2
    assert tr.filter_apply_count == 1 and tr.next_click_count == 1


def test_tb01_collapsed_filter_opens_before_apply_and_pagination():
    tr = _make_filtered_two_page_transport(initially_collapsed=True)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert tr.filter_open_count == 1
    assert tr.filter_apply_count == 1 and tr.next_click_count == 1
    assert result["filter_applied"] is True
    assert len(result["pages"]) == 2


def test_tb01_login_not_ready_skips_filter_and_pagination(tmp_path):
    obs = make_obs([make_card_html()], login="NEED_VERIFY", has_filter=False)
    tr = FakeCallTransport(on_extract=lambda: obs)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["login_status"] == "NEED_VERIFY"
    assert result["filter_attempted"] is False and result["pages"] == []
    assert tr.filter_apply_count == 0 and tr.next_click_count == 0


def test_tb02_immediate_page_load_and_cursor_chain(tmp_path):
    tr = _make_filtered_two_page_transport(immediate=True)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is True and result["filter_range"] == [F_START, F_END]
    assert len(result["pages"]) == 2
    assert [p["page_cursor"] for p in result["pages"]] == ["page:1", "page:2"]
    assert result["pages"][0]["next_cursor"] == "page:2"
    assert result["pages"][1]["next_cursor"] is None
    assert result["pages"][1]["has_next_page"] is False
    assert result["hit_page_limit"] is False


def test_tb02_delayed_page_load_polling_waits_for_ready_and_target(tmp_path):
    tr = _make_filtered_two_page_transport(immediate=False)
    # 筛选阶段先消费 filter_poll==1，翻页阶段再消费 page_poll==1/2/3
    result = tr.collect(**_base_prod_transport_kwargs())
    assert len(result["pages"]) == 2
    assert result["pages"][1]["page_no"] == 2
    assert result["pages"][1]["ready_state"] == "complete"
    # 翻页轮询确实经历了至少 3 次 extract（前两次未就绪，第三次确认）
    assert tr.calls_log.count(("evaluate", "extract_page")) >= 5


def test_tb02_stale_old_page_timeout_never_synthesizes_cursor_or_partial_capture(tmp_path):
    tr = _make_filtered_two_page_transport(stale=True)
    with pytest.raises(AdapterError, match="pagination target page load confirmation timeout"):
        tr.collect(**_base_prod_transport_kwargs())
    # 点击发生了，但失败页从未生成游标页项返回，适配器也只抛错不返回 RawCapture
    assert tr.next_click_count == 1

    tr2 = _make_filtered_two_page_transport(stale=True)
    adapter = make_adapter(tmp_path, tr2)
    with pytest.raises(AdapterError):
        adapter.capture(make_request())
    assert_private_perms(tmp_path / "private_taobao")


def test_tb02_click_failure_fails_immediately_without_polling(tmp_path):
    # 用计数闭包精确断言点击失败后零轮询抽取
    c1 = make_card_html(oid="990000000000000601", day="2026-12-18")
    unfiltered = [make_card_html(oid="990000000000000699", day="2026-12-29")]
    state = {"filtered": False, "clicks": 0, "extracts_after_click": 0}

    def on_extract():
        if state["filtered"] and state["clicks"] > 0:
            state["extracts_after_click"] += 1
        sv = F_START if state["filtered"] else None
        ev = F_END if state["filtered"] else None
        cards = [c1] if state["filtered"] else unfiltered
        return make_obs(cards, sv=sv, ev=ev, active_no=1, has_next=True)

    def on_apply(code):
        state["filtered"] = True
        return {"attempted": True, "clicked": True, "start_set": F_START,
                "end_set": F_END, "reason": "clicked"}

    def on_click():
        state["clicks"] += 1
        return {"clicked": False, "reason": "next_disabled"}

    tr2 = FakeCallTransport(on_extract=on_extract, on_apply_filter=on_apply,
                            on_click_next=on_click)
    with pytest.raises(AdapterError, match="click failed"):
        tr2.collect(**_base_prod_transport_kwargs())
    assert state["clicks"] == 1
    assert state["extracts_after_click"] == 0  # 未进行任何无效轮询或游标合成


def test_tb02_abnormal_page_number_jump_fails_immediately(tmp_path):
    tr = _make_filtered_two_page_transport(page_no_jump=True)
    with pytest.raises(AdapterError, match="jumped abnormally"):
        tr.collect(**_base_prod_transport_kwargs())


def test_tb02_page_indicator_advanced_but_content_unchanged_times_out(tmp_path):
    # 页号指示变了但卡片内容完全未刷新 → 判内容未刷新，超时安全失败
    tr = _make_filtered_two_page_transport(content_never_changes=True)
    # 注意：p2 active_no=2 且 cards 与 page1 相同 → fp_changed 为 False
    with pytest.raises(AdapterError, match="timeout"):
        tr.collect(**_base_prod_transport_kwargs())


def test_tb02_last_page_does_not_click_next(tmp_path):
    c1 = make_card_html(oid="990000000000000601", day="2026-12-18")
    unfiltered = [make_card_html(oid="990000000000000699", day="2026-12-29")]
    state = {"filtered": False}

    def on_extract():
        sv = F_START if state["filtered"] else None
        ev = F_END if state["filtered"] else None
        has_next = not state["filtered"]
        cards = [c1] if state["filtered"] else unfiltered
        return make_obs(cards, sv=sv, ev=ev, active_no=1, has_next=has_next)

    def on_apply(code):
        state["filtered"] = True
        return {"attempted": True, "clicked": True, "start_set": F_START,
                "end_set": F_END, "reason": "clicked"}

    tr = FakeCallTransport(on_extract=on_extract, on_apply_filter=on_apply)
    result = tr.collect(**_base_prod_transport_kwargs())
    assert result["filter_applied"] is True
    assert len(result["pages"]) == 1 and result["hit_page_limit"] is False
    assert tr.next_click_count == 0


def test_tb02_content_fingerprints_never_enter_public_evidence_or_result(tmp_path):
    import hashlib

    p1_cards = [make_card_html(oid="990000000000000601", day="2026-12-18")]
    p2_cards = [make_card_html(oid="990000000000000602", day="2026-12-12")]
    expected_fps = {
        hashlib.sha256(json.dumps(cards, ensure_ascii=False).encode("utf-8")).hexdigest()
        for cards in (p1_cards, p2_cards)
    }
    tr = _make_filtered_two_page_transport(immediate=True)
    adapter = make_adapter(tmp_path, tr)
    raw = adapter.capture(make_request())
    raw_text = raw.raw_bytes.decode("utf-8")
    trace_text = json.dumps(raw.tool_trace)

    tr_fresh = _make_filtered_two_page_transport(immediate=True)
    collect_result_text = json.dumps(
        tr_fresh.collect(**_base_prod_transport_kwargs()), ensure_ascii=False)
    for fp in expected_fps:
        assert fp not in raw_text
        assert fp not in trace_text
        assert fp not in collect_result_text
        # 也不出现在 transport.collect 原始返回 dict 或私有诊断文件中
        for f in (tmp_path / "private_taobao").glob("*"):
            if f.is_file():
                assert fp not in f.read_text(encoding="utf-8")
