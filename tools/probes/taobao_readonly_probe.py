#!/usr/bin/env python3
"""M7 淘宝真实只读飞线探针（非正式适配器，不接入账本／游标／CLI）。

仅通过本机 Kimi WebBridge（http://127.0.0.1:10086）复用用户现有 Chrome
登录会话做只读观察：
- 不读取、导出、打印 Cookie 或任何浏览器凭据文件；
- 不 import 历史参考脚本；不使用 /root/.openclaw 或明文登录态备份；
- 登录状态非 LOGGED_IN 时立即停止自动页面步骤（不绕过风控）；
- 硬上限：最多读取当前订单列表一页、最多抽取 5 条订单摘要；默认不翻页、
  不刷新、不打开详情（--open-detail 时仅只读打开首条详情 1 次）；
- 原始订单、卡片 HTML、截图与完整抽取 JSON 只写入 local-private/probes/taobao/；
- stdout 仅输出脱敏摘要（订单号用 SHA-256 前 12 位代替，不含商户名、商品名、
  金额数值或完整 URL 查询参数）。

用法（需已通过其他方式在 session 中打开订单页）：
    python3 tools/probes/taobao_readonly_probe.py --no-navigate
或在会话内首次打开订单列表首页（仅一次 navigate）：
    python3 tools/probes/taobao_readonly_probe.py --navigate
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

WEBBRIDGE_URL = "http://127.0.0.1:10086/command"
SESSION = "taobao-readonly-probe-m7"
GROUP_TITLE = "淘宝只读探针M7"
ORDER_LIST_URL = (
    "https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm"
)
ORDER_LIST_PATH = "/trade/itemlist/list_bought_items.htm"

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PRIVATE_DIR = PROJECT_ROOT / "local-private" / "probes" / "taobao"

# 探针硬上限（不可通过参数放大）
MAX_ORDERS = 5
MAX_DETAIL_PAGES = 1
LOCAL_TZ = timezone(timedelta(hours=8))

# 页面内只读 JS：选择器矩阵、登录分类、分页/完整性表达、前 N 条摘要抽取。
# 全部数据仅经 WebBridge 返回给本地探针进程，随后写入私有目录。
JS_PROBE = r"""
(() => {
  const maxOrders = __MAX_ORDERS__;
  const u = new URL(location.href);
  const text = document.body ? document.body.innerText : '';
  const sel = (root, s) => { try { return root.querySelector(s); } catch(e) { return null; } };
  const selAll = (root, s) => { try { return Array.from(root.querySelectorAll(s)); } catch(e) { return []; } };

  const selectorMatrix = {
    new_container: '[class*="trade-bought-list-order-container"]',
    new_shop_time: '[class*="shopInfoOrderTime"]',
    new_shop_name: '[class*="shopInfoName"]',
    new_order_id_class: '[class*="shopInfoOrderId"]',
    new_status_class: '[class*="shopInfoStatus"]',
    new_title: '[class*="titleText"]',
    new_price_real: '[class*="priceReal"]',
    old_bought_table: '.bought-table-mod',
    old_order_item: '[class*="order-item"]',
    old_js_order: '[class*="js-order-container"]',
    old_date: '[class*="date"]',
    old_item_title: '[class*="item-title"]',
  };
  const selectorHits = {};
  for (const [k, s] of Object.entries(selectorMatrix)) {
    selectorHits[k] = selAll(document, s).length;
  }

  // 登录分类（URL + 内容关键词，不读取 Cookie）
  let loginStatus = 'UNKNOWN';
  if (u.hostname === 'login.taobao.com' || u.pathname.includes('login')) {
    loginStatus = 'NEED_LOGIN';
  } else if (
    u.hostname === 'passport.taobao.com' && u.pathname.includes('identity_verify')
  ) {
    loginStatus = 'NEED_VERIFY';
  } else if (
    ['身份验证', '获取验证码', '短信验证', '安全验证', '为了您的账户安全']
      .some(k => text.includes(k))
  ) {
    loginStatus = 'NEED_VERIFY';
  } else if (
    u.origin === 'https://buyertrade.taobao.com' &&
    u.pathname === '/trade/itemlist/list_bought_items.htm' &&
    (text.includes('已买到的宝贝') || text.includes('订单号')) &&
    (selAll(document, selectorMatrix.new_container).length > 0 ||
     selAll(document, '.bought-table-mod').length > 0)
  ) {
    loginStatus = 'LOGGED_IN';
  } else if (text.includes('请登录') || u.hostname.startsWith('login.')) {
    loginStatus = 'NEED_LOGIN';
  }

  // 分页与加载完整性表达
  const pagerTexts = Array.from(new Set(
    selAll(document, '[class*="pagination"], [class*="pager"], [class*="Pagination"]')
      .map(el => (el.innerText || '').trim().replace(/\s+/g, ' '))
      .filter(Boolean)
  )).slice(0, 5);
  const pagerItemNums = selAll(document, '[class*="pagination"] li, [class*="pagination"] a')
    .map(el => (el.innerText || '').trim())
    .filter(s => /^\d+$/.test(s))
    .map(Number);
  const maxPageNum = pagerItemNums.length ? Math.max(...pagerItemNums) : null;
  const bodyTotalMatches = Array.from(new Set(
    text.match(/共\s*[\d,]+\s*(?:笔|条|个|页)[^\n]{0,15}/g) || []
  )).slice(0, 10);
  const loadingEls = selAll(document, '[class*="loading"], [class*="spin"], [aria-busy="true"]')
    .filter(el => el.offsetParent !== null).length;
  const hasEmptyText = ['暂无订单', '没有相关订单', '没有找到', '空空如也']
    .some(k => text.includes(k));
  const hasSwitchOldVersion = text.includes('切回旧版');
  const hasExportEntry = text.includes('导出订单');

  // 全页日期范围观察（仅聚合 min/max 日期与卡片计数，不抽取额外订单摘要）
  const containers = selAll(document, selectorMatrix.new_container);
  const allDates = [];
  for (const c of containers) {
    const raw = sel(c, '[class*="shopInfoOrderTime"]');
    const m = raw && (raw.innerText || '').match(/(\d{4})-(\d{2})-(\d{2})/);
    if (m) allDates.push(`${m[1]}-${m[2]}-${m[3]}`);
  }
  allDates.sort();

  // 前 N 条订单摘要抽取（N <= 5）
  const orders = [];
  for (let i = 0; i < Math.min(containers.length, maxOrders); i++) {
    const c = containers[i];
    const timeEl = sel(c, '[class*="shopInfoOrderTime"]');
    const idEl = sel(c, '[class*="shopInfoOrderId"]');
    const shopEl = sel(c, '[class*="shopInfoName"]');
    const statusEl = sel(c, '[class*="shopInfoStatus"]');
    const realEl = sel(c, '[class*="priceReal"]');
    const titleEls = selAll(c, '[class*="titleText"]');

    // 订单详情链接（仅取 href，不点击）
    const links = selAll(c, 'a[href]');
    let detailHref = null;
    for (const a of links) {
      try {
        const lu = new URL(a.href);
        if (lu.searchParams.get('bizOrderId') ||
            (lu.pathname.includes('orderDetail') && lu.searchParams.get('biz_order_id'))) {
          detailHref = a.href;
          break;
        }
      } catch (e) {}
    }
    const rawTime = timeEl ? (timeEl.innerText || '').trim() : '';
    const rawIdText = idEl ? (idEl.innerText || '').trim() : '';
    let orderId = null;
    const idMatch = rawIdText.match(/(\d{10,25})/);
    if (idMatch) orderId = idMatch[1];
    if (!orderId && detailHref) {
      try { orderId = new URL(detailHref).searchParams.get('bizOrderId'); } catch (e) {}
    }

    // 卡片内所有价格块（保留标签上下文以便区分 商品金额/实付款/含运费/单价）
    const priceBlocks = selAll(c, '[class*="trade-price-container"]').map(el => ({
      text: (el.innerText || '').trim(),
      classes: typeof el.className === 'string' ? el.className : '',
    }));
    // 商品金额列候选（排除 payment 列与 itemInfoColPrice）
    const cardText = (c.innerText || '').trim();
    const realRaw = realEl ? (realEl.innerText || '').trim() : '';
    const parseYuanMinor = (s) => {
      const m = (s || '').replace(/,/g, '').match(/([￥¥])\s*(\d+)(?:\.(\d{1,2}))?/);
      if (!m) return null;
      const yuan = Number(m[2]);
      const frac = Number(((m[3] || '0') + '0').slice(0, 2));
      return yuan * 100 + frac;
    };
    let actualPaidMinor = parseYuanMinor(realRaw);
    if (actualPaidMinor === null) {
      const pm = cardText.match(/实付款\s*[￥¥]?\s*([\d,]+(?:\.\d{1,2})?)/);
      if (pm) actualPaidMinor = parseYuanMinor(pm[1]);
    }

    orders.push({
      page_index: i,
      css_locator: `[class*="trade-bought-list-order-container"]:nth-of-type-check[data-probe-index="${i}"]`,
      raw_locator: `querySelectorAll('[class*="trade-bought-list-order-container"]')[${i}]`,
      order_id: orderId,
      order_time_raw: rawTime,
      merchant: shopEl ? (shopEl.innerText || '').trim() : null,
      items: titleEls.map(el => (el.innerText || '').trim()).filter(Boolean),
      item_count_in_card: titleEls.length,
      status_text: statusEl ? (statusEl.innerText || '').trim() : null,
      actual_paid_raw: realRaw || null,
      actual_paid_minor: actualPaidMinor,
      price_blocks: priceBlocks,
      detail_href: detailHref,
      is_zero_paid: actualPaidMinor === 0,
      has_refund_keyword: cardText.includes('退款') || cardText.includes('售后'),
      card_text: cardText,
      outer_html: c.outerHTML,
    });
  }

  return {
    url_origin_path: u.origin + u.pathname,
    url_search_keys: Array.from(u.searchParams.keys()),
    page_title: document.title,
    ready_state: document.readyState,
    login_status: loginStatus,
    selector_hits: selectorHits,
    card_count_new: containers.length,
    all_card_dates_min: allDates.length ? allDates[0] : null,
    all_card_dates_max: allDates.length ? allDates[allDates.length - 1] : null,
    all_card_dates_count: allDates.length,
    pagination: {
      pager_texts: pagerTexts,
      max_page_num_seen: maxPageNum,
      body_total_texts: bodyTotalMatches,
      has_next_page_kw: text.includes('下一页'),
      has_prev_page_kw: text.includes('上一页'),
      has_empty_text: hasEmptyText,
      visible_loading_elements: loadingEls,
      has_switch_old_version: hasSwitchOldVersion,
      has_export_entry: hasExportEntry,
    },
    extracted_orders: orders,
  };
})()
"""


def webbridge(action: str, args: dict | None = None, timeout: int = 40) -> dict:
    payload = {
        "action": action,
        "args": args or {},
        "session": SESSION,
    }
    req = urllib.request.Request(
        WEBBRIDGE_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if not body.get("ok"):
        raise RuntimeError(f"webbridge_error:{json.dumps(body, ensure_ascii=False)[:200]}")
    return body.get("data") or {}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def mask_order_id(oid: str | None) -> str | None:
    if not oid:
        return None
    return f"sha256_12:{sha256_bytes(oid.encode())[:12]}(len={len(oid)})"


def main() -> int:
    parser = argparse.ArgumentParser(description="M7 淘宝只读飞线探针")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--navigate", action="store_true",
                       help="在会话中新建标签页打开订单列表首页（仅一次）")
    group.add_argument("--no-navigate", action="store_true",
                       help="复用会话当前标签页，不导航不刷新（默认）")
    parser.add_argument("--max-orders", type=int, default=5)
    parser.add_argument("--open-detail", action="store_true",
                        help="必要时只读打开第 1 条订单详情 1 次确认字段来源")
    args = parser.parse_args()

    start_ts = datetime.now(LOCAL_TZ)
    PRIVATE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = start_ts.strftime("%Y%m%d_%H%M%S")
    tool_trace: list[str] = []

    nav_info = None
    if args.navigate:
        nav_info = webbridge("navigate", {
            "url": ORDER_LIST_URL,
            "newTab": True,
            "group_title": GROUP_TITLE,
        }, timeout=45)
        tool_trace.append("webbridge.navigate:newTab:order_list")
        time.sleep(4)  # 单次固定等待，不反复刷新

    max_orders = max(1, min(args.max_orders, MAX_ORDERS))
    js = JS_PROBE.replace("__MAX_ORDERS__", str(max_orders))
    eval_res = webbridge("evaluate", {"code": js}, timeout=30)
    data = eval_res.get("value") or {}
    tool_trace.append("webbridge.evaluate:login_selectors_pagination_summary")
    # 安全兜底：非 LOGGED_IN 一律丢弃任何候选订单记录，只保留状态诊断
    if data.get("login_status") != "LOGGED_IN":
        data["extracted_orders"] = []

    # 截图保存到私有目录
    shot_path = PRIVATE_DIR / f"taobao_probe_list_{stamp}.png"
    webbridge("screenshot", {
        "format": "png", "path": str(shot_path)
    }, timeout=30)
    tool_trace.append("webbridge.screenshot:viewport_private")

    html_items = [o.get("outer_html", "") for o in data.get("extracted_orders", [])]
    html_bytes = ("\n<!-- card separator -->\n".join(html_items)).encode("utf-8")
    html_path = PRIVATE_DIR / f"taobao_probe_cards_{stamp}.html"
    html_path.write_bytes(html_bytes)

    # 必要时只读打开 1 条订单详情（新标签页，单次）
    detail_data = None
    if (args.open_detail and data.get("login_status") == "LOGGED_IN"
            and data.get("extracted_orders")):
        first_href = data["extracted_orders"][0].get("detail_href")
        if first_href:
            webbridge("navigate", {
                "url": first_href, "newTab": True, "group_title": GROUP_TITLE
            }, timeout=45)
            tool_trace.append("webbridge.navigate:newTab:single_order_detail")
            time.sleep(4)
            detail_js = r"""
(() => {
  const u = new URL(location.href);
  const t = document.body ? document.body.innerText : '';
  const labelHits = {};
  for (const kw of ['订单号', '商品总价', '实付款', '运费', '优惠', '订单状态', '创建时间', '付款时间', '退款']) {
    labelHits[kw] = t.includes(kw);
  }
  // 返回脱敏标签上下文片段（仅标签名附近是否命中 + 页面类型），全文存私有 JSON
  return {
    url_origin_path: u.origin + u.pathname,
    url_search_keys: Array.from(u.searchParams.keys()),
    title: document.title,
    is_verify_page: u.hostname === 'passport.taobao.com' || t.includes('身份验证'),
    body_text_len: t.length,
    label_hits: labelHits,
    body_text_private: t,
  };
})()
"""
            dres = webbridge("evaluate", {"code": detail_js}, timeout=30)
            detail_data = dres.get("value") or {}
            tool_trace.append("webbridge.evaluate:detail_labels_readonly")

    # 组装 RawCapture 候选信封（仅本地契约观察，不入库）
    raw_envelope = {
        "probe": "taobao-readonly-flyline",
        "requested_range": None,  # 本探针按范围选项读取当前订单列表首页
        "observed_date_span_all_cards": [
            data.get("all_card_dates_min"), data.get("all_card_dates_max")
        ],
        "page_complete_for_interval": False,
        "pagination": data.get("pagination"),
        "records": [
            {k: v for k, v in o.items() if k != "outer_html"}
            for o in data.get("extracted_orders", [])
        ],
        "warnings": [],
        "tool_trace": list(tool_trace),
    }
    # 如实记录非阻断观察警告（仅私有 JSON 内记录，不在公开摘要打印敏感内容）
    raw_envelope["warnings"] = [
        "single_page_not_full_interval",
        "unfiltered_default_tab_only",
    ]
    raw_bytes = json.dumps(raw_envelope, ensure_ascii=False).encode("utf-8")

    end_ts = datetime.now(LOCAL_TZ)
    evidence_payload = {
        "started_at": start_ts.isoformat(),
        "ended_at": end_ts.isoformat(),
        "account_alias": "chrome_default_taobao_session（用户本人已授权账户，昵称脱敏）",
        "manual_takeover_note": "若首次导航遇到身份验证页，由用户手动完成验证；探针脚本本身不处理验证",
        "nav_info_sanitized": (
            {"url_origin_path": "/".join(str(nav_info.get("url", "")).split("/")[:3]) +
             ("/" + str(nav_info.get("url", "")).split("/", 3)[3].split("?")[0]
              if len(str(nav_info.get("url", "")).split("/")) > 3 else "")}
            if nav_info else None
        ),
        "raw_capture_candidate": {
            "observed_range_start": data.get("all_card_dates_min"),
            "observed_range_end_exclusive": (
                (datetime.fromisoformat(data["all_card_dates_max"]) + timedelta(days=1)).date().isoformat()
                if data.get("all_card_dates_max") else None
            ),
            "captured_at": end_ts.isoformat(),
            "raw_bytes_sha256": sha256_bytes(raw_bytes),
            "raw_bytes_len": len(raw_bytes),
            "source_record_count": data.get("card_count_new"),
            "extracted_summary_count": len(data.get("extracted_orders", [])),
            "source_total_minor": None,
            "warnings_private_only": raw_envelope["warnings"],
            "tool_trace": tool_trace,
        },
        "page_observation": data,
        "detail_observation_private": detail_data,
    }
    # 去掉 html 重复以减小主 JSON，卡片 HTML 单独文件保存
    for o in evidence_payload["page_observation"].get("extracted_orders", []):
        o.pop("outer_html", None)

    json_path = PRIVATE_DIR / f"taobao_probe_run_{stamp}.json"
    json_path.write_bytes(json.dumps(evidence_payload, ensure_ascii=False, indent=2).encode("utf-8"))

    files_meta = []
    for p in (json_path, html_path, shot_path):
        files_meta.append({
            "path": str(p.relative_to(PROJECT_ROOT)),
            "size_bytes": p.stat().st_size,
            "sha256": sha256_bytes(p.read_bytes()),
        })

    # stdout 仅脱敏摘要
    safe_orders = []
    for o in data.get("extracted_orders", []):
        safe_orders.append({
            "page_index": o["page_index"],
            "order_id_fingerprint": mask_order_id(o.get("order_id")),
            "has_order_time": bool(o.get("order_time_raw")),
            "order_time_format_ok": bool(re.search(r"\d{4}-\d{2}-\d{2}", o.get("order_time_raw") or "")),
            "has_merchant": bool(o.get("merchant")),
            "item_count": o.get("item_count_in_card"),
            "status_text": o.get("status_text"),  # 状态词不含个人信息，保留以核对状态映射
            "has_actual_paid": o.get("actual_paid_minor") is not None,
            "is_zero_paid": o.get("is_zero_paid"),
            "has_refund_keyword": o.get("has_refund_keyword"),
            "price_block_count": len(o.get("price_blocks") or []),
            "price_block_labels": [
                re.sub(r"[￥¥]?\s*[\d,.]+", "<AMT>", pb.get("text", "")).splitlines()[0]
                for pb in (o.get("price_blocks") or [])[:4]
            ],
            "has_detail_href": bool(o.get("detail_href")),
        })

    summary = {
        "conclusion_login_status": data.get("login_status"),
        "url_origin_path": data.get("url_origin_path"),
        "page_title": data.get("page_title"),
        "selector_hits": data.get("selector_hits"),
        "card_count_new": data.get("card_count_new"),
        "all_card_dates_min": data.get("all_card_dates_min"),
        "all_card_dates_max": data.get("all_card_dates_max"),
        "pagination": data.get("pagination"),
        "extracted_count": len(safe_orders),
        "orders_sanitized": safe_orders,
        "detail_opened": detail_data is not None,
        "detail_sanitized": (
            {k: v for k, v in detail_data.items() if k != "body_text_private"}
            if detail_data else None
        ),
        "private_files": files_meta,
        "tool_trace": tool_trace,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))

    status = data.get("login_status")
    if status != "LOGGED_IN":
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
