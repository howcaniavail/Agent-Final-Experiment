"""真实灵光固定模板解析器合成测试（M7 隔离实现，全虚构数据）。"""
from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from bookkeeper.domain.enums import ConsumptionKind
from bookkeeper.evidence.store import EvidenceStore
from bookkeeper.services.batch import get_or_create_batch
from bookkeeper.services.capture import get_or_create_capture
from bookkeeper.services.context import RunContext, SourceConfig
from bookkeeper.services.parsers import ParseFailure
from bookkeeper.services.parsers.lingguang_payment import (
    ENVELOPE_FORMAT_VERSION,
    PARSER_VERSION,
    SOURCE_TYPE,
    parse,
)
from bookkeeper.services.rules import load_registry
from bookkeeper.config import Profile
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    _integrity_problems,
    compute_identity_key,
    parse_evidence,
    register_parser,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = PROJECT_ROOT / "tests" / "fixtures" / "lingguang_payment"

R_START = "2026-12-01"
R_END = "2026-12-08"
RANGE = [R_START, R_END]
HEADER = "| tx_id | merchant | product | paid_at | paid_amount | consumption_kind | merchant_order_no |"
SEP = "| --- | --- | --- | --- | --- | --- | --- |"


def load_fixture(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


def make_envelope(
    text: str,
    *,
    warnings=None,
    req_range=RANGE,
    format_version=ENVELOPE_FORMAT_VERSION,
    extra=None,
) -> bytes:
    payload = {
        "format_version": format_version,
        "request": {
            "source_id": "alipay_lingguang",
            "account_id": "synthetic-account-alias",
            "batch_key": "synthetic-batch-1",
            "local_uuid": "synthetic-local-1",
            "range_start": req_range[0],
            "range_end": req_range[1],
            "request_hash": "ab" * 32,
            "template_version": "lingguang-payment-query-1.0",
        },
        "range_basis": "request_echo_only",
        "session_id": "11111111-1111-4111-8111-111111111111",
        "query_id": "SYNTH-QID-1",
        "status": "done",
        "text": text,
        "tools": ["合成工具标题"],
        "warnings": list(warnings or []),
        "captured_at": "2026-12-08T08:00:00+08:00",
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def build_body(rows, *, count=None, total=None, range_pair=RANGE,
               empty_decl=False, include_range=True) -> str:
    lines = []
    if include_range:
        lines.append(f"查询区间: [{range_pair[0]}, {range_pair[1]})")
    lines.extend([HEADER, SEP])
    for r in rows:
        cells = [
            r.get("tx_id", ""),
            r.get("merchant", "合成默认商户"),
            r.get("product", "合成默认商品"),
            r.get("paid_at", "2026-12-02T10:00:00+08:00"),
            r.get("paid_amount", "10.00"),
            r.get("consumption_kind", "ordinary_consumption"),
            r.get("merchant_order_no", ""),
        ]
        lines.append("| " + " | ".join(cells) + " |")
    n = len(rows) if count is None else count
    if total is None:
        total_dec = sum(
            (Decimal(r.get("paid_amount", "10.00")) for r in rows),
            Decimal("0"),
        )
        total = f"{total_dec:.2f}"
    lines.append(f"明细笔数: {n}")
    lines.append(f"支出合计: {total}")
    if empty_decl:
        lines.append("空结果声明: 该查询区间无支出记录")
    return "\n".join(lines) + "\n"


def parse_body(body: str, **env_kw):
    return parse(make_envelope(body, **env_kw),
                 platform="alipay_lingguang", account="synth-acc")


def integrity_problems(result, start=R_START, end=R_END):
    return _integrity_problems(
        result, range_start=start, range_end=end, source_type="payment")


# ---------------- 1. 正常明细、勾稽与完整性门禁 ----------------

def test_normal_fixture_amounts_count_reconcile_and_integrity_pass():
    result = parse_body(load_fixture("normal_body.md"))
    assert PARSER_VERSION == "lingguang-payment-text-1.0"
    assert SOURCE_TYPE == "payment"
    assert result.parser_version == PARSER_VERSION
    assert result.source_type == "payment"
    assert result.declared_range == RANGE
    assert result.declared_count == 3
    assert result.source_total_minor == 2320  # 3550 + 0 - 1230
    assert result.empty_declared is False
    assert result.adapter_warnings == []
    assert len(result.observations) == 3
    amounts = [o.normalized_fields["paid_amount_minor"] for o in result.observations]
    assert amounts == [3550, 0, -1230]
    assert all(type(a) is int for a in amounts)
    kinds = [o.normalized_fields["consumption_kind"] for o in result.observations]
    assert kinds == ["ordinary_consumption", "ordinary_consumption", "refund"]
    assert result.observations[0].platform_record_id == "SYNTH-TX-0001"
    assert integrity_problems(result) == []


def test_static_json_envelope_fixture_parses_and_matches_body_fixture():
    raw = (FIXTURE_DIR / "normal_envelope.json").read_bytes()
    result = parse(raw, platform="alipay_lingguang", account="synth-acc")
    assert result.declared_count == 3
    assert result.source_total_minor == 2320
    assert integrity_problems(result) == []


# ---------------- 2. Decimal 金额精度、0 元、负数退款、非法金额 ----------------

def test_decimal_precision_no_float_drift():
    body = build_body([
        {"paid_amount": "0.10"},
        {"paid_amount": "0.20"},
        {"paid_amount": "0.00"},
    ])
    result = parse_body(body)
    assert [o.normalized_fields["paid_amount_minor"] for o in result.observations] == [10, 20, 0]
    assert result.source_total_minor == 30


@pytest.mark.parametrize("bad_amount", [
    "abc", "1e2", "1e-2", "12.345", "0.001", "NaN", "Infinity", "-Infinity",
    "12.34.56", "--5", "Cookie=SECRET-AMOUNT-LEAK",
])
def test_invalid_amounts_raise_parse_failure_without_leak(bad_amount):
    body = build_body([{"paid_amount": bad_amount, "paid_at": "2026-12-02T10:00:00+08:00"}],
                      count=1, total="0.00")
    with pytest.raises(ParseFailure) as ei:
        parse_body(body)
    assert "SECRET-AMOUNT-LEAK" not in str(ei.value)


def test_thousands_separator_and_currency_symbol_amounts():
    body = build_body([{"paid_amount": "¥1,234.56"}], total="1234.56")
    result = parse_body(body)
    assert result.observations[0].normalized_fields["paid_amount_minor"] == 123456


# ---------------- 3. 空区间显式声明 vs 失败/未声明空结果 ----------------

def test_explicit_empty_declaration_accepted():
    result = parse_body(load_fixture("empty_body.md"))
    assert result.observations == []
    assert result.empty_declared is True
    assert result.declared_count == 0
    assert result.source_total_minor == 0
    assert integrity_problems(result) == []


def test_zero_rows_without_explicit_declaration_not_treated_as_zero_expense():
    body = build_body([], count=0, total="0.00", empty_decl=False)
    result = parse_body(body)
    assert result.empty_declared is False
    assert integrity_problems(result) == ["empty_without_declaration"]


@pytest.mark.parametrize("body", [
    "",
    "   \n  ",
    build_body([], count=0, total="0.00", empty_decl=False),
])
def test_empty_or_blank_text_never_empty_declared(body):
    raw = make_envelope(body)
    if body.strip() and "查询区间" in body:
        result = parse(raw, platform="p", account="a")
        assert result.empty_declared is False
        assert integrity_problems(result)
    else:
        with pytest.raises(ParseFailure):
            parse(raw, platform="p", account="a")


def test_empty_declaration_conflicts_raise():
    with_zero_row = build_body(
        [{"paid_amount": "0.00"}], count=1, total="0.00", empty_decl=True)
    with pytest.raises(ParseFailure, match="empty_declaration_conflict"):
        parse_body(with_zero_row)
    with pytest.raises(ParseFailure):
        parse_body(build_body([{}], count=0, total="0.00", empty_decl=True))
    with pytest.raises(ParseFailure, match="count_mismatch"):
        parse_body(build_body([], count=1, total="0.00", empty_decl=True))
    with pytest.raises(ParseFailure, match="total_mismatch"):
        parse_body(build_body([], count=0, total="0.01", empty_decl=True))


# ---------------- 4. 缺标识留 None、真实重复行、不编造平台 ID ----------------

def test_missing_ids_none_with_warnings_and_real_duplicate_rows_preserved():
    result = parse_body(load_fixture("duplicate_rows_body.md"))
    assert len(result.observations) == 2
    assert result.declared_count == 2
    assert result.source_total_minor == 3980
    for obs in result.observations:
        assert obs.platform_record_id is None
        assert obs.normalized_fields["merchant_order_no"] is None
        assert "missing_platform_record_id:tx_id" in obs.parse_warnings
        assert "missing_field:merchant_order_no" in obs.parse_warnings
    # 同一证据内两行真实重复文本因 raw_location 不同而不被合并
    locations = [o.raw_location for o in result.observations]
    assert len(set(locations)) == 2
    keys_same_ev = [
        compute_identity_key("alipay_lingguang", "synth-acc", "payment", None,
                             evidence_ref="ev-1", raw_location=o.raw_location)
        for o in result.observations
    ]
    assert keys_same_ev[0] != keys_same_ev[1]
    # 已知限制显式确认：无平台 ID 时跨证据 identity_key 不同（有重复风险）
    keys_cross_ev = [
        compute_identity_key("alipay_lingguang", "synth-acc", "payment", None,
                             evidence_ref=ev, raw_location="text_line:4")
        for ev in ("ev-1", "ev-2")
    ]
    assert keys_cross_ev[0] != keys_cross_ev[1]
    # 字段级非关键警告不影响完整性门禁，但 ID 仍为 None（未伪造）
    assert integrity_problems(result) == []


# ---------------- 5. consumption_kind 枚举与未知值 ----------------

def test_unknown_consumption_kind_becomes_undetermined_not_guessed():
    body = build_body([
        {"consumption_kind": "餐饮美食"},
        {"consumption_kind": ""},
        {"consumption_kind": "ordinary_consumption"},
        {"consumption_kind": "credit_card_or_loan_repayment"},
    ])
    result = parse_body(body)
    kinds = [o.normalized_fields["consumption_kind"] for o in result.observations]
    assert kinds == ["undetermined", "undetermined",
                     "ordinary_consumption", "credit_card_or_loan_repayment"]
    assert "unknown_consumption_kind" in result.observations[0].parse_warnings
    assert "missing_field:consumption_kind" in result.observations[1].parse_warnings
    assert set(kinds) <= {k.value for k in ConsumptionKind}


# ---------------- 6. 区间必须来自正文且与请求一致 ----------------

def test_declared_range_from_body_not_request_echo():
    other_range = ("2026-12-02", "2026-12-08")
    body = build_body([{}], range_pair=other_range)
    # 信封请求区间是 RANGE，但正文写 other_range → 拒绝
    with pytest.raises(ParseFailure, match="range_mismatch"):
        parse_body(body, req_range=RANGE)

    # 即使信封 request 区间被篡改成与正文一致，declared_range 仍取自正文，
    # 与数据库请求区间比较时由 _integrity_problems 阻断
    result = parse_body(body, req_range=other_range)
    assert result.declared_range == list(other_range)
    assert "range_mismatch" in integrity_problems(result, start=R_START, end=R_END)


def test_range_missing_malformed_or_ambiguous():
    with pytest.raises(ParseFailure, match="missing_range_line"):
        parse_body(build_body([{}], include_range=False))
    with pytest.raises(ParseFailure, match="invalid_range_line"):
        parse_body("查询区间: 2026-12-01 至 2026-12-08\n" + build_body([{}], include_range=False))
    with pytest.raises(ParseFailure):
        parse_body("查询区间: [2026-02-30, 2026-03-02)\n" + build_body([{}], include_range=False))
    two_ranges = f"查询区间: [{R_START}, {R_END})\n" + build_body([{}])
    with pytest.raises(ParseFailure, match="ambiguous_multiple_range_lines"):
        parse_body(two_ranges)


# ---------------- 7. 笔数与合计勾稽失败 ----------------

def test_count_and_total_mismatch_fail():
    with pytest.raises(ParseFailure, match="count_mismatch"):
        parse_body(build_body([{}, {}], count=3))
    with pytest.raises(ParseFailure, match="total_mismatch"):
        parse_body(build_body([{"paid_amount": "10.00"}], total="10.01"))
    with pytest.raises(ParseFailure, match="invalid_count_line"):
        parse_body(build_body([{}], count="两"))


# ---------------- 8. 缺 paid_at / paid_amount 或类型错误显式失败 ----------------

@pytest.mark.parametrize("field,values", [
    ("paid_at", ["", "-", "昨天", "not-a-time", "2026-99-99T99:00:00"]),
    ("paid_amount", ["", "-"]),
])
def test_missing_or_invalid_critical_fields_raise(field, values):
    for v in values:
        body = build_body([{field: v}], total="0.00")
        with pytest.raises(ParseFailure):
            parse_body(body)


# ---------------- 8b. LG-01：paid_at 时区必需与半开区间绝对时刻校验 ----------------

@pytest.mark.parametrize("good_paid_at", [
    "2026-12-02T10:00:00+08:00",        # 正常对照
    "2026-12-01T00:00:00+08:00",        # 起点包含
    "2026-11-30T16:00:00Z",             # 起点的等价 UTC 偏移
    "2026-11-30T16:00:00+00:00",        # 起点的等价 +00:00 偏移
    "2026-12-02T02:00:00+00:00",        # 与 2026-12-02T10:00:00+08:00 同一绝对时刻
    "2026-12-07T23:59:59.999999+08:00", # 终点前一微秒
    "2026-12-07T15:59:59Z",             # 终点前一秒的 UTC 表示
])
def test_paid_at_valid_timezone_and_half_open_bounds_accepted(good_paid_at):
    body = build_body([{"paid_at": good_paid_at}])
    result = parse_body(body)
    assert len(result.observations) == 1
    assert result.observations[0].normalized_fields["paid_at"] == good_paid_at
    assert integrity_problems(result) == []


@pytest.mark.parametrize("bad_paid_at", [
    "2026-12-02T10:00:00",           # naive datetime
    "2026-12-02 10:00:00",           # 空格分隔 naive
    "2026-12-02",                    # date-only
    "2026-11-30T23:59:59+08:00",     # 早于请求区间
    "2026-11-30T15:59:59Z",          # 起点前一秒的 UTC 表示
    "2026-12-08T00:00:00+08:00",     # 等于请求区间终点（终点排除）
    "2026-12-07T16:00:00Z",          # 终点时刻的等价 UTC 表示
    "2026-12-08T00:00:01+08:00",     # 区间之后
    "2026-12-09T10:00:00+08:00",     # 明显晚于区间
])
def test_paid_at_naive_date_only_or_out_of_range_rejected(bad_paid_at):
    secret_marker = "SYNTH-ROW-SECRET-商户敏感片段"
    body = build_body([{
        "paid_at": bad_paid_at,
        "merchant": secret_marker,
        "product": secret_marker,
    }])
    with pytest.raises(ParseFailure) as ei:
        parse_body(body)
    msg = str(ei.value)
    assert bad_paid_at not in msg
    assert secret_marker not in msg
    assert "row_0" in msg


# ---------------- 9. 上游 warnings 原样透传并阻断完整性 ----------------

def test_upstream_warnings_unfiltered_into_adapter_warnings_and_gate_blocks():
    upstream = ["未知事件类型", "正文异常短但带工具轨迹"]
    result = parse_body(load_fixture("normal_body.md"), warnings=upstream)
    assert result.adapter_warnings == upstream
    assert "unexplained_warnings" in integrity_problems(result)


def test_non_string_warnings_rejected():
    with pytest.raises(ParseFailure, match="type_error:warnings"):
        parse_body(load_fixture("normal_body.md"), warnings=["ok", 123])


# ---------------- 10. 截断、表格不完整、信封损坏、raw_fields 最小化 ----------------

def test_truncated_or_incomplete_tables_fail():
    good = load_fixture("normal_body.md")
    # 去掉最后一行的尾管道符（截断）
    lines = good.splitlines()
    lines[-3] = lines[-3].rstrip()[:-1]
    with pytest.raises(ParseFailure):
        parse_body("\n".join(lines))

    # 缺分隔行
    no_sep = [l for l in lines if l.strip() != SEP]
    with pytest.raises(ParseFailure):
        parse_body("\n".join(no_sep))

    # 数据行少一列
    fewer_cells = good.replace(
        "| SYNTH-TX-0001 | 合成咖啡测试店甲 | 合成拿铁样品 | 2026-12-01T09:30:00+08:00 | 35.50 | ordinary_consumption | SYNTH-MO-0001 |",
        "| SYNTH-TX-0001 | 合成咖啡测试店甲 | 35.50 | ordinary_consumption | SYNTH-MO-0001 |")
    assert fewer_cells != good
    with pytest.raises(ParseFailure):
        parse_body(fewer_cells)

    # 表头缺 merchant_order_no 关键列
    bad_table = "\n".join([
        f"查询区间: [{R_START}, {R_END})",
        "| tx_id | merchant | paid_at | paid_amount |",
        "| --- | --- | --- | --- |",
        "| SYNTH-TX-1 | 合成商户 | 2026-12-01T10:00:00+08:00 | 10.00 |",
        "明细笔数: 1",
        "支出合计: 10.00",
    ])
    with pytest.raises(ParseFailure):
        parse_body(bad_table)

    # 多个表格或额外残缺表格片段
    extra_fragment = good + "\n| 孤立行 | 片段 |\n"
    with pytest.raises(ParseFailure):
        parse_body(extra_fragment)

    # 重复列名
    dup_header = good.replace("tx_id |", "merchant |", 1)
    with pytest.raises(ParseFailure):
        parse_body(dup_header)


def test_envelope_validation_and_raw_fields_minimization():
    for raw in (b"not json", b"[1,2,3]", b'{"format_version":"wrong"}'):
        with pytest.raises(ParseFailure):
            parse(raw, platform="p", account="a")
    with pytest.raises(ParseFailure):
        parse(make_envelope(load_fixture("normal_body.md"), format_version="v0"),
              platform="p", account="a")
    with pytest.raises(ParseFailure):
        parse_body(load_fixture("normal_body.md"),
                   extra={"request": {"range_start": R_START}})

    result = parse_body(load_fixture("normal_body.md"))
    obs = result.observations[0]
    assert set(obs.raw_fields.keys()) == {"location", "line_number", "fields"}
    assert set(obs.raw_fields["fields"].keys()) == {
        "tx_id", "merchant", "product", "paid_at", "paid_amount",
        "consumption_kind", "merchant_order_no",
    }
    serialized = json.dumps(obs.raw_fields, ensure_ascii=False)
    assert "session_id" not in serialized and "Cookie" not in serialized
    assert "查询区间" not in serialized  # 不复制无关全文


def test_parse_failure_never_echoes_secret_from_malformed_line():
    secret = "SECRET-COOKIE-TOKEN-98765"
    bad_body = f"查询区间: {secret}\n{build_body([{}], include_range=False)}"
    with pytest.raises(ParseFailure) as ei:
        parse_body(bad_body)
    assert secret not in str(ei.value)


# ---------------- 11. 与现有 parse_evidence / _integrity_problems 端到端兼容 ----------------

def test_parse_evidence_end_to_end_integrity_gate(conn, tmp_path):
    version = PARSER_VERSION
    register_parser(SOURCE_TYPE, version, parse)
    try:
        source = SourceConfig(
            source_id="alipay_lingguang_synth", account_id="synth-acc",
            source_type="payment", adapter=object(),
            coverage_start=R_START, overlap_days=0, parser_version=version)
        ctx = RunContext(
            registry=load_registry(Profile.COURSE),
            evidence_store=EvidenceStore(tmp_path / "evidence"),
            lock_dir=tmp_path / "locks", sources=[source])

        def run_case(raw_bytes: bytes, batch: str):
            get_or_create_batch(conn, batch, "weekly")
            cid, _ = get_or_create_capture(
                conn, batch_key=batch, source_id=source.source_id,
                account_id=source.account_id, range_start=R_START,
                range_end=R_END, capture_purpose="scheduled",
                parser_version=version)
            eid = ctx.evidence_store.save(
                conn, capture_id=cid, source_id=source.source_id,
                account_id=source.account_id, batch_key=batch,
                range_start=R_START, range_end=R_END,
                parser_version=version, raw_bytes=raw_bytes)
            conn.execute(
                "UPDATE capture_record SET evidence_id=? WHERE capture_id=?",
                (eid, cid))
            conn.commit()
            return parse_evidence(conn, ctx, source=source, capture_id=cid,
                                  parser_version=version)

        ok_out = run_case(make_envelope(load_fixture("normal_body.md")), "b-ok")
        assert ok_out.ok and ok_out.parsed_count == 3

        n_before = conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0]
        fail_cases = [
            make_envelope(build_body([{"paid_at": ""}])),          # 缺关键时间
            make_envelope(load_fixture("normal_body.md"), warnings=["上游截断警告"]),
            make_envelope(build_body([], count=0, total="0.00")),  # 未声明的空结果
            make_envelope(build_body([{}], range_pair=("2026-12-01", "2026-12-09"))),
        ]
        for idx, raw in enumerate(fail_cases):
            out = run_case(raw, f"b-fail-{idx}")
            assert out.ok is False
            assert out.gap_reason in ("parse_failed", "truncated", "query_failed")
        n_after = conn.execute("SELECT COUNT(*) FROM observation").fetchone()[0]
        assert n_after == n_before  # 失败样本不落观察、不被解释为零支出

        empty_out = run_case(make_envelope(load_fixture("empty_body.md")), "b-empty")
        assert empty_out.ok is True and empty_out.parsed_count == 0
    finally:
        PARSER_REGISTRY.pop((SOURCE_TYPE, PARSER_VERSION), None)


# ---------------- 12. 夹具全部为虚构数据 ----------------

def test_fixtures_are_fictional_and_no_probe_private_content():
    files = sorted(FIXTURE_DIR.iterdir())
    assert files, "fixture directory must not be empty"
    for path in files:
        assert path.suffix in (".md", ".txt", ".json")
        text = path.read_text(encoding="utf-8")
        assert "SYNTH" in text or "合成" in text or "空结果声明" in text
        lowered = text.lower()
        assert "set-cookie" not in lowered and "cookie:" not in lowered
        assert "eyj" not in lowered  # 无 JWT 形态令牌
        assert str(path).startswith(str(FIXTURE_DIR))
