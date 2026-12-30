"""真实淘宝订单采集 WebBridge 隔离适配器（M7，OrderCaptureAdapter）。

路线：复用用户本机已运行的 Chrome + Kimi WebBridge（http://127.0.0.1:10086），
不读取/复制/打印 Cookie，不启动新浏览器，不读取钥匙串，不实现 Playwright/CDP。

transport 契约（可注入 fake；生产实现为 WebBridgeHttpTransport）：
    transport.collect(*, range_start: str, range_end: str,
                      start_day: str, end_day: str,
                      max_pages: int, time_budget_seconds: float) -> dict

返回 dict 必需字段：
- login_status: str，固定 LOGGED_IN / NEED_VERIFY / NEED_LOGIN / UNKNOWN 之一；
- filter_applied: bool（页面区间筛选是否实际生效）；
- filter_range: list[str] | None（页面实际筛选本地日区间 [start_day, end_day)，
  与请求的 start_day/end_day 比较，不一致即失败）；
- filter_range_exact: list[str] | None（可选；若给出须等于 [range_start, range_end]）；
- pages: list[dict]，每页字段：
  page_no(int, 从 1 连续), page_cursor(str), next_cursor(str|None),
  has_next_page(bool), is_last_page(bool), still_loading(bool),
  ready_state(str, 须为 complete), card_count_dom(int, DOM 订单容器总数),
  cards_html(list[str], 每张订单卡 outerHTML，不得截断),
  parse_status(str, 须为 ok), errors(list, 须空), warnings(list, 须空),
  empty_text_matched(bool, 页面是否出现经确认的空结果文案且无卡片)；
- warnings/errors/unexplained_warnings: list（须空）；
- hit_page_limit / timed_out: bool（因上限中止即失败，不得当作末页）。

最高优先级硬门禁：只有证明请求 [range_start, range_end) 被完整覆盖时才
返回 RawCapture；其余任何部分页、验证页、加载中、下一页未读完、页码跳跃、
游标断裂、字段/金额解析失败、达到上限或未解释警告均先落私有诊断（目录 0700、
文件 0600，原子写入）再抛 AdapterError，绝不返回部分结果让双游标推进。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import date
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from bookkeeper.adapters.base import (
    AdapterError,
    CaptureRequest,
    RawCapture,
)
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services.parsers.taobao_order import (
    AMOUNT_BASIS,
    ENVELOPE_SCHEMA,
    PARSER_VERSION,
    PRODUCT_SEPARATOR,
    local_day_bounds,
)

WEBBRIDGE_COMMAND_URL = "http://127.0.0.1:10086/command"
DEFAULT_SESSION = "taobao-order-capture"
GROUP_TITLE = "淘宝订单只读采集"
ORDER_LIST_URL = (
    "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm"
)
ORDER_LIST_PATH = "/trade/itemlist/list_bought_items.htm"

LOGIN_STATUSES = frozenset(
    {"LOGGED_IN", "NEED_VERIFY", "NEED_LOGIN", "UNKNOWN"}
)

# 选择器常量（与探针实测新版 PC 页面一致；Python 侧再做精确类名收敛）
SELECTOR_CARD = '[class*="trade-bought-list-order-container"]'
SELECTOR_ORDER_TIME = '[class*="shopInfoOrderTime"]'
SELECTOR_SHOP_NAME = '[class*="shopInfoName"]'
SELECTOR_ORDER_ID = '[class*="shopInfoOrderId"]'
SELECTOR_STATUS = '[class*="shopInfoStatus"]'
SELECTOR_TITLE = '[class*="titleText"]'
SELECTOR_PAYMENT_COL = '[class*="trade-bought-col-order-payment"]'
SELECTOR_PRICE_REAL = '[class*="priceReal"]'

_DEFAULT_PRIVATE_DIR = (
    Path(__file__).resolve().parents[3] / "local-private" / "taobao"
)

_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
})

_ORDER_TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}:\d{2}))?")
_ORDER_ID_RE = re.compile(r"\d{10,25}")
_SAFE_ID_CHARS_RE = re.compile(r"[^A-Za-z0-9_-]")


class _GateFailure(Exception):
    """内部完整性门禁失败（code 为固定原因码，不含敏感原文）。"""

    def __init__(self, code: str, private_detail: dict | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.private_detail = private_detail or {}


class _CardParseError(Exception):
    """单卡字段解析失败（原因码固定，不外泄字段原文）。"""


class _TransportHttpError(Exception):
    """WebBridge HTTP 层错误（消息不含响应正文与 URL 参数）。"""


def _write_private_json(private_dir: Path, filename: str, payload: dict) -> Path:
    """在私有目录原子写入 JSON：目录 0700、文件 0600。"""
    private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(private_dir, 0o700)
    target = private_dir / filename
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(private_dir), prefix=".tmp-", suffix=".json")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


class _Node:
    __slots__ = ("tag", "attrs", "tokens", "parent")

    def __init__(self, tag: str, attrs: dict[str, str], parent: _Node | None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.tokens: list[Any] = []
        self.parent = parent

    @property
    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()

    def text_content(self) -> str:
        return "".join(
            t if isinstance(t, str) else t.text_content() for t in self.tokens
        )


class _CardTreeParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document", {}, None)
        self.stack: list[_Node] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, {k: (v or "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].tokens.append(node)
        if tag.lower() not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag.lower() not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag.lower() == tag.lower():
                del self.stack[i:]
                return

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].tokens.append(data)


def _iter_nodes(root: _Node):
    yield root
    for tok in root.tokens:
        if isinstance(tok, _Node):
            yield from _iter_nodes(tok)


def _has_class_base(el: _Node, base: str) -> bool:
    """类名精确或 CSS-module `--hash` 后缀匹配（排除 shopInfoNameContainer 等）。"""
    return any(c == base or c.startswith(base + "--") for c in el.classes)


def _has_class_substr(el: _Node, needle: str) -> bool:
    return any(needle in c for c in el.classes)


def _is_descendant_of(el: _Node, ancestor: _Node) -> bool:
    node = el.parent
    while node is not None and node is not ancestor:
        node = node.parent
    return node is ancestor


def _in_recommendation(el: _Node, card: _Node) -> bool:
    """卡内嵌推荐流隔离：祖先类名含 recommend 或 itemPrice 块均排除。"""
    node = el.parent
    while node is not None and node is not card:
        if _has_class_base(node, "itemPrice") or any(
                "recommend" in c.lower() for c in node.classes):
            return True
        node = node.parent
    return False


def _clean_texts(els: list[_Node]) -> list[str]:
    out: list[str] = []
    for el in els:
        t = el.text_content().strip()
        if t and t not in out:
            out.append(t)
    return out


def _parse_price_real_text(raw_text: str) -> int:
    """从 payment 列 priceReal 文本解析整数分，Decimal 计算，禁 float。"""
    compact = re.sub(r"\s+", "", raw_text or "")
    matches = re.findall(r"[￥¥](\d[\d,]*)(?:\.(\d+))?", compact)
    if not matches:
        label_match = re.search(r"实付款[:：]?(\d[\d,]*)(?:\.(\d+))?$", compact)
        matches = [label_match.groups()] if label_match else []
    if not matches:
        raise _CardParseError("amount_pattern_missing")

    values: set[int] = set()
    for int_part, frac in matches:
        if not (re.fullmatch(r"\d+", int_part) or re.fullmatch(r"\d{1,3}(,\d{3})+", int_part)):
            raise _CardParseError("amount_thousands_separator_invalid")
        if len(frac) > 2:
            raise _CardParseError("amount_precision_over_2dp")
        frac_norm = (frac + "00")[:2]
        try:
            dec = Decimal(int_part.replace(",", "") + "." + frac_norm)
        except InvalidOperation:
            raise _CardParseError("amount_decimal_invalid") from None
        minor_dec = dec * Decimal(100)
        if minor_dec != int(minor_dec) or minor_dec < 0:
            raise _CardParseError("amount_not_nonnegative_integer_minor")
        values.add(int(minor_dec))
    if len(values) != 1:
        raise _CardParseError("amount_text_ambiguous")
    return next(iter(values))


def _extract_card_fields(card_html: str, *, page_no: int,
                         page_index: int) -> tuple[dict, date]:
    if not isinstance(card_html, str) or not card_html.strip():
        raise _CardParseError("empty_card_html")
    parser = _CardTreeParser()
    try:
        parser.feed(card_html)
        parser.close()
    except Exception as exc:
        raise _CardParseError("card_html_parse_error") from exc

    top_containers = [
        t for t in parser.root.tokens
        if isinstance(t, _Node) and _has_class_substr(
            t, "trade-bought-list-order-container")
    ]
    all_containers = [
        el for el in _iter_nodes(parser.root)
        if _has_class_substr(el, "trade-bought-list-order-container")
    ]
    if len(top_containers) != 1 or len(all_containers) != 1:
        raise _CardParseError("card_container_structure_invalid")
    card = top_containers[0]

    # 下单日期：仅列表时间元素，不猜秒级时间
    time_texts = _clean_texts([
        el for el in _iter_nodes(card) if _has_class_base(el, "shopInfoOrderTime")
    ])
    if len(time_texts) != 1:
        raise _CardParseError("order_time_missing_or_ambiguous")
    tm = _ORDER_TIME_RE.search(time_texts[0])
    if not tm:
        raise _CardParseError("order_time_format_invalid")
    day_str, clock_str = tm.group(1), tm.group(2)
    try:
        order_day = date.fromisoformat(day_str)
    except ValueError as exc:
        raise _CardParseError("order_date_invalid_calendar") from exc
    if clock_str is not None:
        try:
            h, mnt, s = (int(x) for x in clock_str.split(":"))
            if not (0 <= h <= 23 and 0 <= mnt <= 59 and 0 <= s <= 59):
                raise ValueError("clock range")
        except ValueError as exc:
            raise _CardParseError("order_clock_invalid") from exc
        ordered_at = f"{day_str} {clock_str}"
        date_only = False
    else:
        ordered_at = day_str
        date_only = True

    # 订单号：字符串原样保留，不转 int；缺失不编造
    id_texts = [
        el.text_content() for el in _iter_nodes(card)
        if _has_class_base(el, "shopInfoOrderId")
    ]
    id_candidates = {
        m.group(0) for txt in id_texts for m in [_ORDER_ID_RE.search(txt)] if m
    }
    if len(id_candidates) > 1:
        raise _CardParseError("order_id_multiple_distinct")
    order_id = next(iter(id_candidates)) if id_candidates else None

    # bizOrderId 一致性校验（不输出完整 URL、不写入 href）
    biz_ids: set[str] = set()
    for el in _iter_nodes(card):
        if el.tag.lower() == "a" and el.attrs.get("href"):
            try:
                u = urllib.parse.urlparse(el.attrs["href"])
                qs = urllib.parse.parse_qs(u.query)
            except ValueError:
                continue
            for val in qs.get("bizOrderId", []):
                if val:
                    biz_ids.add(val)
    if len(biz_ids) > 1 or (biz_ids and order_id is not None and biz_ids != {order_id}):
        raise _CardParseError("biz_order_id_mismatch")

    # 商户：shopInfoName 精确/--前缀匹配，排除 shopInfoNameContainer
    merchant_texts = _clean_texts([
        el for el in _iter_nodes(card) if _has_class_base(el, "shopInfoName")
    ])
    merchant = merchant_texts[0] if merchant_texts else None

    # 商品行 titleText：排除推荐流；顺序为 DOM 固定顺序
    titles = [
        el.text_content().strip()
        for el in _iter_nodes(card)
        if _has_class_base(el, "titleText") and not _in_recommendation(el, card)
        and el.text_content().strip()
    ]
    product = PRODUCT_SEPARATOR.join(titles) if titles else None

    # 实付款：必须位于 payment 列的 priceReal，禁止泛价格容器或单价猜测
    real_els = [
        el for el in _iter_nodes(card)
        if _has_class_base(el, "priceReal") and not _in_recommendation(el, card)
        and any(
            _has_class_substr(anc, "trade-bought-col-order-payment")
            for anc in _ancestors_up_to(el, card)
        )
    ]
    amounts = {_parse_price_real_text(el.text_content()) for el in real_els}
    if not real_els:
        raise _CardParseError("price_real_missing_in_payment_column")
    if len(amounts) != 1:
        raise _CardParseError("price_real_amount_ambiguous")
    amount_minor = next(iter(amounts))

    status_texts = _clean_texts([
        el for el in _iter_nodes(card) if _has_class_base(el, "shopInfoStatus")
    ])
    status_raw = status_texts[0] if status_texts else None

    record = {
        "order_id": order_id,
        "merchant": merchant,
        "product": product,
        "ordered_at": ordered_at,
        "date_only_order_time": date_only,
        "display_amount_minor": amount_minor,
        "amount_basis": AMOUNT_BASIS,
        "order_status_raw": status_raw,
        "page_no": page_no,
        "page_index": page_index,
    }
    return record, order_day


def _ancestors_up_to(el: _Node, stop: _Node):
    node = el.parent
    while node is not None:
        yield node
        if node is stop:
            return
        node = node.parent


class TaobaoWebBridgeAdapter:
    """淘宝订单真实采集适配器（实现 OrderCaptureAdapter 协议）。"""

    def __init__(
        self,
        transport=None,
        *,
        private_dir: str | Path | None = None,
        max_pages: int = 50,
        time_budget_seconds: float = 120.0,
        clock=time.monotonic,
    ) -> None:
        if type(max_pages) is not int or max_pages < 1:
            raise ValueError("max_pages must be positive int")
        if time_budget_seconds <= 0:
            raise ValueError("time_budget_seconds must be positive")
        self.transport = transport if transport is not None else WebBridgeHttpTransport()
        self.private_dir = (
            Path(private_dir) if private_dir is not None else _DEFAULT_PRIVATE_DIR
        )
        self.max_pages = max_pages
        self.time_budget_seconds = float(time_budget_seconds)
        self.clock = clock

    def _private_filename(self, request: CaptureRequest, kind: str) -> str:
        safe_uuid = _SAFE_ID_CHARS_RE.sub("_", str(request.local_uuid))[:64]
        return f"taobao_capture_{safe_uuid}_{kind}.json"

    def _save_private_diagnostic(self, request: CaptureRequest, kind: str,
                                 payload: dict) -> Path | None:
        try:
            safe_payload = dict(payload)
            safe_payload["request_id_hash"] = request.request_hash[:16]
            safe_payload["requested_range"] = [request.range_start, request.range_end]
            safe_payload["private_diagnostic_schema"] = "taobao-private-diag-v1"
            return _write_private_json(
                self.private_dir,
                self._private_filename(request, kind),
                safe_payload,
            )
        except Exception:
            # 私有诊断落盘失败本身不得导致把部分结果当成功；返回 None 由调用方继续抛错
            return None

    def capture(self, request: CaptureRequest) -> RawCapture:
        started = self.clock()
        try:
            start_day, end_day = local_day_bounds(
                request.range_start, request.range_end)
        except ValueError:
            self._save_private_diagnostic(request, "failed", {
                "failure_code": "invalid_request_day_range",
            })
            raise AdapterError(
                "request range must align to midnight local days",
                retryable=False, failure_scope="source_range",
            ) from None

        try:
            result = self.transport.collect(
                range_start=request.range_start,
                range_end=request.range_end,
                start_day=start_day,
                end_day=end_day,
                max_pages=self.max_pages,
                time_budget_seconds=self.time_budget_seconds,
            )
        except AdapterError as exc:
            self._save_private_diagnostic(request, "failed", {
                "failure_code": "transport_adapter_error",
                "transport_error_message": str(exc)[:160],
            })
            raise
        except Exception as exc:
            self._save_private_diagnostic(request, "failed", {
                "failure_code": "transport_exception",
                "exception_type": type(exc).__name__,
            })
            raise AdapterError(
                "webbridge transport error", retryable=True,
                failure_scope="source_range", submission_certainty="not_sent",
            ) from None

        elapsed = self.clock() - started
        if elapsed > self.time_budget_seconds:
            self._save_private_diagnostic(request, "failed", {
                "failure_code": "time_budget_exceeded",
                "elapsed_seconds": elapsed,
            })
            raise AdapterError(
                "collection time budget exceeded", retryable=False,
                failure_scope="source_range", submission_certainty="not_sent",
                evidence_available=True,
            )

        login_status = (
            result.get("login_status") if isinstance(result, dict) else "UNKNOWN"
        )
        if login_status not in LOGIN_STATUSES or login_status != "LOGGED_IN":
            label = login_status if login_status in LOGIN_STATUSES else "UNKNOWN"
            diag_path = self._save_private_diagnostic(request, "failed", {
                "failure_code": "login_or_auth_not_ready",
                "login_status": label,
            })
            raise AdapterError(
                f"login or auth status not ready ({label}); manual takeover required",
                retryable=False, failure_scope="source_range",
                submission_certainty="not_sent",
                evidence_available=diag_path is not None,
            )

        try:
            records, coverage_info, private_audit = self._verify_and_filter(
                result, request, start_day, end_day)
        except _GateFailure as failure:
            diag_path = self._save_private_diagnostic(request, "failed", {
                "failure_code": failure.code,
                "private_detail": failure.private_detail,
                "login_status": "LOGGED_IN",
            })
            raise AdapterError(
                f"incomplete order interval coverage: {failure.code}",
                retryable=False, failure_scope="source_range",
                submission_certainty="not_sent",
                evidence_available=diag_path is not None,
            ) from None

        envelope = {
            "schema": ENVELOPE_SCHEMA,
            "parser_version": PARSER_VERSION,
            "adapter": "taobao_webbridge",
            "range": [request.range_start, request.range_end],
            "declared_count": len(records),
            "source_record_count": None,
            "empty_declared": len(records) == 0,
            "warnings": [],
            "coverage": {
                "requested_range": [request.range_start, request.range_end],
                "filter_range": [start_day, end_day],
                "filter_applied": True,
                "loading_complete": True,
                "reached_last_page": True,
                "has_next_page": False,
                "unexplained_warnings": [],
                "errors": [],
                "pages": coverage_info["pages"],
                "filtered_out_count": coverage_info["filtered_out_count"],
                "empty_confirmed": len(records) == 0,
            },
            "records": records,
        }
        diag_path = self._save_private_diagnostic(request, "private_audit", {
            "outcome": "complete_interval_verified",
            "local_filter_range": [start_day, end_day],
            "extracted_count": private_audit["extracted_count"],
            "included_count": len(records),
            "filtered_out_count": coverage_info["filtered_out_count"],
            "filter_reason_counts": private_audit["filter_reason_counts"],
            "filtered_out_records_audit": private_audit["filtered_out_records"],
            "page_summaries": private_audit["page_summaries"],
            "elapsed_seconds": round(elapsed, 4),
        })
        if diag_path is None:
            # 私有诊断无法落盘时不放大为成功，保守失败
            raise AdapterError(
                "failed to persist private audit for complete capture",
                retryable=False, failure_scope="source_range",
                submission_certainty="not_sent",
            )

        raw_bytes = json.dumps(envelope, ensure_ascii=False).encode("utf-8")
        return RawCapture(
            capture_id=request.local_uuid,
            observed_range_start=request.range_start,
            observed_range_end=request.range_end,
            captured_at=iso(now()),
            raw_bytes=raw_bytes,
            source_record_count=None,     # 列表页无权威总笔数；最大页码不是笔数
            source_total_minor=None,      # 订单源不做 source_total 合计校验
            warnings=[],
            tool_trace=[
                "webbridge.collect:read_only_pages",
                f"integrity_gate:passed:pages={len(coverage_info['pages'])}",
                "private_audit:saved_0600",
            ],
            local_uuid=request.local_uuid,
        )

    def _verify_and_filter(
        self, result: Any, request: CaptureRequest,
        start_day: str, end_day: str,
    ) -> tuple[list[dict], dict, dict]:
        if not isinstance(result, dict):
            raise _GateFailure("transport_result_not_dict")

        for key in ("warnings", "errors"):
            val = result.get(key)
            if not isinstance(val, list) or val:
                raise _GateFailure(f"top_level_{key}_nonempty_or_invalid")
        if result.get("unexplained_warnings"):
            raise _GateFailure("unexplained_warnings")
        if result.get("timed_out") or result.get("hit_time_limit"):
            raise _GateFailure("time_limit_reached")
        if result.get("hit_page_limit") or result.get("stopped_by_page_limit"):
            raise _GateFailure("page_limit_reached")
        if result.get("filter_applied") is not True:
            raise _GateFailure("filter_not_applied")

        expected_filter = [start_day, end_day]
        if result.get("filter_range") != expected_filter:
            raise _GateFailure("filter_range_mismatch")
        if result.get("filter_range_exact") is not None and (
                result.get("filter_range_exact")
                != [request.range_start, request.range_end]):
            raise _GateFailure("filter_range_exact_mismatch")
        if result.get("still_loading") is True:
            raise _GateFailure("still_loading")

        pages = result.get("pages")
        if not isinstance(pages, list) or not pages:
            raise _GateFailure("no_pages_collected")
        if len(pages) >= self.max_pages:
            # 安全页数上限是硬天花板：读取页数达到上限即失败，绝不返回部分抽取
            raise _GateFailure("reached_max_pages_safety_cap", {
                "pages": len(pages), "max_pages": self.max_pages,
            })

        seen_cursors: set[str] = set()
        all_parsed: list[tuple[dict, date]] = []
        envelope_pages: list[dict] = []
        private_pages: list[dict] = []
        prev_page: dict | None = None

        for i, page in enumerate(pages):
            is_last_collected = i == len(pages) - 1
            if not isinstance(page, dict):
                raise _GateFailure("page_entry_not_dict", {"index": i})

            page_no = page.get("page_no")
            if type(page_no) is not int or page_no != i + 1:
                raise _GateFailure("page_number_not_contiguous", {
                    "position": i, "page_no_type": type(page_no).__name__,
                })

            cursor = page.get("page_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise _GateFailure("page_cursor_invalid_or_repeated")
            seen_cursors.add(cursor)
            if prev_page is not None and prev_page.get("next_cursor") != cursor:
                raise _GateFailure("page_cursor_chain_broken", {"page_no": page_no})

            has_next = page.get("has_next_page")
            is_last = page.get("is_last_page")
            if type(has_next) is not bool or type(is_last) is not bool:
                raise _GateFailure("pagination_flags_type_invalid")
            if is_last_collected:
                if has_next is not False or is_last is not True:
                    raise _GateFailure("next_page_exists_or_last_not_confirmed", {
                        "page_no": page_no,
                        "at_max_pages": len(pages) >= self.max_pages,
                    })
            else:
                if has_next is not True or is_last is not False:
                    raise _GateFailure("intermediate_page_pagination_inconsistent")

            if page.get("still_loading") is not False:
                raise _GateFailure("page_still_loading", {"page_no": page_no})
            if page.get("ready_state") != "complete":
                raise _GateFailure("document_not_complete", {"page_no": page_no})
            if page.get("parse_status") != "ok":
                raise _GateFailure("page_parse_status_error", {"page_no": page_no})
            if not isinstance(page.get("errors"), list) or page["errors"]:
                raise _GateFailure("page_errors_present", {"page_no": page_no})
            if not isinstance(page.get("warnings"), list) or page["warnings"]:
                raise _GateFailure("page_warnings_unexplained", {"page_no": page_no})

            cards_html = page.get("cards_html")
            dom_count = page.get("card_count_dom")
            if not isinstance(cards_html, list) or not all(
                    isinstance(h, str) for h in cards_html):
                raise _GateFailure("cards_html_invalid", {"page_no": page_no})
            if type(dom_count) is not int or dom_count < 0 or dom_count != len(cards_html):
                raise _GateFailure("dom_card_count_mismatch", {
                    "page_no": page_no,
                    "dom_count_type": type(dom_count).__name__,
                    "cards_extracted": len(cards_html),
                })

            parsed_page: list[tuple[dict, date]] = []
            for card_index, html in enumerate(cards_html):
                try:
                    rec, order_day = _extract_card_fields(
                        html, page_no=page_no, page_index=card_index)
                except _CardParseError as exc:
                    raise _GateFailure("page_field_parse_failed", {
                        "page_no": page_no,
                        "card_index": card_index,
                        "card_error": str(exc),
                    }) from None
                parsed_page.append((rec, order_day))

            next_cursor = page.get("next_cursor")
            if not is_last_collected and (
                    not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor):
                raise _GateFailure("page_cursor_chain_broken_next", {"page_no": page_no})

            all_parsed.extend(parsed_page)
            envelope_pages.append({
                "page_no": page_no,
                "page_cursor": cursor,
                "next_cursor": next_cursor if not is_last_collected else None,
                "status": "ok",
                "card_count": len(cards_html),
                "parsed_count": len(cards_html),
                "kept_count": 0,        # 区间过滤后回填
                "filtered_count": 0,
            })
            private_pages.append({
                "page_no": page_no,
                "card_count": len(cards_html),
                "min_date": min((d.isoformat() for _, d in parsed_page), default=None),
                "max_date": max((d.isoformat() for _, d in parsed_page), default=None),
                "url_origin_path": page.get("url_origin_path")
                if isinstance(page.get("url_origin_path"), str)
                and "?" not in page.get("url_origin_path")
                and "://" not in page.get("url_origin_path") else None,
            })
            prev_page = page

        # 订单号重复（跨页重复内容或分页回环）直接失败，不静默去重掩盖
        seen_order_ids: set[str] = set()
        for rec, _ in all_parsed:
            oid = rec["order_id"]
            if oid is not None:
                if oid in seen_order_ids:
                    raise _GateFailure("duplicate_order_id_across_cards")
                seen_order_ids.add(oid)

        start_d = date.fromisoformat(start_day)
        end_d = date.fromisoformat(end_day)
        kept_records: list[dict] = []
        filtered_audit: list[dict] = []
        filter_reason_counts = {"before_range_start": 0, "on_or_after_range_end": 0}
        page_kept_counts = {p["page_no"]: 0 for p in envelope_pages}
        page_filtered_counts = {p["page_no"]: 0 for p in envelope_pages}

        for rec, order_day in all_parsed:
            if not start_d <= order_day < end_d:
                # 已声明服务端筛选生效后，任何区间外订单都说明结果不可信。
                # 即使其余订单落在区间内，也不能用本地过滤把旧列表或混合列表
                # 伪装成请求区间的完整结果。
                raise _GateFailure("filtered_result_contains_out_of_range_orders", {
                    "page_no": rec["page_no"],
                    "page_index": rec["page_index"],
                })
            kept_records.append(rec)
            page_kept_counts[rec["page_no"]] += 1

        for ep in envelope_pages:
            ep["kept_count"] = page_kept_counts[ep["page_no"]]
            ep["filtered_count"] = page_filtered_counts[ep["page_no"]]

        if not kept_records:
            # 只有筛选真实生效且页面明确给出空结果确认才允许 empty_declared=True
            if all_parsed:
                raise _GateFailure("nonempty_filtered_result_emptied_by_range_filter", {
                    "extracted_count": len(all_parsed),
                })
            last_page = pages[-1]
            if last_page.get("empty_text_matched") is not True or len(pages) != 1:
                raise _GateFailure("empty_page_not_confirmed")

        private_audit = {
            "extracted_count": len(all_parsed),
            "filter_reason_counts": filter_reason_counts,
            "filtered_out_records": filtered_audit,
            "page_summaries": private_pages,
        }
        coverage_info = {
            "pages": envelope_pages,
            "filtered_out_count": len(filtered_audit),
        }
        return kept_records, coverage_info, private_audit


# ---------------------------------------------------------------------------
# 生产用标准库 WebBridge HTTP transport（离线 fake _call 验证；真实未验收）
# ---------------------------------------------------------------------------

# 区间筛选控件定位 JS 片段（同时供抽取与筛选写入复用，保持单一选择器逻辑）。
# 注意：真实淘宝“筛选”日期控件 DOM 尚未在用户授权会话中实测，选择器仅在
# 能明确定位两个不同起止日期输入框和精确文案查询按钮时才工作，否则如实报
# has_date_filter=false / query_button_found=false 并由 transport 在翻页前停止。
# 查询按钮文案严格白名单（确定/确认/查询/搜索/筛选），绝不匹配付款/下单/收货等按钮。
# 真实页面已确认“确认”使用 div.trade-button，而非原生 button；选择器仅限按钮类元素。
_JS_FILTER_HELPERS = r"""
  const FILTER_QUERY_TEXTS = ['确定', '确认', '查询', '搜索', '筛选'];
  const isTextLikeInput = (el) => {
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    return ['text', 'search', ''].includes(t);
  };
  const findWhitelistedQueryBtn = (scope) => {
    if (!scope) return null;
    const cands = selAll(scope, 'button, a, [role="button"], input[type="button"], input[type="submit"], div[class*="button"], div[class*="Button"]');
    return cands.find(b => {
      const label = b.tagName === 'INPUT' ? (b.value || '').trim() : (b.innerText || '').trim();
      return FILTER_QUERY_TEXTS.includes(label);
    }) || null;
  };
  const findDateFilterControls = () => {
    const containers = selAll(document, [
      '[class*="dateFilter"]', '[class*="date-filter"]', '[class*="filterDate"]',
      '[class*="timeFilter"]', '[class*="time-filter"]',
      '[class*="filter"]', '[class*="Filter"]',
    ].join(','));

    const matchInputs = (inputs) => {
      let s = null, e = null;
      for (const el of inputs) {
        const hint = [
          el.getAttribute('placeholder') || '', el.getAttribute('name') || '', el.id || '',
        ].join(' ');
        if (!s && /(开始|起始|start|begin)/i.test(hint)) s = el;
        if (!e && /(结束|截止|end)/i.test(hint)) e = el;
      }
      if (s && e && s !== e) return [s, e];
      const dateLike = inputs.filter(el => {
        const ph = el.getAttribute('placeholder') || '';
        const val = el.value || '';
        const hintOk = /(\d{4}[-/.]|日期|开始|结束|start|end)/i.test(ph) || /^\d{4}-\d{2}-\d{2}$/.test(val.trim());
        return hintOk && !/(订单号|商品|店铺|关键词)/.test(ph);
      });
      if (dateLike.length >= 2) return [dateLike[0], dateLike[1]];
      return null;
    };

    for (const root of containers) {
      const inputs = selAll(root, 'input').filter(isTextLikeInput);
      const pair = matchInputs(inputs);
      if (!pair || pair[0] === pair[1]) continue;
      let scope = root, btn = null;
      for (let depth = 0; scope && depth < 4; depth++, scope = scope.parentElement) {
        btn = findWhitelistedQueryBtn(scope);
        if (btn) break;
      }
      if (btn) return { has_filter: true, start_el: pair[0], end_el: pair[1], btn };
    }

    // 回退：全页可见文本输入中带日期提示的两个不同输入 + 祖先内白名单查询按钮
    const allInputs = selAll(document, 'input').filter(isTextLikeInput);
    const pair = matchInputs(allInputs);
    if (pair && pair[0] !== pair[1]) {
      let scope = pair[0].parentElement;
      for (let depth = 0; scope && depth < 5; depth++, scope = scope.parentElement) {
        if (!scope.contains(pair[1])) continue;
        const btn = findWhitelistedQueryBtn(scope);
        if (btn) return { has_filter: true, start_el: pair[0], end_el: pair[1], btn };
      }
    }
    return { has_filter: false, start_el: null, end_el: null, btn: null };
  };
"""

# 页面只读抽取：不读 Cookie/localStorage，不返回详情 URL 查询参数，不点任何按钮。
# 指纹仅在 Python transport 内存中临时计算，不由 JS 或 Python 写入公开证据。
JS_EXTRACT_PAGE = r"""
// op:extract_page
(() => {
  const selAll = (root, s) => Array.from(root.querySelectorAll(s));
""" + _JS_FILTER_HELPERS + r"""
  const text = document.body ? document.body.innerText : '';
  const u = new URL(location.href);
  let loginStatus = 'UNKNOWN';
  if (u.hostname.startsWith('login.') || u.pathname.includes('login')) {
    loginStatus = 'NEED_LOGIN';
  } else if (u.hostname === 'passport.taobao.com' || text.includes('身份验证')
             || text.includes('短信验证') || text.includes('安全验证')) {
    loginStatus = 'NEED_VERIFY';
  } else if (u.origin === 'https://buyertrade.taobao.com'
             && u.pathname === '/trade/itemlist/list_bought_items.htm'
             && (text.includes('已买到的宝贝') || text.includes('订单号'))
             && (selAll(document, '[class*="trade-bought-list-order-container"]').length > 0
                 || text.includes('暂无订单'))) {
    loginStatus = 'LOGGED_IN';
  }

  const containers = selAll(document, '[class*="trade-bought-list-order-container"]');
  const pagerRoots = selAll(document, '[class*="pagination"], [class*="Pagination"], [class*="pager"]');
  const nextBtns = [];
  for (const pr of pagerRoots) {
    for (const el of selAll(pr, 'button, a, li, [role="button"]')) {
      const label = (el.innerText || '').trim();
      const title = el.getAttribute('title') || '';
      if (label === '下一页' || title === '下一页' || title === 'Next Page') nextBtns.push(el);
    }
  }
  const nextBtn = nextBtns.length ? nextBtns[0] : null;
  const nextDisabled = nextBtn
    ? (nextBtn.disabled === true || nextBtn.getAttribute('aria-disabled') === 'true'
       || /disabled/.test(nextBtn.className || ''))
    : false;
  const hasNextPage = nextBtns.length > 0 && !nextDisabled;

  const activePageEl = document.querySelector(
    '[class*="pagination"] [class*="active"], [class*="Pagination"] [class*="active"]'
  );
  const activePageNum = activePageEl && /^\d+$/.test((activePageEl.innerText || '').trim())
    ? parseInt((activePageEl.innerText || '').trim(), 10) : null;

  const stillLoading = selAll(document, '[aria-busy="true"]').filter(el => {
    const cls = String(el.className || '');
    return !cls.includes('image-search-loading') && el.offsetParent !== null;
  }).length > 0;

  const fc = findDateFilterControls();
  const startVal = fc.start_el ? (fc.start_el.value || '').trim() : null;
  const endVal = fc.end_el ? (fc.end_el.value || '').trim() : null;

  return {
    login_status: loginStatus,
    url_origin_path: u.origin + u.pathname,
    ready_state: document.readyState,
    card_count_dom: containers.length,
    cards_html: containers.map(c => c.outerHTML),
    still_loading: stillLoading,
    has_next_page: hasNextPage,
    is_last_page: !hasNextPage,
    active_page_no: activePageNum,
    empty_text_matched: containers.length === 0
      && ['暂无订单', '没有相关订单', '没有找到', '空空如也'].some(k => text.includes(k)),
    has_date_filter: fc.has_filter,
    query_button_found: !!fc.btn,
    filter_start_value: startVal,
    filter_end_value: endVal,
  };
})()
"""

# 真实页面默认折叠日期控件；只点击精确文案“筛选”的 headerFilter 容器。
JS_OPEN_DATE_FILTER = r"""
// op:open_date_filter
(() => {
  const candidates = Array.from(document.querySelectorAll('div[class*="headerFilter"]'));
  const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const entry = candidates.find(el => visible(el) && (el.innerText || '').trim() === '筛选');
  if (!entry) return { clicked: false, reason: 'filter_entry_not_found' };
  entry.click();
  return { clicked: true, reason: 'clicked' };
})()
"""

# 区间筛选写入与查询点击（仅操作识别出的两个日期输入和白名单查询按钮）
JS_APPLY_DATE_FILTER = r"""
// op:apply_date_filter
(() => {
  const selAll = (root, s) => Array.from(root.querySelectorAll(s));
""" + _JS_FILTER_HELPERS + r"""
  const startTarget = __START_DAY_JSON__;
  const endTarget = __END_DAY_JSON__;
  const fc = findDateFilterControls();
  if (!fc.has_filter || !fc.start_el || !fc.end_el) {
    return { attempted: false, clicked: false, start_set: null, end_set: null, reason: 'no_date_filter' };
  }
  if (!fc.btn) {
    return { attempted: false, clicked: false, start_set: null, end_set: null, reason: 'no_query_button' };
  }
  const setInput = (el, val) => {
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, val); else el.value = val;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  setInput(fc.start_el, startTarget);
  setInput(fc.end_el, endTarget);
  const startSet = (fc.start_el.value || '').trim();
  const endSet = (fc.end_el.value || '').trim();
  if (startSet !== startTarget || endSet !== endTarget) {
    return { attempted: true, clicked: false, start_set: startSet, end_set: endSet, reason: 'input_value_not_set' };
  }
  fc.btn.click();
  return { attempted: true, clicked: true, start_set: startSet, end_set: endSet, reason: 'clicked' };
})()
"""

# 只读翻页点击：只在分页容器内点击文本精确为“下一页”且未禁用的按钮
JS_CLICK_NEXT_PAGE = r"""
// op:click_next_page
(() => {
  const roots = Array.from(document.querySelectorAll('[class*="pagination"], [class*="Pagination"], [class*="pager"]'));
  for (const r of roots) {
    for (const el of Array.from(r.querySelectorAll('button, a, li, [role="button"]'))) {
      const label = (el.innerText || '').trim();
      const title = el.getAttribute('title') || '';
      if (label === '下一页' || title === '下一页' || title === 'Next Page') {
        if (el.disabled || el.getAttribute('aria-disabled') === 'true'
            || /disabled/.test(el.className || '')) {
          return { clicked: false, reason: 'next_disabled' };
        }
        el.click();
        return { clicked: true, reason: 'clicked' };
      }
    }
  }
  return { clicked: false, reason: 'next_button_not_found' };
})()
"""


def _cards_fingerprint(cards_html: Any) -> str:
    """仅用于单次 transport 运行内内存比较的卡片内容指纹。

    绝不写入 transport 返回 dict、信封、tool_trace、日志或任何公开证据。
    """
    items = cards_html if isinstance(cards_html, list) else []
    return hashlib.sha256(
        json.dumps(items, ensure_ascii=False, sort_keys=False).encode("utf-8")
    ).hexdigest()


class WebBridgeHttpTransport:
    """生产 transport：标准库 urllib 调本机 Kimi WebBridge，只读订单页。

    离线隔离实现状态（未做真实浏览器验证）：
    1. 区间筛选（TB-01）：打开订单页后先确认登录态，再实际写入起止日期并
       点击白名单查询按钮，随后轮询确认筛选后的起止回读值等于请求值且页面
       结果刷新（观察到加载过程、页码重置到 1 或卡片内容变化）；筛选未生效
       或超时/无日期控件时，在翻页前直接返回失败，不返回任何未筛选页面记录；
    2. 翻页同步（TB-02）：点击下一页前保存页号与仅内存使用的卡片指纹，点击
       后在明确超时内轮询，只有 ready_state=complete、still_loading=False、
       目标页号正确且卡片内容指纹已刷新时才确认新页并追加游标；点击失败、
       旧页不变、页号异常跳转或超时立即抛 AdapterError，绝不返回部分页。
    3. 真实 DOM 选择器与筛选/翻页刷新判据仍需用户单独授权真实会话只读实测。
    """

    def __init__(
        self,
        *,
        base_url: str = WEBBRIDGE_COMMAND_URL,
        session: str = DEFAULT_SESSION,
        group_title: str = GROUP_TITLE,
        http_timeout: float = 40.0,
        page_wait_seconds: float = 0.5,
        filter_timeout_seconds: float = 15.0,
        page_load_timeout_seconds: float = 15.0,
        poll_interval_seconds: float = 0.5,
        sleep=time.sleep,
        clock=time.monotonic,
    ) -> None:
        self.base_url = base_url
        self.session = session
        self.group_title = group_title
        self.http_timeout = http_timeout
        # page_wait_seconds 仅作点击后的最短初次沉降间隔，不作为加载完成依据
        self.page_wait_seconds = page_wait_seconds
        self.filter_timeout_seconds = filter_timeout_seconds
        self.page_load_timeout_seconds = page_load_timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self._sleep = sleep
        self._clock = clock

    def _call(self, action: str, args: dict) -> dict:
        payload = json.dumps(
            {"action": action, "args": args, "session": self.session}
        ).encode("utf-8")
        req = urllib.request.Request(
            self.base_url, data=payload,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not isinstance(body, dict) or not body.get("ok"):
            raise _TransportHttpError("webbridge_not_ok")
        data = body.get("data")
        return data if isinstance(data, dict) else {}

    def _evaluate_value(self, code: str):
        res = self._call("evaluate", {"code": code})
        if not isinstance(res, dict):
            raise _TransportHttpError("evaluate_non_dict_response")
        return res.get("value")

    def _extract_page(self) -> dict:
        val = self._evaluate_value(JS_EXTRACT_PAGE)
        if not isinstance(val, dict):
            raise _TransportHttpError("extract_page_non_dict_value")
        return val

    @staticmethod
    def _norm_login(value) -> str:
        return value if value in LOGIN_STATUSES else "UNKNOWN"

    def _wait_initial_page_ready(
        self, *, started: float, time_budget_seconds: float,
    ) -> dict:
        """等待首次导航后的页面与登录分类稳定；验证页立即返回由人工接管。"""
        poll_start = self._clock()
        while True:
            obs = self._extract_page()
            login = self._norm_login(obs.get("login_status"))
            if login in ("NEED_LOGIN", "NEED_VERIFY"):
                return obs
            settled = (
                obs.get("ready_state") == "complete"
                and obs.get("still_loading") is False
            )
            if login == "LOGGED_IN" and settled:
                return obs
            now = self._clock()
            if now - poll_start >= self.page_load_timeout_seconds:
                return obs
            if now - started >= time_budget_seconds:
                return obs
            self._sleep(self.poll_interval_seconds)

    def _apply_and_verify_filter(
        self, initial_obs: dict, *, start_day: str, end_day: str,
        started: float, time_budget_seconds: float,
    ) -> tuple[bool, dict, str]:
        """实际执行日期筛选并在翻页前验证；返回 (生效, 最新页观察, 原因码)。"""
        if initial_obs.get("has_date_filter") is not True:
            open_val = self._evaluate_value(JS_OPEN_DATE_FILTER)
            opened = (
                open_val.get("clicked") is True
                if isinstance(open_val, dict) else open_val is True
            )
            if opened:
                initial_obs = self._extract_page()
                if self._norm_login(initial_obs.get("login_status")) != "LOGGED_IN":
                    return False, initial_obs, "login_changed_while_opening_filter"
        if initial_obs.get("has_date_filter") is not True:
            return False, initial_obs, "no_date_filter_control"
        if initial_obs.get("query_button_found") is not True:
            return False, initial_obs, "no_filter_query_button"

        js_apply = (
            JS_APPLY_DATE_FILTER
            .replace("__START_DAY_JSON__", json.dumps(start_day))
            .replace("__END_DAY_JSON__", json.dumps(end_day))
        )
        apply_val = self._evaluate_value(js_apply)
        if not isinstance(apply_val, dict):
            return False, initial_obs, "filter_apply_non_dict"
        if (
            apply_val.get("attempted") is not True
            or apply_val.get("clicked") is not True
            or apply_val.get("start_set") != start_day
            or apply_val.get("end_set") != end_day
        ):
            return False, initial_obs, "filter_apply_not_confirmed"

        # 筛选前状态（指纹只在内存中用于比较，不写入任何返回值/证据）
        before_fp = _cards_fingerprint(initial_obs.get("cards_html"))
        before_page_no = initial_obs.get("active_page_no")
        poll_start = self._clock()
        last_obs = initial_obs
        initial_page_no_known = type(before_page_no) is int

        while True:
            now = self._clock()
            if now - poll_start >= self.filter_timeout_seconds:
                return False, last_obs, "filter_verify_timeout"
            if now - started >= time_budget_seconds:
                return False, last_obs, "filter_verify_budget_exceeded"

            self._sleep(self.poll_interval_seconds)
            obs = self._extract_page()
            last_obs = obs
            if self._norm_login(obs.get("login_status")) != "LOGGED_IN":
                return False, obs, "login_changed_during_filter"

            values_match = (
                obs.get("filter_start_value") == start_day
                and obs.get("filter_end_value") == end_day
            )
            settled = (
                obs.get("ready_state") == "complete"
                and obs.get("still_loading") is False
            )
            cur_fp = _cards_fingerprint(obs.get("cards_html"))
            fp_changed = cur_fp != before_fp
            page_reset = (
                initial_page_no_known and before_page_no != 1
                and obs.get("active_page_no") == 1
            )

            # 必须同时具备：起止回读值匹配 + DOM 就绪非加载 + 订单结果实际变化。
            # 真实实测发现日期值会先更新、列表随后才异步替换；loading_observed
            # 只能说明出现过加载态，不能证明旧订单列表已刷新，故不得作为成功依据。
            # 若合法筛选前后结果完全相同，会保守超时而非猜测成功。
            if values_match and settled and (fp_changed or page_reset):
                return True, obs, "verified"

    def _wait_next_page_loaded(
        self, prev_obs: dict, *, expected_page_no: int,
        started: float, time_budget_seconds: float,
    ) -> dict:
        """点击下一页后轮询确认目标页已加载；任何异常安全失败抛 AdapterError。"""
        prev_fp = _cards_fingerprint(prev_obs.get("cards_html"))
        prev_active_no = prev_obs.get("active_page_no")
        poll_start = self._clock()
        first_poll = True

        while True:
            now = self._clock()
            if now - poll_start >= self.page_load_timeout_seconds:
                raise AdapterError(
                    "pagination target page load confirmation timeout",
                    retryable=False, failure_scope="source_range",
                    submission_certainty="not_sent",
                )
            if now - started >= time_budget_seconds:
                raise AdapterError(
                    "pagination time budget exceeded before page load confirmed",
                    retryable=False, failure_scope="source_range",
                    submission_certainty="not_sent",
                )

            # 初次短暂沉降 + 后续固定轮询间隔；均不作为完成判据本身
            interval = self.page_wait_seconds if first_poll else self.poll_interval_seconds
            first_poll = False
            self._sleep(interval)
            obs = self._extract_page()

            if self._norm_login(obs.get("login_status")) != "LOGGED_IN":
                raise AdapterError(
                    "login or auth status changed during pagination",
                    retryable=False, failure_scope="source_range",
                    submission_certainty="not_sent",
                )

            settled = (
                obs.get("ready_state") == "complete"
                and obs.get("still_loading") is False
            )
            cur_active_no = obs.get("active_page_no")
            fp_changed = _cards_fingerprint(obs.get("cards_html")) != prev_fp

            # 页号异常跳变（非旧页停留、非预期下一页）：立即失败，不继续翻页
            if (
                type(cur_active_no) is int
                and cur_active_no != expected_page_no
                and not (type(prev_active_no) is int and cur_active_no == prev_active_no)
            ):
                raise AdapterError(
                    "pagination page number jumped abnormally",
                    retryable=False, failure_scope="source_range",
                    submission_certainty="not_sent",
                )

            # 页号可用时须等于目标页号；无页号指示时依赖内容指纹变化确认翻页。
            page_no_ok = (
                cur_active_no == expected_page_no
                if type(cur_active_no) is int else True
            )
            # 内容指纹必须变化（同时防空 DOM 假页号推进；适配器另有订单号重复门禁）
            if settled and page_no_ok and fp_changed:
                return obs
            # 否则：仍停留旧页 / 仍在加载 / 内容未刷新，继续轮询直至超时失败

    def _page_entry(self, seq: int, obs: dict) -> dict:
        has_next = obs.get("has_next_page") is True
        is_last = obs.get("is_last_page") is True and not has_next
        cards_html = obs.get("cards_html") if isinstance(obs.get("cards_html"), list) else []
        card_count_dom = obs.get("card_count_dom")
        if type(card_count_dom) is not int:
            card_count_dom = -1
        return {
            "page_no": seq,                       # 已确认页序 1..N（追加前已确认加载）
            "page_cursor": f"page:{seq}",
            "next_cursor": f"page:{seq + 1}" if has_next else None,
            "has_next_page": has_next,
            "is_last_page": is_last,
            "still_loading": bool(obs.get("still_loading")),
            "ready_state": obs.get("ready_state") or "",
            "card_count_dom": card_count_dom,
            "cards_html": cards_html,
            "parse_status": "ok",
            "errors": [],
            "warnings": [],
            "empty_text_matched": bool(obs.get("empty_text_matched")),
            "url_origin_path": obs.get("url_origin_path"),
        }

    def collect(
        self,
        *,
        range_start: str,
        range_end: str,
        start_day: str,
        end_day: str,
        max_pages: int,
        time_budget_seconds: float,
    ) -> dict:
        started = self._clock()
        self._call("navigate", {
            "url": ORDER_LIST_URL,
            "newTab": True,
            "group_title": self.group_title,
        })

        initial_obs = self._wait_initial_page_ready(
            started=started, time_budget_seconds=time_budget_seconds)
        login_status = self._norm_login(initial_obs.get("login_status"))
        if login_status != "LOGGED_IN":
            # 登录未就绪：不执行筛选或翻页，pages 为空由适配器登录门禁拒绝
            return {
                "login_status": login_status,
                "filter_applied": False,
                "filter_range": None,
                "filter_attempted": False,
                "filter_failure_reason": "login_not_ready",
                "pages": [],
                "warnings": [],
                "errors": [],
                "unexplained_warnings": [],
                "hit_page_limit": False,
                "timed_out": False,
            }

        filter_ok, last_obs, filter_reason = self._apply_and_verify_filter(
            initial_obs, start_day=start_day, end_day=end_day,
            started=started, time_budget_seconds=time_budget_seconds,
        )
        if not filter_ok:
            # TB-01：筛选未生效时在翻页前停止，绝不返回未筛选列表页面冒充
            return {
                "login_status": self._norm_login(last_obs.get("login_status")),
                "filter_applied": False,
                "filter_range": None,
                "filter_attempted": True,
                "filter_failure_reason": filter_reason,
                "pages": [],
                "warnings": [],
                "errors": [],
                "unexplained_warnings": [],
                "hit_page_limit": False,
                "timed_out": False,
            }

        pages: list[dict] = [self._page_entry(1, last_obs)]
        hit_page_limit = False
        timed_out = False

        while pages[-1]["has_next_page"]:
            if len(pages) >= max_pages:
                hit_page_limit = True
                break
            if self._clock() - started >= time_budget_seconds:
                timed_out = True
                break

            # 点击前保存页号与仅内存比较的指纹（在 _wait_next_page_loaded 内使用）
            click_val = self._evaluate_value(JS_CLICK_NEXT_PAGE)
            clicked = (
                click_val.get("clicked") is True
                if isinstance(click_val, dict) else click_val is True
            )
            if not clicked:
                raise AdapterError(
                    "pagination next button click failed; no target page confirmed",
                    retryable=False, failure_scope="source_range",
                    submission_certainty="not_sent",
                )

            expected_no = len(pages) + 1
            confirmed_obs = self._wait_next_page_loaded(
                last_obs, expected_page_no=expected_no,
                started=started, time_budget_seconds=time_budget_seconds,
            )
            pages.append(self._page_entry(expected_no, confirmed_obs))
            last_obs = confirmed_obs

        return {
            "login_status": login_status,
            "filter_applied": True,
            "filter_range": [last_obs.get("filter_start_value"),
                             last_obs.get("filter_end_value")],
            "filter_attempted": True,
            "filter_failure_reason": None,
            "pages": pages,
            "warnings": [],
            "errors": [],
            "unexplained_warnings": [],
            "hit_page_limit": hit_page_limit,
            "timed_out": timed_out,
        }
