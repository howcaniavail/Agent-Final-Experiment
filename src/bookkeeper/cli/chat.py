"""本地终端互动会话（`issues chat`）：展示 → 抽取 → 确认 → 提交反馈。

只做编排、提交前当前库预检与失败审计对账，不改内核状态机与计数规则：
- 预览用 build_interaction_pack（纯派生，不重复计数），候选状态实时重查 issue 表；
- 只有已在本批投递且当前 pending 的 5 个问题类型（映射到 3 个主答案字段）进入 LLM；
- 用户确认前后各做一次预检；只有确认且实际调用 submit_feedback 后才可能写库；
- 每次候选提交使用新 feedback_batch_id；submit_feedback 抛出受控异常后按本 feedback_batch_id 审计对账；
- 会话轮数有上限，rounds_used 仅统计实际向用户发起输入提示的轮数。
"""
from __future__ import annotations

import json
import re
import sqlite3
import uuid
from collections.abc import Callable

import click
import typer

from bookkeeper.llm.config import LLMError
from bookkeeper.llm.feedback_extract import (
    VALID_CONSUMPTION_KINDS,
    extract_feedback_answers,
)
from bookkeeper.services.interaction import (
    SECTION_EARLIER,
    SECTION_LAST_MONTH,
    SECTION_NEW,
    SECTION_NOTIFICATIONS,
    build_interaction_pack,
    submit_feedback,
)
from bookkeeper.services.locks import LockBusy
from bookkeeper.services.rules import Registry

EXIT_WORDS = frozenset({"退出", "exit", "quit", "q"})

_ANSWERABLE_FIELDS = {
    "classification": "category",
    "precedent_conflict": "category",
    "consumption_kind_unknown": "consumption_kind",
    "amount_unknown": "amount_minor",
    "posting_gate_unmet": "amount_minor",
}

_ISSUE_TYPE_LABELS = {
    "classification": "选择分类",
    "precedent_conflict": "分类先例冲突裁定",
    "consumption_kind_unknown": "确认消费属性",
    "amount_unknown": "确认实际支付金额",
    "posting_gate_unmet": "确认入账金额",
}

_SAFE_ERROR_CODE = re.compile(
    r"^(?:llm|feedback|issue|batch|report|vision)_[a-z0-9_]{1,80}"
    r"(?::[a-z0-9_]{1,40})?$")
_SAFE_EXCEPTION_TYPE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,60}$")


def _safe_error_code(exc: Exception, default: str) -> str:
    text = str(exc)
    return text if _SAFE_ERROR_CODE.fullmatch(text) else default


def _safe_exception_type(exc: Exception) -> str:
    name = type(exc).__name__
    return name if _SAFE_EXCEPTION_TYPE.fullmatch(name) else "Exception"


def _fmt_amount(minor: int | None) -> str:
    if minor is None:
        return "金额未知"
    sign = "-" if minor < 0 else ""
    value = abs(minor)
    return f"{sign}{value // 100}.{value % 100:02d}元"


def _resolve_batch_key(conn: sqlite3.Connection, batch_key: str | None) -> str:
    if batch_key is not None:
        row = conn.execute("SELECT batch_key FROM batch WHERE batch_key=?",
                           (batch_key,)).fetchone()
        if row is None:
            raise ValueError(f"批次不存在: {batch_key}")
        return batch_key
    row = conn.execute(
        "SELECT batch_id FROM audit_record WHERE action='deliver_issue'"
        " AND batch_id IS NOT NULL ORDER BY timestamp DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is not None:
        return row["batch_id"]
    row = conn.execute(
        "SELECT batch_key FROM batch ORDER BY rowid DESC LIMIT 1").fetchone()
    if row is None:
        raise ValueError("尚无可用批次，请先运行 run-batch 或 schedule trigger")
    return row["batch_key"]


def _has_delivery(conn: sqlite3.Connection, batch_key: str,
                  issue_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM audit_record WHERE action='deliver_issue'"
        " AND batch_id=? AND issue_id=? LIMIT 1",
        (batch_key, issue_id),
    ).fetchone() is not None


def _issue_row(conn: sqlite3.Connection, issue_id: str):
    return conn.execute(
        "SELECT issue_id, issue_type, status, no_progress_count, scope"
        " FROM issue WHERE issue_id=?", (issue_id,),
    ).fetchone()


def _event_brief(conn: sqlite3.Connection, scope: str) -> dict:
    if not scope.startswith("event:"):
        return {"merchant": None, "business_time": None,
                "event_amount_minor": None}
    event_id = scope.split(":", 1)[1]
    row = conn.execute(
        "SELECT business_time, amount_minor FROM economic_event WHERE event_id=?",
        (event_id,)).fetchone()
    obs = conn.execute(
        "SELECT o.normalized_fields FROM observation o"
        " JOIN event_observation eo ON o.observation_id=eo.observation_id"
        " WHERE eo.event_id=?", (event_id,)).fetchall()
    merchant = None
    for item in obs:
        merchant = merchant or json.loads(item["normalized_fields"]).get("merchant")
    return {
        "merchant": merchant,
        "business_time": row["business_time"] if row else None,
        "event_amount_minor": row["amount_minor"] if row else None,
    }


def _enrich_items(conn: sqlite3.Connection, raw_items: list[dict]) -> list[dict]:
    enriched = []
    for item in raw_items:
        brief = _event_brief(conn, item["scope"])
        enriched.append({**item, **brief})
    return enriched


def _echo_pack_items(echo: Callable[[str], None], items: list[dict]) -> None:
    for index, item in enumerate(items, start=1):
        merchant = item.get("merchant") or item["scope"]
        kind_label = _ISSUE_TYPE_LABELS.get(item["issue_type"], item["issue_type"])
        time_part = f"｜时间：{item['business_time']}" if item.get("business_time") else ""
        echo(f"  {index}. [{kind_label}] 商户/来源：{merchant}｜"
             f"金额：{_fmt_amount(item.get('event_amount_minor'))}{time_part}")
        echo(f"     需确认：{item['missing']}｜剩余提问次数：{item['remaining_attempts']}")
        echo(f"     不答后果：{item['fallback_consequence']}")


def _validate_answers_for_issues(conn: sqlite3.Connection, answers: list[dict],
                                 batch_key: str, registry: Registry) -> None:
    """结合提交瞬间的数据库状态核验投递、pending 状态、类型与字段白名单。"""
    if not isinstance(answers, list) or not answers or len(answers) > 100:
        raise ValueError("feedback_answers_invalid")
    seen: set[str] = set()
    for answer in answers:
        if not isinstance(answer, dict):
            raise ValueError("feedback_answer_not_object")
        issue_id = answer.get("issue_id")
        if (not isinstance(issue_id, str) or not 1 <= len(issue_id) <= 200
                or issue_id in seen):
            raise ValueError("feedback_issue_id_invalid")
        seen.add(issue_id)
        row = _issue_row(conn, issue_id)
        if row is None or row["status"] != "pending":
            raise ValueError(f"feedback_issue_not_pending:{issue_id}")
        if not _has_delivery(conn, batch_key, issue_id):
            raise ValueError(f"feedback_issue_not_delivered:{issue_id}")
        field = _ANSWERABLE_FIELDS.get(row["issue_type"])
        if field is None or answer.get(field) is None:
            raise ValueError(f"feedback_field_mismatch:{issue_id}")
        extra = set(answer) - {field, "issue_id", "precedent_scope"}
        if extra or ("precedent_scope" in answer and field != "category"):
            raise ValueError(f"feedback_extra_field:{issue_id}")
        if "precedent_scope" in answer and answer["precedent_scope"] not in (
                "single_event", "scenario"):
            raise ValueError(f"feedback_precedent_scope_invalid:{issue_id}")
        value = answer[field]
        if field == "category":
            if not isinstance(value, str) or not registry.category_exists(value):
                raise ValueError(f"feedback_category_invalid:{issue_id}")
        elif field == "consumption_kind":
            if not isinstance(value, str) or value not in VALID_CONSUMPTION_KINDS:
                raise ValueError(f"feedback_kind_invalid:{issue_id}")
        elif type(value) is not int or value < 0:
            raise ValueError(f"feedback_amount_invalid:{issue_id}")


def _format_answer_line(answer: dict, item: dict, registry: Registry) -> str:
    merchant = item.get("merchant") or item["scope"]
    parts = []
    if "category" in answer:
        cid = answer["category"]
        parts.append(f"类目：{cid}（{registry.categories.get(cid, cid)}）")
    if "consumption_kind" in answer:
        parts.append(f"消费属性：{answer['consumption_kind']}")
    if "amount_minor" in answer:
        parts.append(f"金额：{_fmt_amount(answer['amount_minor'])}"
                     f"（{answer['amount_minor']}分）")
    if answer.get("precedent_scope") == "scenario":
        parts.append("适用范围：同类场景可复用（scenario）")
    return f"  - 商户/来源「{merchant}」→ " + "，".join(parts)


def _untouched_pending_for_batch(conn: sqlite3.Connection, batch_key: str,
                                 touched_ids: set[str]) -> list[dict]:
    """与 submit_feedback 的未触及标记集合一致：本批投递过且当前 pending。"""
    rows = conn.execute(
        "SELECT i.issue_id, i.issue_type, i.scope, i.no_progress_count"
        " FROM issue i WHERE i.status='pending' AND EXISTS ("
        " SELECT 1 FROM audit_record a WHERE a.action='deliver_issue'"
        " AND a.batch_id=? AND a.issue_id=i.issue_id) ORDER BY i.issue_id",
        (batch_key,),
    ).fetchall()
    result = []
    for row in rows:
        if row["issue_id"] in touched_ids:
            continue
        item = dict(row)
        item.update(_event_brief(conn, row["scope"]))
        result.append(item)
    return result


def _reconcile_failed_submission(conn: sqlite3.Connection, batch_key: str,
                                 feedback_batch_id: str, answers: list[dict],
                                 exc: Exception) -> dict:
    """submit_feedback 抛出受控异常后按本 feedback_batch_id 审计对账。

    只按本 feedback_batch_id 的守卫/标记/关闭审计重建落库事实。
    """
    guard_rows = conn.execute(
        "SELECT issue_id, result FROM audit_record WHERE action='answer_issue'"
        " AND result IN ('feedback:resolved','feedback:reopened',"
        "'feedback:no_progress') AND batch_id=?"
        " AND json_extract(decision,'$.feedback_batch_id')=?"
        " ORDER BY timestamp, rowid",
        (batch_key, feedback_batch_id),
    ).fetchall()
    answered: list[dict] = []
    answered_ids: set[str] = set()
    for row in guard_rows:
        if row["issue_id"] in answered_ids:
            continue
        answered_ids.add(row["issue_id"])
        answered.append({"issue_id": row["issue_id"],
                         "result": row["result"].split(":", 1)[1]})

    mark_rows = conn.execute(
        "SELECT issue_id FROM audit_record WHERE action='no_progress_mark'"
        " AND result='marked' AND batch_id=?"
        " AND json_extract(decision,'$.feedback_batch_id')=?"
        " ORDER BY timestamp, rowid",
        (batch_key, feedback_batch_id),
    ).fetchall()
    no_progress: list[str] = []
    seen_marks: set[str] = set()
    for row in mark_rows:
        if row["issue_id"] not in seen_marks:
            seen_marks.add(row["issue_id"])
            no_progress.append(row["issue_id"])

    closed = conn.execute(
        "SELECT 1 FROM audit_record WHERE action='feedback_batch_closed'"
        " AND result='applied' AND batch_id=?"
        " AND json_extract(decision,'$.feedback_batch_id')=? LIMIT 1",
        (batch_key, feedback_batch_id),
    ).fetchone() is not None
    stage_row = conn.execute(
        "SELECT current_stage FROM batch WHERE batch_key=?",
        (batch_key,)).fetchone()
    unapplied: list[str] = []
    for answer in answers:
        issue_id = answer["issue_id"]
        if issue_id not in answered_ids and issue_id not in unapplied:
            unapplied.append(issue_id)
    if isinstance(exc, sqlite3.Error):
        default_code = "submit_feedback_db_error"
    elif isinstance(exc, (OSError, LockBusy)):
        default_code = "submit_feedback_io_or_lock_error"
    else:
        default_code = "submit_feedback_value_error"
    return {
        "reconciled_after_error": True,
        "reconcile_status": "ok",
        "batch_key": batch_key,
        "feedback_batch_id": feedback_batch_id,
        "answered": answered,
        "no_progress": no_progress,
        "closed": closed,
        "unapplied_answer_issue_ids": unapplied,
        "batch_stage_after_error": stage_row["current_stage"] if stage_row else None,
        "error": _safe_error_code(exc, default_code),
        "exception_type": _safe_exception_type(exc),
    }


def run_interaction_chat(
    conn: sqlite3.Connection,
    registry: Registry,
    *,
    client,
    batch_key: str | None = None,
    max_rounds: int = 10,
    read_line: Callable[[str], str] | None = None,
    confirm_fn: Callable[..., bool] | None = None,
    echo: Callable[[str], None] = typer.echo,
) -> dict:
    """运行有限轮互动会话；返回会话摘要。所有业务写入均经 submit_feedback。"""
    if max_rounds < 1:
        raise ValueError("max_rounds 必须 >= 1")
    resolved_batch = _resolve_batch_key(conn, batch_key)

    def _default_read(prompt_text: str) -> str:
        return typer.prompt(prompt_text, default="", show_default=False)

    def _default_confirm(msg: str, default: bool = True) -> bool:
        return typer.confirm(msg, default=default)

    read = read_line or _default_read
    confirm = confirm_fn or _default_confirm

    echo(f"进入互动会话｜批次：{resolved_batch}｜规则版本：{registry.version}")
    echo("可用自然语言一次回答多笔（如“第1笔算伙食，以后这家店都算伙食”）。")
    echo("输入“退出”结束；提交前会请你确认，确认前不会写入任何数据。")

    submissions: list[dict] = []
    notifications_shown = False
    rounds_used = 0
    stopped_reason = "max_rounds"

    while rounds_used < max_rounds:
        pack = build_interaction_pack(conn, batch_key=resolved_batch,
                                      registry=registry)
        raw_items = (
            pack["sections"][SECTION_NEW]
            + pack["sections"][SECTION_LAST_MONTH]
            + pack["sections"][SECTION_EARLIER]
        )
        all_items = _enrich_items(conn, raw_items)
        notifications = _enrich_items(
            conn, pack["sections"][SECTION_NOTIFICATIONS])

        if not notifications_shown:
            if notifications:
                echo("已兜底事项通知（仅告知，无需回答）：")
                for item in notifications:
                    label = item.get("merchant") or item["scope"]
                    echo(f"  - {label}：{item.get('fallback_action')}"
                         + (f"（{item['note']}）" if item.get("note") else ""))
            notifications_shown = True

        answerable: list[dict] = []
        unsupported: list[dict] = []
        open_items: list[dict] = []
        undelivered: list[dict] = []
        for item in all_items:
            row = _issue_row(conn, item["issue_id"])
            if row is None:
                continue
            current = {**item, "issue_type": row["issue_type"]}
            if row["status"] == "open":
                open_items.append(current)
            elif row["status"] == "pending":
                if row["issue_type"] not in _ANSWERABLE_FIELDS:
                    unsupported.append(current)
                elif _has_delivery(conn, resolved_batch, item["issue_id"]):
                    answerable.append(current)
                else:
                    undelivered.append(current)

        if not answerable:
            if unsupported:
                echo("以下问题需补充凭证或按规则兜底，本命令不直接接收文字答案（仅展示）：")
                for item in unsupported:
                    echo(f"  - [{item['issue_id']}] {item.get('merchant') or item['scope']}："
                         f"{item['issue_type']}｜{item['missing']}")
            if open_items:
                echo("以下问题当前为 open，属待投递／待后续投递处理（本轮不接收回答）：")
                for item in open_items:
                    echo(f"  - {item.get('merchant') or item['scope']}（{item['issue_type']}）")
            if undelivered:
                echo("以下 pending 问题尚无本批投递记录，本轮不接收文字答案：")
                for item in undelivered:
                    echo(f"  - {item.get('merchant') or item['scope']}（{item['issue_type']}）")
            echo("当前没有可通过文字回答的已投递 pending 问题；不读取输入、不调用模型。")
            stopped_reason = "no_open_questions"
            break

        echo(f"\n—— 第 {rounds_used + 1}/{max_rounds} 轮待确认问题 ——")
        _echo_pack_items(echo, answerable)
        if unsupported:
            echo("以下问题需补充凭证或按规则兜底，本命令不直接接收文字答案（仅展示）：")
            for item in unsupported:
                echo(f"  - [{item['issue_id']}] {item.get('merchant') or item['scope']}："
                     f"{item['issue_type']}｜{item['missing']}")
        if open_items:
            echo("另有 open 状态问题待投递／待后续投递处理，本轮不接收其回答：")
            for item in open_items:
                echo(f"  - {item.get('merchant') or item['scope']}（{item['issue_type']}）")

        rounds_used += 1
        try:
            user_text = read("请回答（或输入“退出”）").strip()
        except (EOFError, KeyboardInterrupt, click.exceptions.Abort):
            echo("\n收到结束信号，已退出互动会话。")
            stopped_reason = "aborted"
            break

        if user_text.lower() in EXIT_WORDS:
            echo("已退出互动会话。")
            stopped_reason = "user_exit"
            break
        if not user_text:
            echo("输入为空，未调用模型、未提交任何反馈。")
            continue

        llm_candidates = [{
            "issue_id": item["issue_id"],
            "issue_type": item["issue_type"],
            "merchant": item.get("merchant"),
            "business_time": item.get("business_time"),
            "event_amount_minor": item.get("event_amount_minor"),
            "missing": item["missing"],
        } for item in answerable]

        try:
            answers = extract_feedback_answers(
                items=llm_candidates, user_text=user_text,
                registry=registry, client=client)
        except LLMError as exc:
            code = _safe_error_code(exc, "llm_feedback_extract_error")
            echo(f"模型解析未通过安全校验（{code}），本次未写入任何数据，请换种说法重试。")
            continue

        if not answers:
            echo("没有识别到针对上述问题的明确答案，本次不提交（不会记无进展）。")
            continue

        try:
            _validate_answers_for_issues(
                conn, answers, resolved_batch, registry)
        except ValueError:
            echo("提交前校验未通过，本次未调用 submit_feedback、未写入反馈。")
            continue

        by_id = {i["issue_id"]: i for i in answerable}
        feedback_id = f"fb-chat-{uuid.uuid4().hex}"
        echo("请核对系统从你的话中抽取出的答案：")
        for answer in answers:
            echo(_format_answer_line(answer, by_id[answer["issue_id"]], registry))

        touched_ids = {a["issue_id"] for a in answers}
        untouched = _untouched_pending_for_batch(
            conn, resolved_batch, touched_ids)
        if untouched:
            echo("注意：以下本批已投递且当前 pending 的问题本次未被回答，"
                 "确认提交后将各记 1 次无进展（累计无进展达 3 次可能触发内核兜底）：")
            for item in untouched:
                note = ("｜仅提示计数，本命令不接收其文字答案"
                        if item["issue_type"] not in _ANSWERABLE_FIELDS else "")
                echo(f"  - [{item['issue_id']}] {item.get('merchant') or item['scope']}"
                     f"（{item['issue_type']}，当前无进展 "
                     f"{item['no_progress_count']} 次{note}）")

        try:
            accepted = confirm("确认提交以上反馈？", True)
        except (EOFError, KeyboardInterrupt, click.exceptions.Abort):
            echo("\n未确认提交，本次输入作废。")
            stopped_reason = "aborted"
            break
        if not accepted:
            echo("已取消本次提交，未写入数据。")
            continue

        try:
            _validate_answers_for_issues(
                conn, answers, resolved_batch, registry)
        except ValueError:
            echo("提交前校验未通过，本次未调用 submit_feedback、未写入反馈。")
            continue

        try:
            result = submit_feedback(
                conn, registry, batch_key=resolved_batch,
                feedback_batch_id=feedback_id, answers=answers)
        except (ValueError, sqlite3.Error, OSError, LockBusy) as exc:
            # submit_feedback 抛出受控异常后按本 feedback_batch_id 审计对账；
            # 对账查询自身失败时显式标未知并立即结束，绝不落入零写入分支或继续查库。
            try:
                reconciled = _reconcile_failed_submission(
                    conn, resolved_batch, feedback_id, answers, exc)
            except (sqlite3.Error, OSError):
                safe_exception_type = _safe_exception_type(exc)
                submissions.append({
                    "reconciled_after_error": True,
                    "reconcile_status": "unavailable",
                    "batch_key": resolved_batch,
                    "feedback_batch_id": feedback_id,
                    "answered": None,
                    "no_progress": None,
                    "closed": None,
                    "unapplied_answer_issue_ids": None,
                    "batch_stage_after_error": None,
                    "error": "submit_feedback_reconcile_unavailable",
                    "exception_type": safe_exception_type,
                })
                echo("提交过程发生数据库／锁／I/O 异常，且事后审计对账也未能读取"
                     f"（异常类型：{safe_exception_type}）。")
                echo(f"当前无法确认本包已落库范围（feedback_batch_id={feedback_id}），"
                     "绝不视为零写入或“提交被拒绝”，落库范围未知不等于零写入。")
                echo("请待数据库恢复可读后，用只读查询核对该 feedback_batch_id 的 "
                     "audit_record（answer_issue 守卫审计、no_progress_mark、"
                     "feedback_batch_closed）与相关 issue 状态；或重新运行 issues chat "
                     "基于当前仍为 pending 的问题再次确认。")
                echo("请勿盲目重放或重复作答：不要在对账前按原参数重放原包，"
                     "因为原包可能是半包且部分项已非 pending；会话不做自动重试。")
                stopped_reason = "db_error"
                break
            submissions.append(reconciled)
            if reconciled["closed"]:
                echo("反馈内容已应用并关闭，但批次恢复未完成"
                     f"（当前批次阶段：{reconciled['batch_stage_after_error']}，"
                     f"错误码：{reconciled['error']}）。")
                echo("反馈内容已生效，请勿当作未写入而重复作答；可用相同 "
                     f"feedback_batch_id={feedback_id} 和原始参数经内核 closed 幂等"
                     "恢复再次续跑，后续反馈也会再次尝试恢复。本会话不自动重试恢复。")
            elif reconciled["answered"] or reconciled["no_progress"]:
                echo(f"部分已应用（本反馈未关闭），错误码：{reconciled['error']}。")
                echo("已按本包守卫审计确认应用的回答：")
                for entry in reconciled["answered"]:
                    echo(f"  - {entry['issue_id']}：{entry['result']}")
                if reconciled["no_progress"]:
                    echo("本包已审计的无进展标记：" + "、".join(reconciled["no_progress"]))
                echo("本包尚未应用的答案问题：" + (
                    "、".join(reconciled["unapplied_answer_issue_ids"]) or "无"))
                remaining_untouched = _untouched_pending_for_batch(
                    conn, resolved_batch, touched_ids)
                echo(f"后续步骤尚未完成：剩余未触及 pending 项计数未完成"
                     f"（按原 answers 未触及口径当前为 {len(remaining_untouched)} 项），关闭审计未写入，"
                     "批次恢复未执行；未答项不等于已记无进展，也不会假称批次已恢复。")
                echo("下一轮将重新从数据库读取仍为 pending 的候选，需由你再次确认后"
                     "以新的 feedback_batch_id 提交剩余答案。")
            else:
                echo("数据库未检测到本 feedback_batch_id 的生效写入（首条前拒绝）："
                     f"{feedback_id}（错误码：{reconciled['error']}）。")
            continue

        submissions.append(result)
        for entry in result.get("answered") or []:
            outcome = entry["result"]
            hint = {
                "resolved": "已解决",
                "reopened": "校验未通过已重开（请核对类目ID/金额/消费属性）",
                "no_progress": "记为无进展",
            }.get(outcome, outcome)
            echo(f"  处理结果 {entry['issue_id']}：{hint}")
        if result.get("no_progress"):
            echo(f"本次共 {len(result['no_progress'])} 个问题被记为无进展。")
        fb = result.get("fallbacks") or {}
        if fb.get("deferred"):
            echo(f"本次执行兜底 {len(fb['deferred'])} 个问题（详见已兜底通知）。")
        if fb.get("l4"):
            echo(f"触发 L4 停止写入保护：{fb['l4']}，会话安全终止。")
            stopped_reason = "l4_stop"
            break
        resume = result.get("resume")
        if resume is not None:
            echo(f"内核反馈恢复流程已执行（不重新采集），当前阶段："
                 f"{resume.get('current_stage') or resume.get('stage') or resume.get('result')}")

    if stopped_reason == "max_rounds":
        echo(f"已达到会话最大轮数上限（{max_rounds}），安全退出；可重新运行命令继续。")
    return {
        "batch_key": resolved_batch,
        "rounds_used": rounds_used,
        "stopped_reason": stopped_reason,
        "submissions": submissions,
    }
