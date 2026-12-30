"""M7 离线来源装配与真实解析器注册测试（全合成、离线、不触真实凭据/网络）。"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from bookkeeper.adapters.base import (
    AdapterError,
    QueryReference,
    RawCapture,
    SubmissionReceipt,
)
from bookkeeper.adapters.lingguang_cli import LingguangCliPaymentAdapter
from bookkeeper.adapters.mock_lingguang import MockLingguangAdapter
from bookkeeper.adapters.mock_taobao import MockTaobaoAdapter
from bookkeeper.adapters.taobao_webbridge import (
    TaobaoWebBridgeAdapter,
    WebBridgeHttpTransport,
)
from bookkeeper.config import PROJECT_ROOT, Profile
from bookkeeper.domain.timeutil import iso, now
from bookkeeper.services import source_assembly
from bookkeeper.services.batch import run_batch
from bookkeeper.services.parsers import taobao_order as tbo
from bookkeeper.services.parsers.lingguang_payment import (
    PARSER_VERSION as LG_REAL_VERSION,
)
from bookkeeper.services.parsers.taobao_order import (
    PARSER_VERSION as TB_REAL_VERSION,
)
from bookkeeper.services.rules import load_registry
from bookkeeper.services.source_assembly import build_run_context
from bookkeeper.services.structuring import (
    PARSER_REGISTRY,
    default_parser_version,
)

R_START = "2026-12-01"
R_END = "2026-12-15"
LG_KEY = ("payment", LG_REAL_VERSION)
TB_KEY = ("order", TB_REAL_VERSION)


def _yuan(minor: int) -> str:
    sign = "-" if minor < 0 else ""
    v = abs(minor)
    return f"{sign}{v // 100}.{v % 100:02d}"


def make_lg_envelope(start: str, end: str, records: list[dict],
                     warnings: list[str] | None = None,
                     empty_declared: bool = False) -> bytes:
    lines = [
        f"查询区间: [{start}, {end})",
        "| tx_id | merchant | product | paid_at | paid_amount |"
        " consumption_kind | merchant_order_no |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    total = 0
    for idx, r in enumerate(records):
        minor = r["paid_amount_minor"]
        total += minor
        lines.append(
            f"| {r.get('tx_id', f'tx-{idx}')} | {r.get('merchant', '合成超市')} "
            f"| {r.get('product', '超市采买')} "
            f"| {r.get('paid_at', '2026-12-05T10:00:00+08:00')} "
            f"| {_yuan(minor)} "
            f"| {r.get('consumption_kind', 'ordinary_consumption')} "
            f"| {r.get('merchant_order_no', f'mo-{idx}')} |"
        )
    lines.append(f"明细笔数: {len(records)}")
    lines.append(f"支出合计: {_yuan(total)}")
    if empty_declared and not records:
        lines.append("空结果声明: 该查询区间无支出记录")
    env = {
        "format_version": "lingguang-payment-envelope-1.0",
        "request": {"range_start": start, "range_end": end},
        "text": "\n".join(lines),
        "warnings": list(warnings or []),
    }
    return json.dumps(env, ensure_ascii=False).encode("utf-8")


class OfflineLgAdapter:
    """离线 PaymentQueryAdapter：返回合成灵光真实 envelope 字节，绝不执行 CLI。"""

    def __init__(self, handler, *, fail_submit: Exception | None = None):
        self.handler = handler
        self.fail_submit = fail_submit
        self.submit_count = 0
        self.get_answer_count = 0
        self._ranges: dict[str, tuple[str, str]] = {}
        self._qids: dict[str, str] = {}

    def submit(self, intent):
        self.submit_count += 1
        self._ranges[intent.local_uuid] = (intent.range_start, intent.range_end)
        if self.fail_submit is not None:
            raise self.fail_submit
        qid = f"q-offline-{self.submit_count:04d}"
        self._qids[local_key(intent.local_uuid)] = qid
        return SubmissionReceipt(query_id=qid)

    def get_answer(self, reference: QueryReference):
        self.get_answer_count += 1
        start, end = self._ranges[reference.local_uuid]
        raw = self.handler(start, end)
        return RawCapture(
            capture_id=reference.local_uuid,
            observed_range_start=start, observed_range_end=end,
            captured_at=iso(now()), raw_bytes=raw,
            warnings=[], query_id=reference.query_id,
            local_uuid=reference.local_uuid,
        )

    def recover_by_local_uuid(self, local_uuid: str):
        qid = self._qids.get(local_key(local_uuid))
        return QueryReference(local_uuid=local_uuid, query_id=qid) if qid else None


def local_key(local_uuid: str) -> str:
    return f"uuid:{local_uuid}"


def _lg_real_cfg(**overrides) -> dict:
    cfg = {
        "kind": "lingguang_cli",
        "account_id": "acc-pay-1",
        "coverage_start": R_START,
    }
    cfg.update(overrides)
    return cfg


def _tb_real_cfg(**overrides) -> dict:
    cfg = {
        "kind": "taobao_webbridge",
        "account_id": "acc-tb-1",
        "coverage_start": R_START,
    }
    cfg.update(overrides)
    return cfg


def _card_html(oid: str, day: str, amount_text: str = "实付款￥50.00") -> str:
    return (
        '<div class="trade-bought-list-order-container--abc">'
        f'<span class="shopInfoOrderTime--t">{day}</span>'
        '<div class="shopInfoNameContainer--c">'
        '<span class="shopInfoName--n">虚构文具店</span></div>'
        f'<span class="shopInfoOrderId--x">订单号: {oid}</span>'
        '<span class="shopInfoStatus--s">卖家已发货</span>'
        '<div class="itemRow"><span class="titleText--t">合成商品A</span></div>'
        '<div class="trade-bought-col-order-payment--p">'
        f'<span class="priceReal--pr">{amount_text}</span></div>'
        '</div>'
    )


def _tb_page(page_no: int, cards: list[str], *,
             has_next: bool = False, is_last: bool = True) -> dict:
    next_cursor = f"cursor-{page_no + 1}" if has_next else None
    return {
        "page_no": page_no,
        "page_cursor": f"cursor-{page_no}",
        "next_cursor": next_cursor,
        "has_next_page": has_next,
        "is_last_page": is_last,
        "still_loading": False,
        "ready_state": "complete",
        "card_count_dom": len(cards),
        "cards_html": cards,
        "parse_status": "ok",
        "errors": [],
        "warnings": [],
        "empty_text_matched": False,
        "url_origin_path": "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm",
    }


def _tb_result(start: str, end: str, pages: list[dict], **overrides) -> dict:
    start_day, end_day = tbo.local_day_bounds(start, end)
    result = {
        "login_status": "LOGGED_IN",
        "filter_applied": True,
        "filter_range": [start_day, end_day],
        "pages": pages,
        "warnings": [],
        "errors": [],
        "unexplained_warnings": [],
        "hit_page_limit": False,
        "timed_out": False,
        "complete": True,
    }
    result.update(overrides)
    return result


class FakeTbTransport:
    def __init__(self, result: dict):
        self.result = result
        self.calls: list[dict] = []

    def collect(self, **kwargs):
        self.calls.append(kwargs)
        return json.loads(json.dumps(self.result))


def test_builtin_parsers_registered_in_fresh_subprocess():
    script = (
        "from bookkeeper.services.structuring import PARSER_REGISTRY, default_parser_version;"
        "assert ('payment', 'lingguang-payment-text-1.0') in PARSER_REGISTRY;"
        "assert ('order', 'taobao-order-1.0') in PARSER_REGISTRY;"
        "assert default_parser_version('payment') == 'mock-lingguang-payment-1.0';"
        "assert default_parser_version('order') == 'mock-taobao-order-1.0';"
        "import bookkeeper.services.structuring as s;"
        "s.PARSER_REGISTRY.pop(('payment', 'lingguang-payment-text-1.0'));"
        "import importlib; importlib.reload(s);"
        "assert ('payment', 'lingguang-payment-text-1.0') in s.PARSER_REGISTRY;"
        "assert s.default_parser_version('payment') == 'mock-lingguang-payment-1.0';"
        "print('OK')"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=PROJECT_ROOT, env=env,
        text=True, capture_output=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"


def test_build_context_restores_popped_real_parsers_idempotently(
        course_registry, tmp_path):
    saved_lg = PARSER_REGISTRY.get(LG_KEY)
    saved_tb = PARSER_REGISTRY.get(TB_KEY)
    PARSER_REGISTRY.pop(LG_KEY, None)
    PARSER_REGISTRY.pop(TB_KEY, None)
    try:
        assert LG_KEY not in PARSER_REGISTRY
        cfg = {"sources": [_lg_real_cfg(), _tb_real_cfg()]}
        ctx1 = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt")
        assert LG_KEY in PARSER_REGISTRY and TB_KEY in PARSER_REGISTRY
        ctx2 = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt")
        assert len(ctx1.sources) == 2 and len(ctx2.sources) == 2
        assert default_parser_version("payment") == "mock-lingguang-payment-1.0"
        assert default_parser_version("order") == "mock-taobao-order-1.0"
    finally:
        if saved_lg is not None:
            PARSER_REGISTRY[LG_KEY] = saved_lg
        if saved_tb is not None:
            PARSER_REGISTRY[TB_KEY] = saved_tb


def test_lingguang_cli_defaults_permissions_and_adapter_overrides(
        course_registry, tmp_path, monkeypatch):
    def _forbid_run(*args, **kwargs):
        raise AssertionError("构建适配器不得执行子进程")
    monkeypatch.setattr(subprocess, "run", _forbid_run)

    rt = tmp_path / "runtime"
    ctx = build_run_context(course_registry, {"sources": [_lg_real_cfg()]},
                            runtime_dir=rt)
    src = ctx.sources[0]
    assert src.source_id == "alipay_lingguang"
    assert src.source_type == "payment"
    assert src.overlap_days == 0
    assert src.parser_version == LG_REAL_VERSION
    assert isinstance(src.adapter, LingguangCliPaymentAdapter)
    sidecar = rt / "lingguang-sidecar"
    assert src.adapter.sidecar_dir == sidecar
    assert sidecar.is_dir()
    assert stat.S_IMODE(sidecar.stat().st_mode) == 0o700
    assert stat.S_IMODE(rt.stat().st_mode) == 0o700
    assert ctx.lock_dir == rt / "locks"
    assert ctx.evidence_store.root == rt / "evidence"
    assert src.adapter.cli_path == "lingguang"
    assert src.adapter.get_answer_wait_seconds == 45
    assert src.adapter.process_timeout_seconds == 120

    custom = object()
    ctx2 = build_run_context(
        course_registry,
        {"sources": [_lg_real_cfg(source_id="lg-x", cli_path="/custom/lg",
                                  get_answer_wait_seconds=30,
                                  process_timeout_seconds=60)]},
        runtime_dir=tmp_path / "rt2",
        adapter_overrides={"lg-x": custom},
    )
    assert ctx2.sources[0].adapter is custom
    assert ctx2.sources[0].adapter is not None

    with pytest.raises(ValueError):
        build_run_context(course_registry, {"sources": [_lg_real_cfg(overlap_days=1)]},
                          runtime_dir=tmp_path / "rt3")
    with pytest.raises(ValueError):
        build_run_context(course_registry, {"sources": [_lg_real_cfg(overlap_days=-1)]},
                          runtime_dir=tmp_path / "rt4")
    with pytest.raises(ValueError):
        build_run_context(
            course_registry, {"sources": [_lg_real_cfg(parser_version="other-1.0")]},
            runtime_dir=tmp_path / "rt5")
    with pytest.raises(ValueError):
        build_run_context(
            course_registry, {"sources": [_lg_real_cfg(source_type="order")]},
            runtime_dir=tmp_path / "rt6")


def test_taobao_webbridge_loopback_and_offline_build(
        course_registry, tmp_path, monkeypatch):
    import urllib.request

    def _forbid_http(*args, **kwargs):
        raise AssertionError("构建 transport/适配器不得发 HTTP")
    monkeypatch.setattr(urllib.request, "urlopen", _forbid_http)

    rt = tmp_path / "rt"
    ctx = build_run_context(
        course_registry,
        {"sources": [_tb_real_cfg(max_pages=7, time_budget_seconds=33.0)]},
        runtime_dir=rt)
    src = ctx.sources[0]
    assert src.source_id == "taobao"
    assert src.source_type == "order"
    assert src.parser_version == TB_REAL_VERSION
    assert isinstance(src.adapter, TaobaoWebBridgeAdapter)
    assert isinstance(src.adapter.transport, WebBridgeHttpTransport)
    assert src.adapter.transport.base_url == "http://127.0.0.1:10086/command"
    assert src.adapter.private_dir == rt / "taobao-private"
    assert src.adapter.max_pages == 7
    assert src.adapter.time_budget_seconds == 33.0

    ctx2 = build_run_context(
        course_registry,
        {"sources": [_tb_real_cfg(base_url="http://localhost:10086/command",
                                  session="custom-sess")]},
        runtime_dir=tmp_path / "rt2")
    assert ctx2.sources[0].adapter.transport.base_url == "http://localhost:10086/command"
    assert ctx2.sources[0].adapter.transport.session == "custom-sess"

    for bad_url in (
        "http://example.com/command",
        "http://192.168.1.10:10086/command",
        "http://127.0.0.1.evil.example/command",
        "not-a-url",
        "http://0.0.0.0:10086/command",
    ):
        with pytest.raises(ValueError):
            build_run_context(
                course_registry, {"sources": [_tb_real_cfg(base_url=bad_url)]},
                runtime_dir=tmp_path / "bad_rt")


def test_secret_fields_and_values_rejected_without_echo(
        course_registry, tmp_path):
    marker = "SENSITIVE-MARKER-9f8e7d6c"
    for bad_key in ("cookie", "Cookie", "AUTHORIZATION", "password",
                    "my_secret_field", "accessToken", "api_key"):
        cfg = {"sources": [_lg_real_cfg(**{bad_key: marker})]}
        with pytest.raises(ValueError) as ei:
            build_run_context(course_registry, cfg, runtime_dir=tmp_path / "sec_rt")
        assert marker not in str(ei.value)
        assert "sources[0]" in str(ei.value)
        # 拒绝秘密时不得创建 runtime_dir
        assert not (tmp_path / "sec_rt").exists()

    for bad_val in (f"Cookie: session={marker}", f"set-cookie: a=b; {marker}"):
        cfg = {"sources": [_tb_real_cfg(scenario={"note": bad_val})]}
        with pytest.raises(ValueError) as ei:
            build_run_context(course_registry, cfg, runtime_dir=tmp_path / "sec_rt2")
        assert marker not in str(ei.value)
        assert "sources[0]" in str(ei.value)


def test_runtime_dir_containment_for_real_kinds(
        course_registry, tmp_path, monkeypatch):
    fake_proj = tmp_path / "fake_project"
    (fake_proj / "local-private").mkdir(parents=True)
    monkeypatch.setattr(source_assembly, "PROJECT_ROOT", fake_proj)

    bad_rt = fake_proj / "build_runtime"
    with pytest.raises(ValueError):
        build_run_context(course_registry, {"sources": [_lg_real_cfg()]},
                          runtime_dir=bad_rt)
    assert not bad_rt.exists(), "越界 runtime_dir 不得先被创建"

    ok_rt = fake_proj / "local-private" / "m7-rt"
    ctx = build_run_context(course_registry, {"sources": [_lg_real_cfg()]},
                            runtime_dir=ok_rt)
    assert ctx.sources[0].adapter.sidecar_dir.parent == ok_rt
    assert stat.S_IMODE(ok_rt.stat().st_mode) == 0o700

    outside_rt = tmp_path / "outside_runtime"
    build_run_context(course_registry, {"sources": [_tb_real_cfg()]},
                      runtime_dir=outside_rt)

    # mock kind 不受项目目录限制
    mock_rt = fake_proj / "mock_rt"
    build_run_context(
        course_registry,
        {"sources": [{"kind": "mock_taobao", "source_id": "mt1",
                      "account_id": "a1", "coverage_start": R_START}]},
        runtime_dir=mock_rt)

    with pytest.raises(ValueError):
        build_run_context(course_registry, {"sources": [_lg_real_cfg()]},
                          runtime_dir=None)


def test_mock_kinds_scenario_paths_common_fields_and_errors(
        course_registry, tmp_path):
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    scenario_path = cfg_dir / "scen.yaml"
    scenario_path.write_text(
        "orders:\n"
        f"  - range: ['{R_START}', '{R_END}']\n"
        "    response:\n"
        "      declared_count: 1\n"
        "      records:\n"
        "        - order_id: 'ord-m1'\n"
        "          merchant: '合成店'\n"
        "          product: '超市采买'\n"
        "          ordered_at: '2026-12-05T12:00:00+08:00'\n"
        "          display_amount_minor: 5000\n"
        "          order_status: 'paid'\n",
        encoding="utf-8")
    config_file = cfg_dir / "sources.json"
    config_file.write_text(json.dumps({
        "sources": [{
            "kind": "mock_taobao", "source_id": "mt-rel",
            "account_id": "acc1", "coverage_start": R_START,
            "scenario_path": "scen.yaml",
            "order_account_scope": [["other_src", "other_acc"]],
        }]
    }), encoding="utf-8")

    ctx = build_run_context(course_registry, config_file, runtime_dir=tmp_path / "mrt")
    src = ctx.sources[0]
    assert isinstance(src.adapter, MockTaobaoAdapter)
    assert src.source_type == "order"
    assert src.overlap_days == 1
    assert src.parser_version == "mock-taobao-order-1.0"
    assert src.order_account_scope == [("other_src", "other_acc")]
    assert src.adapter.scenario["orders"][0]["response"]["records"][0]["order_id"] == "ord-m1"

    # 兼容直接 list 配置与内联 scenario
    ctx_list = build_run_context(
        course_registry,
        [{"kind": "mock_lingguang", "source_id": "ml1", "account_id": "a1",
          "coverage_start": R_START, "overlap_days": 0,
          "scenario": {"queries": []},
          "parser_version": "mock-lingguang-payment-1.0"}],
        runtime_dir=tmp_path / "mrt2")
    assert isinstance(ctx_list.sources[0].adapter, MockLingguangAdapter)
    assert ctx_list.sources[0].overlap_days == 0

    base = {"kind": "mock_taobao", "source_id": "mt1", "account_id": "a1",
            "coverage_start": R_START}
    # 重复 (source_id, account_id)
    with pytest.raises(ValueError):
        build_run_context(course_registry, {"sources": [base, dict(base)]},
                          runtime_dir=tmp_path / "e1")
    for bad_field in ({"source_id": "a/b"}, {"source_id": "a\\b"},
                     {"source_id": ""}, {"account_id": ""},
                     {"coverage_start": "2026-13-01"}, {"coverage_start": ""}):
        item = {**base, **bad_field}
        with pytest.raises(ValueError):
            build_run_context(course_registry, {"sources": [item]},
                              runtime_dir=tmp_path / "e2")
    with pytest.raises(ValueError):
        build_run_context(course_registry, {"sources": [dict(base, kind="nope")]},
                          runtime_dir=tmp_path / "e3")
    with pytest.raises(ValueError):
        build_run_context(
            course_registry,
            {"sources": [dict(base, parser_version="not-registered-1.0")]},
            runtime_dir=tmp_path / "e4")
    with pytest.raises(ValueError):
        build_run_context(
            course_registry,
            {"sources": [dict(base, parser_version="mock-lingguang-payment-1.0")]},
            runtime_dir=tmp_path / "e5")


def test_full_chain_real_parsers_and_replay(
        conn, tmp_path, course_registry):
    lg_stub = OfflineLgAdapter(lambda s, e: make_lg_envelope(
        s, e, [{"tx_id": "tx-real-100", "paid_amount_minor": 5000,
                "merchant_order_no": "990000000000000100"}]))
    tb_cfg = _tb_real_cfg(source_id="tb-real", account_id="acc-tb",
                          order_account_scope=None)
    lg_cfg = _lg_real_cfg(source_id="lg-real", account_id="acc-pay",
                          order_account_scope=[["tb-real", "acc-tb"]])
    cfg = {"sources": [lg_cfg, tb_cfg]}
    ctx = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt",
                            adapter_overrides={"lg-real": lg_stub})
    # 给真实淘宝适配器注入纯内存 fake transport（不发 HTTP）
    tb_src = next(s for s in ctx.sources if s.source_id == "tb-real")
    tb_transport = FakeTbTransport(_tb_result(
        R_START, R_END,
        [_tb_page(1, [_card_html("990000000000000100", "2026-12-05")])]))
    tb_src.adapter.transport = tb_transport

    summary = run_batch(conn, "b-m7-real-chain", course_registry, context=ctx,
                        collect_until=R_END, target_period="2026-12")
    assert summary["result"] == "completed", summary

    pr = conn.execute(
        "SELECT parser_version, status FROM parse_run").fetchall()
    assert {r["parser_version"] for r in pr} == {LG_REAL_VERSION, TB_REAL_VERSION}
    assert all(r["status"] == "succeeded" for r in pr)

    obs = conn.execute("SELECT * FROM observation").fetchall()
    assert {o["record_type"] for o in obs} == {"payment", "order"}
    entries = conn.execute("SELECT * FROM ledger_entry").fetchall()
    assert len(entries) == 1 and entries[0]["amount_minor"] == 5000
    cursors = conn.execute(
        "SELECT source_id, validated_cursor FROM source_cursor").fetchall()
    assert {r["source_id"]: r["validated_cursor"] for r in cursors} == {
        "lg-real": R_END, "tb-real": R_END}

    counts_before = {
        t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        for t in ("observation", "parse_run", "economic_event", "ledger_entry",
                  "capture_record")
    }
    summary2 = run_batch(conn, "b-m7-real-chain", course_registry, context=ctx,
                         collect_until=R_END, target_period="2026-12")
    assert summary2["replay"] is True
    counts_after = {
        t: conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
        for t in counts_before
    }
    assert counts_after == counts_before
    assert len(tb_transport.calls) == 1  # 游标已推进，重放不重复调用 transport


def test_real_and_mock_parser_selection_do_not_mix(
        conn, tmp_path, course_registry):
    mock_scenario = {
        "queries": [{
            "range": [R_START, R_END],
            "answer": {"status": "ok", "declared_count": 1,
                       "source_total_minor": 1234,
                       "records": [{
                           "tx_id": "mock-tx-1", "merchant": "模拟超市",
                           "product": "超市采买", "paid_at": "2026-12-06T09:00:00+08:00",
                           "paid_amount_minor": 1234,
                           "consumption_kind": "ordinary_consumption",
                           "merchant_order_no": "m-mo-1"}]},
        }]
    }
    cfg = {"sources": [
        {"kind": "mock_lingguang", "source_id": "mock-lg", "account_id": "a1",
         "coverage_start": R_START, "scenario": mock_scenario},
        _lg_real_cfg(source_id="real-lg", account_id="a2"),
    ]}
    ctx = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "rt",
                            adapter_overrides={
                                "real-lg": OfflineLgAdapter(
                                    lambda s, e: make_lg_envelope(s, e, []))})
    assert ctx.sources[0].parser_version == "mock-lingguang-payment-1.0"
    assert ctx.sources[1].parser_version == LG_REAL_VERSION

    run_batch(conn, "b-mix-1", course_registry, context=ctx, collect_until=R_END)
    versions = {r["parser_version"] for r in conn.execute(
        "SELECT DISTINCT parser_version FROM parse_run").fetchall()}
    assert "mock-lingguang-payment-1.0" in versions
    assert LG_REAL_VERSION in versions
    # mock 默认仍未被真实解析器覆盖
    assert default_parser_version("payment") == "mock-lingguang-payment-1.0"


def test_lg_unexplained_warnings_fail_without_cursor_or_observation(
        conn, tmp_path, course_registry):
    stub = OfflineLgAdapter(lambda s, e: make_lg_envelope(
        s, e, [{"tx_id": "tx-warn", "paid_amount_minor": 8800}],
        warnings=["上游未知截断警告XYZ"]))
    ctx = build_run_context(
        course_registry, {"sources": [_lg_real_cfg(source_id="lg-warn")]},
        runtime_dir=tmp_path / "rt", adapter_overrides={"lg-warn": stub})

    summary = run_batch(conn, "b-lg-warn", course_registry, context=ctx,
                        collect_until=R_END)
    assert summary["result"] == "completed_with_open_issues"
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM ledger_entry").fetchone()["c"] == 0
    cur = conn.execute(
        "SELECT validated_cursor FROM source_cursor WHERE source_id='lg-warn'"
    ).fetchone()
    assert cur is None or cur["validated_cursor"] is None
    gaps = conn.execute(
        "SELECT status FROM coverage_gap WHERE source_id='lg-warn'").fetchall()
    assert gaps and all(g["status"] in ("open", "refilling") for g in gaps)
    pr = conn.execute("SELECT status, error FROM parse_run").fetchone()
    assert pr["status"] == "failed_deterministic"
    assert "unexplained_warnings" in pr["error"]


def test_lg_adapter_error_and_no_repeat_ask_on_replay(
        conn, tmp_path, course_registry):
    err = AdapterError("submit failed unknown", retryable=True,
                       failure_scope="source_range",
                       submission_certainty="unknown")
    stub = OfflineLgAdapter(lambda s, e: b"", fail_submit=err)
    ctx = build_run_context(
        course_registry, {"sources": [_lg_real_cfg(source_id="lg-fail")]},
        runtime_dir=tmp_path / "rt", adapter_overrides={"lg-fail": stub})

    summary = run_batch(conn, "b-lg-fail", course_registry, context=ctx,
                        collect_until=R_END)
    assert summary["result"] == "completed_with_open_issues"
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    cur = conn.execute(
        "SELECT validated_cursor FROM source_cursor WHERE source_id='lg-fail'"
    ).fetchone()
    assert cur is None or cur["validated_cursor"] is None
    assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE status IN"
                        " ('open','refilling')").fetchone()["c"] >= 1
    submit_calls_first = stub.submit_count

    # 同批次重放不重复发起无法确定提交状态的查询
    run_batch(conn, "b-lg-fail", course_registry, context=ctx, collect_until=R_END)
    assert stub.submit_count == submit_calls_first


def test_tb_out_of_range_and_partial_page_fail_closed(
        conn, tmp_path, course_registry):
    # 1) 区间外订单：真实淘宝适配器整批拒绝
    out_result = _tb_result(R_START, R_END, [
        _tb_page(1, [_card_html("990000000000000901", "2026-11-20")])])
    tb_src_cfg = _tb_real_cfg(source_id="tb-out")
    ctx1 = build_run_context(course_registry, {"sources": [tb_src_cfg]},
                             runtime_dir=tmp_path / "rt1")
    ctx1.sources[0].adapter.transport = FakeTbTransport(out_result)

    s1 = run_batch(conn, "b-tb-out", course_registry, context=ctx1,
                   collect_until=R_END)
    assert s1["result"] == "completed_with_open_issues"
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    cur1 = conn.execute("SELECT validated_cursor FROM source_cursor"
                        " WHERE source_id='tb-out'").fetchone()
    assert cur1 is None or cur1["validated_cursor"] is None
    assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE source_id='tb-out'"
                        " AND status='open'").fetchone()["c"] >= 1

    # 2) 部分页（下一页未确认）：真实淘宝适配器拒绝，不进 parser 成功路径
    partial_result = _tb_result(R_START, R_END, [
        _tb_page(1, [_card_html("990000000000000902", "2026-12-05")],
                 has_next=True, is_last=False)])
    ctx2 = build_run_context(course_registry, {"sources": [_tb_real_cfg(
        source_id="tb-part", account_id="acc-tb-2")]},
        runtime_dir=tmp_path / "rt2")
    ctx2.sources[0].adapter.transport = FakeTbTransport(partial_result)
    s2 = run_batch(conn, "b-tb-part", course_registry, context=ctx2,
                   collect_until=R_END)
    assert s2["result"] == "completed_with_open_issues"
    assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
    cur2 = conn.execute("SELECT validated_cursor FROM source_cursor"
                        " WHERE source_id='tb-part'").fetchone()
    assert cur2 is None or cur2["validated_cursor"] is None
    pr2 = conn.execute("SELECT COUNT(*) c FROM parse_run pr"
                       " JOIN capture_record cr ON pr.capture_id=cr.capture_id"
                       " WHERE cr.source_id='tb-part'").fetchone()["c"]
    assert pr2 == 0  # 适配器层硬失败，不产生有效解析运行


def test_cli_path_config_field_passthrough(course_registry, tmp_path):
    ctx = build_run_context(
        course_registry,
        {"sources": [_lg_real_cfg(cli_path="/opt/fake/bin/lingguang")],
         "evidence_root": str(tmp_path / "custom_ev"),
         "lock_dir": str(tmp_path / "custom_lk")},
        runtime_dir=tmp_path / "rt")
    assert ctx.sources[0].adapter.cli_path == "/opt/fake/bin/lingguang"
    assert ctx.evidence_store.root == tmp_path / "custom_ev"
    assert ctx.lock_dir == tmp_path / "custom_lk"


# ---------------- PLAN_APPROVED v1.2 审查整改回归（M-04 / M-05 / M-06 / M-10 / M-11a） ----------------

def test_m04_scenario_path_and_inline_secret_rejected_pure_phase(
        course_registry, tmp_path):
    import yaml
    from bookkeeper.services.scheduling import run_preflight

    marker1 = "MARKER-SECRET-SESSION-001"
    marker2 = "MARKER-SECRET-AUTH-002"

    cases_yaml = [
        # 1) response.warnings 中 Set-Cookie 字符串值
        "orders:\n"
        "  - range: ['2026-12-01', '2026-12-15']\n"
        "    response:\n"
        "      warnings:\n"
        f"        - 'Set-Cookie: session={marker1}'\n",
        # 2) 记录内 Cookie 键
        "orders:\n"
        "  - range: ['2026-12-01', '2026-12-15']\n"
        "    response:\n"
        "      records:\n"
        "        - order_id: '99-1'\n"
        f"          Cookie: '{marker1}'\n",
        # 3) authorization_header 键
        "orders:\n"
        "  - range: ['2026-12-01', '2026-12-15']\n"
        "    response:\n"
        f"      authorization_header: 'Bearer {marker2}'\n",
    ]
    for idx, text in enumerate(cases_yaml):
        cfg_dir = tmp_path / f"cfg{idx}"
        cfg_dir.mkdir()
        (cfg_dir / "bad.yaml").write_text(text, encoding="utf-8")
        cfg = {"sources": [{
            "kind": "mock_taobao", "source_id": f"mt-bad-{idx}",
            "account_id": "a1", "coverage_start": R_START,
            "scenario_path": str(cfg_dir / "bad.yaml"),
        }]}
        rt = tmp_path / f"rt_secret_never_{idx}"
        with pytest.raises(ValueError) as ei:
            build_run_context(course_registry, cfg, runtime_dir=rt,
                              config_dir=cfg_dir)
        assert marker1 not in str(ei.value) and marker2 not in str(ei.value)
        assert not rt.exists(), "秘密拒绝必须发生在 runtime_dir 创建之前"

        import sqlite3
        from bookkeeper.storage import migrate as run_migrate
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        run_migrate(c)
        try:
            pf = run_preflight(c, course_registry, sources_config=cfg)
        finally:
            c.close()
        assert pf["status"] == "degraded"
        assert "sources_config_valid" in pf["failed_checks"]
        pf_text = json.dumps(pf, ensure_ascii=False)
        assert marker1 not in pf_text and marker2 not in pf_text

    # 4) 内联 scenario 秘密 & 非 dict scenario（拒绝且 preflight sources_config_valid=False）
    for bad_scen in ({"warnings": ["cookie: abc=secret-xyz"]}, ["not-a-dict"]):
        cfg = {"sources": [{
            "kind": "mock_taobao", "source_id": "mt-inline-bad",
            "account_id": "a1", "coverage_start": R_START,
            "scenario": bad_scen,
        }]}
        rt = tmp_path / "rt_inline_bad"
        with pytest.raises(ValueError):
            build_run_context(course_registry, cfg, runtime_dir=rt)
        assert not rt.exists()
        import sqlite3
        from bookkeeper.storage import migrate as run_migrate
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        run_migrate(c)
        try:
            pf = run_preflight(c, course_registry, sources_config=cfg)
        finally:
            c.close()
        assert pf["status"] == "degraded"
        assert "sources_config_valid" in pf["failed_checks"]
        assert "secret-xyz" not in json.dumps(pf)


def test_m05_loopback_url_strict_and_preflight(course_registry, tmp_path):
    import sqlite3
    from bookkeeper.storage import migrate as run_migrate
    from bookkeeper.services.scheduling import run_preflight

    bad_urls = [
        "file://127.0.0.1/etc/hosts",
        "ftp://127.0.0.1/command",
        "http://user:SECRET-PASS@127.0.0.1:10086/command",
        "http://evil.com@127.0.0.1:10086/command",
        "http://127.0.0.1:99999/command",
        "http://127.0.0.1:abc/command",
    ]
    for u in bad_urls:
        cfg = {"sources": [_tb_real_cfg(base_url=u)]}
        with pytest.raises(ValueError) as ei:
            build_run_context(course_registry, cfg, runtime_dir=tmp_path / "u_rt")
        assert "SECRET-PASS" not in str(ei.value)
        assert u not in str(ei.value), "错误消息不得拼接完整 URL"

        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        run_migrate(c)
        try:
            pf = run_preflight(c, course_registry, sources_config=cfg)
        finally:
            c.close()
        assert pf["status"] == "degraded"
        assert "sources_config_valid" in pf["failed_checks"]
        assert "SECRET-PASS" not in json.dumps(pf) and u not in json.dumps(pf)

    for good in ("http://127.0.0.1:10086/command", "http://localhost:10086/command"):
        cfg = {"sources": [_tb_real_cfg(base_url=good)]}
        ctx = build_run_context(course_registry, cfg, runtime_dir=tmp_path / "ok_u")
        assert ctx.sources[0].adapter.transport.base_url == good
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        run_migrate(c)
        try:
            pf = run_preflight(c, course_registry, sources_config=cfg,
                               runtime_dir=tmp_path / "ok_u")
        finally:
            c.close()
        assert pf["status"] == "ok", pf


def test_m06_strict_types_no_echo_and_cli_exit2_json(course_registry, tmp_path):
    from bookkeeper.services.scheduling import run_preflight
    import sqlite3
    from bookkeeper.storage import migrate as run_migrate

    # (kind, field, bad_value, marker)
    bad_cases = [
        ("taobao_webbridge", "time_budget_seconds", "NOT-A-NUMBER-SECRET", "NOT-A-NUMBER-SECRET"),
        ("taobao_webbridge", "time_budget_seconds", float("inf"), None),
        ("taobao_webbridge", "time_budget_seconds", True, None),
        ("taobao_webbridge", "max_pages", True, None),
        ("taobao_webbridge", "max_pages", 0, None),
        ("taobao_webbridge", "session", {"x": "SECRET-SESS-123"}, "SECRET-SESS-123"),
        ("lingguang_cli", "process_timeout_seconds", "SECRET-TIMEOUT-778899", "SECRET-TIMEOUT-778899"),
        ("lingguang_cli", "process_timeout_seconds", -5, None),
        ("lingguang_cli", "process_timeout_seconds", float("nan"), None),
        ("lingguang_cli", "get_answer_wait_seconds", 1.5, None),
        ("lingguang_cli", "get_answer_wait_seconds", True, None),
        ("lingguang_cli", "get_answer_wait_seconds", 0, None),
        ("lingguang_cli", "sidecar_dir", {"k": "SECRET-SIDECAR-99"}, "SECRET-SIDECAR-99"),
        ("lingguang_cli", "sidecar_dir", 12345, None),
        ("lingguang_cli", "overlap_days", True, None),
        ("lingguang_cli", "overlap_days", "0", None),
        ("mock_taobao", "parser_version", "PV-SECRET-XYZ", "PV-SECRET-XYZ"),
        ("mock_taobao", "parser_version", ["PV-LIST"], None),
        ("mock_taobao", "overlap_days", 1.5, None),
    ]
    for kind, field, val, marker in bad_cases:
        item = ({"kind": kind, "account_id": "a1", "coverage_start": R_START,
                 field: val})
        cfg = {"sources": [item]}
        rt = tmp_path / "bad_type_rt"
        with pytest.raises(ValueError) as ei:
            build_run_context(course_registry, cfg, runtime_dir=rt)
        assert not isinstance(ei.value, TypeError)
        if marker:
            assert marker not in str(ei.value), (field, str(ei.value))
        assert not rt.exists()
        # preflight 同样纯校验报 degraded（不回显标记）
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        run_migrate(c)
        try:
            pf = run_preflight(c, course_registry, sources_config=cfg)
        finally:
            c.close()
        assert pf["status"] == "degraded"
        if marker:
            assert marker not in json.dumps(pf)

    # 子进程 CLI：run-batch 与 schedule trigger 对 reviewer 复现配置均 rc==2、JSON error、无标记
    import subprocess as sp
    import sys as _sys
    cli_cases = [
        ("taobao_webbridge", "time_budget_seconds", "NOT-A-NUMBER-SECRET", "NOT-A-NUMBER-SECRET"),
        ("lingguang_cli", "process_timeout_seconds", "SECRET-TIMEOUT-778899", "SECRET-TIMEOUT-778899"),
        ("lingguang_cli", "sidecar_dir", "SECRET-SIDECAR-PATH-99", None),
        ("mock_taobao", "parser_version", "PV-SECRET-XYZ", "PV-SECRET-XYZ"),
    ]
    # sidecar_dir 用非 str 值（dict 含标记但不含 cookie: 等字样）
    cli_cases[2] = ("lingguang_cli", "sidecar_dir", {"bad": "SECRET-SIDECAR-99"},
                    "SECRET-SIDECAR-99")

    for idx, (kind, field, val, marker) in enumerate(cli_cases):
        p = tmp_path / f"cli_bad_{idx}.json"
        base = {"kind": kind, "account_id": "a1", "coverage_start": R_START,
                field: val}
        if kind == "mock_taobao":
            base["source_id"] = "mt-cli-bad"
        p.write_text(json.dumps({"sources": [base]}), encoding="utf-8")
        db = tmp_path / f"cli_bad_{idx}.db"
        rt = tmp_path / f"cli_bad_rt_{idx}"
        env = dict(os.environ)
        env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
        for args in [
            ["run-batch", f"b-cli-bad-{idx}", "--sources-config", str(p),
             "--db", str(db), "--runtime-dir", str(rt), "--collect-until", R_END],
            ["schedule", "trigger", "weekly", "--scheduled-at", "2026-12-15T09:00:00+08:00",
             "--sources-config", str(p), "--db", str(db), "--runtime-dir", str(rt)],
        ]:
            proc = sp.run([_sys.executable, "-m", "bookkeeper.cli.main", *args],
                          cwd=PROJECT_ROOT, env=env, text=True,
                          capture_output=True, timeout=30)
            assert proc.returncode == 2, (args, proc.returncode, proc.stderr)
            body = json.loads(proc.stdout.strip())
            assert body["status"] == "error"
            all_text = proc.stdout + proc.stderr
            for m in (marker, "NOT-A-NUMBER-SECRET", "SECRET-TIMEOUT-778899",
                      "PV-SECRET-XYZ", "SECRET-SIDECAR-99"):
                if m:
                    assert m not in all_text


def test_m10_non_parsefailure_exception_safe_failure_and_recoverable(
        conn, tmp_path, course_registry):
    from bookkeeper.adapters.base import RawCapture
    from bookkeeper.domain.timeutil import iso, now
    from bookkeeper.services.parsers import mock_taobao_order
    from bookkeeper.services.structuring import PARSER_REGISTRY, register_parser

    ver = "m10-crash-test-1.0"
    marker = "synthetic SECRET-MARKER"

    def raising_parse(raw_bytes, *, platform, account):
        raise RuntimeError(marker)

    class OrderRawAdapter:
        def capture(self, request):
            raw = json.dumps({
                "range": [request.range_start, request.range_end],
                "declared_count": 0, "empty_declared": True,
                "records": [], "warnings": [],
            }).encode()
            return RawCapture(
                capture_id=request.local_uuid,
                observed_range_start=request.range_start,
                observed_range_end=request.range_end,
                captured_at=iso(now()), raw_bytes=raw, warnings=[])

    register_parser("order", ver, raising_parse, default=False)
    try:
        cfg = {"sources": [{
            "kind": "mock_taobao", "source_id": "tb-m10", "account_id": "acc-m10",
            "coverage_start": "2026-12-01", "overlap_days": 0,
            "parser_version": ver, "scenario": {"orders": []},
        }]}
        ctx = build_run_context(
            course_registry, cfg, runtime_dir=tmp_path / "rt",
            adapter_overrides={"tb-m10": OrderRawAdapter()})

        s1 = run_batch(conn, "b-m10-1", course_registry, context=ctx,
                       collect_until="2026-12-10")
        assert s1["result"] == "completed_with_open_issues"
        assert conn.execute("SELECT COUNT(*) c FROM observation").fetchone()["c"] == 0
        cur = conn.execute("SELECT validated_cursor FROM source_cursor"
                           " WHERE source_id='tb-m10'").fetchone()
        assert cur is None or cur["validated_cursor"] is None
        cap = conn.execute("SELECT capture_status FROM capture_record"
                           " WHERE batch_key='b-m10-1'").fetchone()
        assert cap["capture_status"] == "failed"
        gaps = conn.execute("SELECT status, reason FROM coverage_gap"
                            " WHERE source_id='tb-m10'").fetchall()
        assert gaps and all(g["status"] == "open" for g in gaps)
        pr = conn.execute("SELECT status, error FROM parse_run").fetchone()
        assert pr["status"] == "failed_deterministic"
        assert "RuntimeError" in pr["error"] and marker not in pr["error"]

        for r in conn.execute("SELECT decision FROM audit_record WHERE decision IS NOT NULL").fetchall():
            assert marker not in r["decision"]
        for r in conn.execute("SELECT failure_reason FROM capture_record WHERE failure_reason IS NOT NULL").fetchall():
            assert marker not in r["failure_reason"]

        # 修复解析器后新批次缺口补采恢复，缺口 resolved、游标推进
        PARSER_REGISTRY[("order", ver)] = mock_taobao_order.parse
        s2 = run_batch(conn, "b-m10-2", course_registry, context=ctx,
                       collect_until="2026-12-10")
        assert s2["result"] == "completed", s2
        assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE status='open'"
                            ).fetchone()["c"] == 0
        assert conn.execute("SELECT COUNT(*) c FROM coverage_gap WHERE status='resolved'"
                            ).fetchone()["c"] >= 1
        assert conn.execute("SELECT validated_cursor FROM source_cursor"
                            " WHERE source_id='tb-m10'").fetchone()["validated_cursor"] == "2026-12-10"
    finally:
        PARSER_REGISTRY.pop(("order", ver), None)


def test_m11a_preflight_consistency_and_nonmutating_builtin_check(
        course_registry, tmp_path, monkeypatch):
    import sqlite3
    from bookkeeper.services import source_assembly as sa
    from bookkeeper.services.scheduling import run_preflight
    from bookkeeper.storage import migrate as run_migrate

    # 1) 重复 (source_id, account_id) → preflight degraded sources_config_valid=False
    dup_item = {"kind": "mock_taobao", "source_id": "dup1", "account_id": "a1",
                "coverage_start": R_START}
    dup_cfg = {"sources": [dup_item, dict(dup_item)]}
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    run_migrate(c)
    try:
        pf_dup = run_preflight(c, course_registry, sources_config=dup_cfg)
    finally:
        c.close()
    assert pf_dup["status"] == "degraded"
    assert "sources_config_valid" in pf_dup["failed_checks"]

    # 2) mock parser_version 类型不匹配 → 纯校验 ValueError + preflight sources_config_valid=False
    mism_cfg = {"sources": [{
        "kind": "mock_taobao", "source_id": "mism", "account_id": "a1",
        "coverage_start": R_START, "parser_version": "mock-lingguang-payment-1.0",
    }]}
    with pytest.raises(ValueError):
        sa.normalize_sources_pure(mism_cfg)
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    run_migrate(c)
    try:
        pf_mism = run_preflight(c, course_registry, sources_config=mism_cfg)
    finally:
        c.close()
    assert pf_mism["status"] == "degraded"
    assert "sources_config_valid" in pf_mism["failed_checks"]

    # 3) 真实 runtime_dir 项目边界在 preflight 与装配一致（monkeypatch PROJECT_ROOT 不碰真实目录）
    fake_proj = tmp_path / "fake_proj"
    (fake_proj / "local-private").mkdir(parents=True)
    monkeypatch.setattr(sa, "PROJECT_ROOT", fake_proj)
    cli_file = tmp_path / "fake_lg_cli"
    cli_file.write_text("#!/bin/sh\n", encoding="utf-8")
    bad_rt = fake_proj / "build_rt"
    lg_item = {"kind": "lingguang_cli", "account_id": "a1", "coverage_start": R_START,
               "cli_path": str(cli_file)}
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    run_migrate(c)
    try:
        pf_bound = run_preflight(c, course_registry, runtime_dir=bad_rt,
                                 sources_config={"sources": [lg_item]})
        assert pf_bound["status"] == "degraded"
        assert "sources_config_valid" in pf_bound["failed_checks"]
        with pytest.raises(ValueError):
            build_run_context(course_registry, {"sources": [lg_item]}, runtime_dir=bad_rt)
        assert not bad_rt.exists()

        # local-private 内合法目录 + 存在 cli_path → preflight ok（cli 文件存在不执行）
        good_rt = fake_proj / "local-private" / "rt1"
        pf_ok = run_preflight(c, course_registry, runtime_dir=good_rt,
                              sources_config={"sources": [lg_item]})
        assert pf_ok["status"] == "ok", pf_ok
        assert not good_rt.exists(), "preflight 不创建目录"

        # 4) 内置真实 parser 被测试 pop 后 preflight 仍识别可用且不修改 PARSER_REGISTRY
        lg_key = ("payment", "lingguang-payment-text-1.0")
        saved = PARSER_REGISTRY.pop(lg_key, None)
        try:
            assert lg_key not in PARSER_REGISTRY
            pf_pop = run_preflight(c, course_registry, runtime_dir=good_rt,
                                   sources_config={"sources": [lg_item]})
            assert pf_pop["status"] == "ok", pf_pop
            assert lg_key not in PARSER_REGISTRY, "preflight 不得修改 PARSER_REGISTRY"
        finally:
            if saved is not None:
                PARSER_REGISTRY[lg_key] = saved
    finally:
        c.close()
