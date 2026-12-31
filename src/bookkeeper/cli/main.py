"""本地 CLI（M1）：初始化、注入、跑批次、互动、状态查询。

用法示例（演示时始终显式指定独立 --db）：
    python -m bookkeeper.cli.main init-db --db demo.db
    python -m bookkeeper.cli.main inject obs.json --db demo.db
    python -m bookkeeper.cli.main run-batch weekly-2026-W52 --profile course --db demo.db
    python -m bookkeeper.cli.main schedule preflight --db demo.db
    python -m bookkeeper.cli.main schedule trigger weekly --scheduled-at 2026-12-20T09:00:00+08:00 --db demo.db
    python -m bookkeeper.cli.main metrics --db demo.db
    python -m bookkeeper.cli.main issues list --db demo.db
    python -m bookkeeper.cli.main issues answer <issue_id> --category PE-FOOD --db demo.db
    python -m bookkeeper.cli.main status --db demo.db
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import typer

from bookkeeper.config import Profile, default_db_path
from bookkeeper.domain.models import ObservationPayload
from bookkeeper.services.batch import run_batch
from bookkeeper.services.ingest import inject_observation, register_evidence
from bookkeeper.services.interaction import (
    answer_issue,
    build_interaction_pack,
    submit_feedback,
)
from bookkeeper.services.rules import load_registry
from bookkeeper.storage import connect, migrate

app = typer.Typer(help="周期性个人支出记账智能体 CLI（确定性内核＋可选模型增强）")
issues_app = typer.Typer(help="互动问题")
refunds_app = typer.Typer(help="退款分配（M5A）")
reports_app = typer.Typer(help="周报、月报、年报与快照（M5B／M5C）")
periods_app = typer.Typer(help="月结、年结与例外封存（M5B／M5C）")
vision_app = typer.Typer(help="本地视觉补证与显式提交（M6）")
agent_app = typer.Typer(help="自然语言工具编排；默认只读")
llm_app = typer.Typer(help="统一大模型配置预检")
imports_app = typer.Typer(help="历史 Markdown 暂存、审核、提交与基线（M6）")
schedule_app = typer.Typer(help="本地调度、只读预检与触发恢复（M8）")
app.add_typer(issues_app, name="issues")
app.add_typer(refunds_app, name="refunds")
app.add_typer(reports_app, name="reports")
app.add_typer(periods_app, name="periods")
app.add_typer(vision_app, name="vision")
app.add_typer(agent_app, name="agent")
app.add_typer(llm_app, name="llm")
app.add_typer(imports_app, name="imports")
app.add_typer(schedule_app, name="schedule")


def _conn(db: Path | None):
    conn = connect(db or default_db_path())
    migrate(conn)
    return conn


def _m6_conn(db: Path, *, readonly: bool = False):
    if not readonly:
        return _conn(db)
    uri = db.expanduser().resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _m6_error(exc: Exception) -> None:
    typer.echo(json.dumps(
        {"status": "error", "error": str(exc)}, ensure_ascii=False))
    raise typer.Exit(code=2)


def _run_m6_command(db: Path, operation, *, readonly: bool = False) -> None:
    from bookkeeper.services.posting import PostingConflictError
    from bookkeeper.services.vision import BusinessReject

    conn = None
    try:
        conn = _m6_conn(db, readonly=readonly)
        result = operation(conn)
    except (BusinessReject, PostingConflictError, ValueError,
            sqlite3.Error, OSError) as exc:
        _m6_error(exc)
    finally:
        if conn is not None:
            conn.close()
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("init-db")
def init_db(db: Path | None = typer.Option(None)) -> None:
    conn = _conn(db)
    applied = migrate(conn)
    typer.echo(f"migrations applied: {applied or 'none (up to date)'}")


@app.command("inject")
def inject(payload: Path, db: Path | None = typer.Option(None)) -> None:
    data = json.loads(payload.read_text(encoding="utf-8"))
    conn = _conn(db)
    evidence_id = register_evidence(
        conn, source_id=data.get("source_id", "synthetic"),
        source_type="synthetic",
        content=json.dumps(data, ensure_ascii=False).encode(),
        file_ref=str(payload),
    )
    obs_data = dict(data["observation"])
    obs_data["evidence_ref"] = evidence_id
    obs_payload = ObservationPayload(**obs_data)
    observation_id, created = inject_observation(conn, obs_payload)
    typer.echo(f"observation: {observation_id} created={created}")


def _vision_manifest(path: Path | None) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path else None


def _select_vision_extractor(mode: str, config: Path | None):
    """auto 仅在配置明确启用视觉功能时选真模型；显式 llm 不满足配置即失败。"""
    if mode not in {"auto", "mock", "llm"}:
        raise typer.BadParameter("--extractor 仅支持 auto/mock/llm")
    if mode == "mock":
        return None
    from bookkeeper.llm.config import load_llm_settings, require_llm_feature
    from bookkeeper.llm.vision import OpenAICompatibleVisionExtractor

    settings = load_llm_settings(config)
    if mode == "auto" and (not settings.enabled or not settings.features.vision):
        return None
    require_llm_feature(settings, "vision")
    return OpenAICompatibleVisionExtractor(settings)


def _llm_client(config: Path | None):
    from bookkeeper.llm.client import LLMClient
    from bookkeeper.llm.config import load_llm_settings
    return LLMClient(load_llm_settings(config))


def _vision_reject(exc: Exception) -> None:
    _m6_error(exc)


@vision_app.command("ingest")
def vision_ingest(
    image: Path,
    source_id: str = typer.Option(..., "--source-id"),
    platform: str = typer.Option(...),
    account_id: str = typer.Option(..., "--account-id"),
    storage_period: str = typer.Option(..., "--storage-period"),
    evidence_root: Path = typer.Option(..., "--evidence-root"),
    input_manifest: Path | None = typer.Option(None, "--input-manifest"),
    extractor_mode: str = typer.Option(
        "auto", "--extractor", help="auto：配置启用时用模型，否则 mock；也可强制 mock/llm"),
    llm_config: Path | None = typer.Option(None, "--llm-config"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """保存本地图片并产生候选；不会自动提交或写经济事项。"""
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import BusinessReject, ingest_image

    ext = image.suffix.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    if ext not in {"png", "jpg"}:
        raise typer.BadParameter("图片仅支持 PNG/JPEG")
    def operation(conn):
        extractor = _select_vision_extractor(extractor_mode, llm_config)
        manifest = _vision_manifest(input_manifest)
        options = {}
        if extractor is not None:
            manifest = extractor.prepare_manifest(manifest)
            options = {"extractor": extractor,
                       "parser_version": extractor.PARSER_VERSION}
        return ingest_image(
            conn, EvidenceStore(evidence_root), raw_bytes=image.read_bytes(),
            source_id=source_id, platform=platform, account_id=account_id,
            profile=profile.value, storage_period=storage_period, ext=ext,
            input_manifest=manifest, **options,
        )

    _run_m6_command(db, operation)


@vision_app.command("retry")
def vision_retry(
    asset_id: str,
    evidence_root: Path = typer.Option(..., "--evidence-root"),
    input_manifest: Path | None = typer.Option(
        None, "--input-manifest",
        help="JSON 文件路径（不是内联 JSON 字符串）；可含 crop/rotation/preprocess"),
    extractor_mode: str = typer.Option(
        "auto", "--extractor", help="auto：配置启用时用模型，否则 mock；也可强制 mock/llm"),
    llm_config: Path | None = typer.Option(None, "--llm-config"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """显式补证重试：只接受有实质视觉输入变化的新尝试，最多 2 次尝试记录。

    - 相同终态输入指纹直接拒绝（same_input_rejected），且不调用提取器；
      不带 --input-manifest 时按默认 manifest 计算指纹，若与上次实质输入相同
      仍会被拒；建议显式提供有真实视觉变化的 manifest JSON 文件。
    - 第 1 次终态后，新 manifest 必须在 crop / rotation / preprocess 等实质
      视觉输入上真实变化，否则报 material_input_unchanged。仅切换提取器
      （如 mock 切 llm）、模型或 prompt_version 不算实质变化；LLM 提取器不读取
      local_candidate，不应靠乱改 local_candidate 绕过门禁。
    - 最多 2 条尝试记录（failed 等失败终态同样计入），第 3 次报
      attempt_limit_reached。--input-manifest 接收 JSON 文件路径而非内联 JSON。
    - 本命令用于终态后的显式补证重试，不用于接管 running 崩溃尝试；running
      恢复须走服务层 recover_visual_attempt 的租约与 token CAS 语义（当前 CLI
      无对应子命令），不要用 retry 重复消费相同输入。
    """
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.vision import BusinessReject, retry_visual_attempt

    del profile  # 作用域由持久化 asset 决定，参数仅为三组 CLI 共用形状。
    def operation(conn):
        extractor = _select_vision_extractor(extractor_mode, llm_config)
        manifest = _vision_manifest(input_manifest)
        if extractor is not None:
            manifest = extractor.prepare_manifest(manifest)
        return retry_visual_attempt(
            conn, EvidenceStore(evidence_root), asset_id=asset_id,
            input_manifest=manifest, extractor=extractor,
        )

    _run_m6_command(db, operation)


@vision_app.command("list-supplements")
def vision_list_supplements(
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """只读列出视觉定向补证，不创建普通分类问题。"""
    from bookkeeper.services.vision import list_visual_supplements

    _run_m6_command(
        db, lambda conn: list_visual_supplements(conn, profile.value), readonly=True)


@vision_app.command("promote")
def vision_promote(
    attempt_id: str,
    confirm_personal_consumption: bool = typer.Option(
        False, "--confirm-personal-consumption"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """显式提交新视觉观察；所有既有金额、重复与分类门禁仍生效。"""
    from bookkeeper.services.vision import BusinessReject, promote_visual_attempt
    def operation(conn):
        return promote_visual_attempt(
            conn, load_registry(profile), attempt_id=attempt_id,
            confirm_personal_consumption=confirm_personal_consumption)

    _run_m6_command(db, operation)


@vision_app.command("supplement-event")
def vision_supplement_event(
    attempt_id: str,
    target_event_id: str = typer.Option(..., "--target-event-id"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """只向指定事项提交视觉补缺，不创建新事项。"""
    from bookkeeper.services.vision import BusinessReject, supplement_event
    def operation(conn):
        return supplement_event(
            conn, load_registry(profile), attempt_id=attempt_id,
            target_event_id=target_event_id)

    _run_m6_command(db, operation)


@llm_app.command("preflight")
def llm_preflight(
    config: Path | None = typer.Option(None, "--config"),
) -> None:
    """只检查本地配置是否完整，不发起网络请求，也不输出 API Key。"""
    from bookkeeper.llm.config import LLMError, load_llm_settings
    try:
        status = load_llm_settings(config).public_status()
    except LLMError as exc:
        _m6_error(exc)
    typer.echo(json.dumps(status, ensure_ascii=False, indent=2))


@agent_app.command("ask")
def agent_ask(
    request: str,
    allow_write: bool = typer.Option(
        False, "--allow-write",
        help="额外声明 batch_run_or_resume、pack_deliver 两个写工具；每次执行前仍须终端确认"),
    llm_config: Path | None = typer.Option(None, "--llm-config"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """自然语言调用白名单工具；模型无 SQL/shell/直接写分录或 feedback_submit 能力。"""
    from bookkeeper.agent.planner import LLMPlanner
    from bookkeeper.llm.config import (
        LLMError, load_llm_settings, require_llm_feature,
    )

    try:
        settings = load_llm_settings(llm_config)
        require_llm_feature(settings, "agent")
    except LLMError as exc:
        _m6_error(exc)
        return

    confirm_write = None
    if allow_write:
        risks = {
            "batch_run_or_resume": (
                "可能推进批次，并触发既有入账、兜底与恢复链路。"),
            "pack_deliver": (
                "会投递互动包、改变开放问题投递状态，并产生尝试计数与审计记录。"),
        }

        def confirm_write(tool_name: str, normalized_args: dict) -> bool:
            preview = json.dumps(
                normalized_args, ensure_ascii=False, separators=(",", ":"))
            if len(preview) > 2000:
                preview = preview[:2000] + "...（预览已截断）"
            typer.echo(f"模型请求调用写工具：{tool_name}")
            typer.echo(f"规范化参数预览：{preview}")
            typer.echo("风险提示：" + risks.get(tool_name, "会写入业务状态。"))
            try:
                return typer.confirm("确认执行这一次写工具调用？", default=False)
            except (EOFError, KeyboardInterrupt, typer.Abort):
                typer.echo("")
                raise

    def operation(conn):
        return LLMPlanner(
            settings, allow_write=allow_write,
            confirm_write=confirm_write).run(
                conn, load_registry(profile), request)

    _run_m6_command(db, operation)


@imports_app.command("stage")
def imports_stage(
    markdown: Path,
    source_id: str = typer.Option(..., "--source-id"),
    platform: str = typer.Option(...),
    account_id: str = typer.Option(..., "--account-id"),
    storage_period: str = typer.Option(..., "--storage-period"),
    evidence_root: Path = typer.Option(..., "--evidence-root"),
    kind: str | None = typer.Option(None),
    parser_version: str = typer.Option("md-import-1.0", "--parser-version"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """只保存本地 MD 证据并生成暂存，不创建业务事项或分录。"""
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import stage_markdown

    def operation(conn):
        return stage_markdown(
            conn, EvidenceStore(evidence_root), markdown, source_id=source_id,
            platform=platform, account_id=account_id, profile=profile.value,
            storage_period=storage_period, kind=kind, parser_version=parser_version)

    _run_m6_command(db, operation)


@imports_app.command("preview")
def imports_preview(
    document_id: str,
    parser_version: str | None = typer.Option(None, "--parser-version"),
    record_ids: list[str] | None = typer.Option(None, "--record-id"),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """纯查询暂存预览；重复 --record-id 可限定选择集。"""
    from bookkeeper.services.md_import import preview_import

    def operation(conn):
        return preview_import(
            conn, document_id=document_id, parser_version=parser_version,
            record_ids=record_ids)

    _run_m6_command(db, operation, readonly=True)


@imports_app.command("replay")
def imports_replay(
    document_id: str,
    evidence_root: Path = typer.Option(..., "--evidence-root"),
    kind: str | None = typer.Option(None),
    parser_version: str = typer.Option("md-import-1.0", "--parser-version"),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """仅从本地证据重放解析器；不重读原始路径、不提交。"""
    from bookkeeper.evidence.store import EvidenceStore
    from bookkeeper.services.md_import import replay_markdown

    def operation(conn):
        return replay_markdown(
            conn, EvidenceStore(evidence_root), document_id=document_id,
            kind=kind, parser_version=parser_version)

    _run_m6_command(db, operation)


@imports_app.command("commit")
def imports_commit(
    document_id: str,
    record_ids: list[str] | None = typer.Option(None, "--record-id"),
    preview_hash: str = typer.Option(..., "--preview-hash"),
    parser_version: str | None = typer.Option(None, "--parser-version"),
    confirm_amounts: bool = typer.Option(False, "--confirm-amounts"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """按显式 record 选择集逐条提交，不自动处理其他暂存行。"""
    from bookkeeper.services.initialization import commit_import
    if not record_ids:
        raise typer.BadParameter("至少显式指定一个 --record-id")
    def operation(conn):
        return commit_import(
            conn, load_registry(profile), document_id=document_id,
            parser_version=parser_version, record_ids=record_ids,
            preview_hash=preview_hash, profile=profile,
            confirm_amounts=confirm_amounts)

    _run_m6_command(db, operation)


@imports_app.command("confirm-rule")
def imports_confirm_rule(
    record_id: str,
    preview_hash: str = typer.Option(..., "--preview-hash"),
    confirmed_by: str = typer.Option(..., "--confirmed-by"),
    reason: str = typer.Option(...),
    rule_version: str = typer.Option("1", "--rule-version"),
    supersedes_overlay_seq: int | None = typer.Option(
        None, "--supersedes-overlay-seq"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """显式确认受限 imported 分类规则，不修改基础 YAML。"""
    from bookkeeper.services.initialization import confirm_imported_rule
    def operation(conn):
        return confirm_imported_rule(
            conn, load_registry(profile), record_id=record_id,
            preview_hash=preview_hash, profile=profile,
            confirmed_by=confirmed_by, reason=reason, rule_version=rule_version,
            supersedes_overlay_seq=supersedes_overlay_seq)

    _run_m6_command(db, operation)


@imports_app.command("confirm-precedent")
def imports_confirm_precedent(
    record_id: str,
    preview_hash: str = typer.Option(..., "--preview-hash"),
    confirmed_by: str = typer.Option(..., "--confirmed-by"),
    reason: str = typer.Option(...),
    scope: str = typer.Option(...),
    target_category_id: str = typer.Option(..., "--target-category-id"),
    effective_start: str = typer.Option(..., "--effective-start"),
    effective_end: str | None = typer.Option(None, "--effective-end"),
    event_id: str | None = typer.Option(None, "--event-id"),
    context: str | None = typer.Option(
        None, help="scenario 上下文的 JSON 对象字符串"),
    origin_period: str | None = typer.Option(None, "--origin-period"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """以真实审核问题为来源，显式确认 single_event/scenario 先例。"""
    from bookkeeper.services.initialization import confirm_imported_precedent
    try:
        parsed_context = json.loads(context) if context is not None else None
    except json.JSONDecodeError as exc:
        raise typer.BadParameter("--context 必须是 JSON 对象") from exc
    if parsed_context is not None and not isinstance(parsed_context, dict):
        raise typer.BadParameter("--context 必须是 JSON 对象")
    def operation(conn):
        return confirm_imported_precedent(
            conn, load_registry(profile), record_id=record_id,
            preview_hash=preview_hash, profile=profile,
            confirmed_by=confirmed_by, reason=reason, scope=scope,
            target_category_id=target_category_id, effective_start=effective_start,
            effective_end=effective_end, event_id=event_id,
            context=parsed_context, origin_period=origin_period)

    _run_m6_command(db, operation)


@imports_app.command("reconcile-report")
def imports_reconcile_report(
    record_id: str,
    preview_hash: str = typer.Option(..., "--preview-hash"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """只与同 profile/period 的 sealed_original 净额核对。"""
    from bookkeeper.services.initialization import reconcile_imported_report
    def operation(conn):
        return reconcile_imported_report(
            conn, load_registry(profile), record_id=record_id,
            preview_hash=preview_hash, profile=profile)

    _run_m6_command(db, operation)


@imports_app.command("baseline")
def imports_baseline(
    batch_key: str,
    declaration: Path = typer.Option(..., "--declaration"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """按本地 JSON 声明建立独立初始化基线，不推进平台游标。"""
    from bookkeeper.services.initialization import establish_initialization_baseline
    def operation(conn):
        data = json.loads(declaration.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("基线声明必须是 JSON 对象")
        return establish_initialization_baseline(
            conn, load_registry(profile), batch_key=batch_key,
            profile=profile, **data)

    _run_m6_command(db, operation)


@app.command("run-batch")
def cmd_run_batch(
    batch_key: str,
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
    target_period: str | None = typer.Option(None),
    sources_config: Path | None = typer.Option(None, "--sources-config"),
    runtime_dir: Path | None = typer.Option(None, "--runtime-dir"),
    collect_until: str | None = typer.Option(None, "--collect-until"),
) -> None:
    """执行批次（batch_key 为位置参数）；可选显式来源装配配置。"""
    from bookkeeper.services.locks import FileLock, LockBusy
    from bookkeeper.services.posting import PostingConflictError
    from bookkeeper.services.scheduling import batch_lock_name, default_lock_dir
    from bookkeeper.services.source_assembly import build_run_context
    from bookkeeper.services.vision import BusinessReject

    if sources_config is None:
        if runtime_dir is not None or collect_until is not None:
            raise typer.BadParameter(
                "--runtime-dir 与 --collect-until 需配合 --sources-config 使用")
        conn = _conn(db)
        registry = load_registry(profile)
        summary = run_batch(conn, batch_key, registry,
                            target_period=target_period)
        typer.echo(json.dumps(summary, ensure_ascii=False, indent=2))
        return

    if db is None or runtime_dir is None or collect_until is None:
        raise typer.BadParameter(
            "使用 --sources-config 时必须显式提供 --db、--runtime-dir 与 --collect-until")

    conn = None
    lk = None
    try:
        conn = _conn(db)
        registry = load_registry(profile)
        ctx = build_run_context(registry, sources_config, runtime_dir=runtime_dir)
        # 与 schedule trigger 使用同一 batch_lock_name 与默认锁目录 <db目录>/locks
        lk = FileLock(default_lock_dir(conn), batch_lock_name(batch_key))
        if not lk.acquire(conn=None, blocking=True, timeout=5):
            raise LockBusy(f"批次互斥锁繁忙: {batch_key}")
        summary = run_batch(conn, batch_key, registry,
                            trigger_type="weekly", context=ctx,
                            collect_until=collect_until,
                            target_period=target_period)
    except (ValueError, LockBusy, OSError, sqlite3.Error,
            PostingConflictError, BusinessReject) as exc:
        _m6_error(exc)
    finally:
        if lk is not None:
            lk.release()
        if conn is not None:
            conn.close()
    typer.echo(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


@schedule_app.command("preflight")
def schedule_preflight(
    db: Path = typer.Option(..., "--db"),
    profile: Profile = typer.Option(Profile.COURSE),
    sources_config: Path | None = typer.Option(None, "--sources-config"),
    runtime_dir: Path | None = typer.Option(None, "--runtime-dir"),
) -> None:
    """逻辑只读预检（不改业务表/审计/主库数据；WAL 模式可能创建/更新 -shm/-wal 文件）。"""
    from bookkeeper.services.scheduling import run_preflight

    def operation(conn):
        return run_preflight(
            conn, load_registry(profile), runtime_dir=runtime_dir,
            sources_config=sources_config)

    _run_m6_command(db, operation, readonly=True)


@schedule_app.command("trigger")
def schedule_trigger_cmd(
    trigger_type: str,
    scheduled_at: str = typer.Option(..., "--scheduled-at"),
    period: str | None = typer.Option(None, "--period"),
    batch_key: str | None = typer.Option(None, "--batch-key"),
    merge_group: str | None = typer.Option(None, "--merge-group"),
    finalize: bool = typer.Option(False, "--finalize/--no-finalize"),
    db: Path = typer.Option(..., "--db"),
    profile: Profile = typer.Option(Profile.COURSE),
    sources_config: Path | None = typer.Option(None, "--sources-config"),
    runtime_dir: Path | None = typer.Option(None, "--runtime-dir"),
    collect_until: str | None = typer.Option(None, "--collect-until"),
    lock_timeout: float = typer.Option(5.0, "--lock-timeout"),
) -> None:
    """触发调度（TRIGGER_TYPE 为位置参数：preflight/weekly/monthly_close/annual_close/manual_replay/recovery）。"""
    from bookkeeper.services.locks import LockBusy
    from bookkeeper.services.posting import PostingConflictError
    from bookkeeper.services.scheduling import execute_trigger
    from bookkeeper.services.source_assembly import build_run_context
    from bookkeeper.services.vision import BusinessReject

    if sources_config is not None and runtime_dir is None:
        raise typer.BadParameter("--sources-config 需要显式 --runtime-dir")

    conn = None
    try:
        conn = _conn(db)
        registry = load_registry(profile)
        ctx = (build_run_context(registry, sources_config, runtime_dir=runtime_dir)
               if sources_config is not None else None)
        result = execute_trigger(
            conn, registry, trigger_type, scheduled_at,
            target_period=period, merge_group=merge_group, context=ctx,
            collect_until=collect_until, target_batch_key=batch_key,
            finalize=finalize, lock_timeout=lock_timeout,
            runtime_dir=runtime_dir, sources_config=sources_config)
    except (ValueError, LockBusy, OSError, sqlite3.Error,
            PostingConflictError, BusinessReject) as exc:
        _m6_error(exc)
    finally:
        if conn is not None:
            conn.close()
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))


@app.command("metrics")
def metrics_cmd(db: Path = typer.Option(..., "--db")) -> None:
    """逻辑只读重算指标计数（不改业务表/审计；WAL 模式可能创建/更新 -shm/-wal 文件）。"""
    from bookkeeper.services.metrics import compute_metrics

    _run_m6_command(db, lambda conn: compute_metrics(conn), readonly=True)


@refunds_app.command("allocate")
def refunds_allocate(
    refund_event_id: str,
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """在本地数据库执行一次确定性退款分配。"""
    from bookkeeper.services.refunds import allocate_refund
    conn = _conn(db)
    registry = load_registry(profile)
    result = allocate_refund(conn, registry, refund_event_id)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@issues_app.command("list")
def issues_list(
    batch_key: str = typer.Option(..., help="互动包所属批次键"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """互动包预览（M4-A）：纯派生，不写状态、不计数。"""
    conn = _conn(db)
    registry = load_registry(profile)
    pack = build_interaction_pack(conn, batch_key=batch_key,
                                  registry=registry)
    typer.echo(json.dumps(pack, ensure_ascii=False, indent=2))


@issues_app.command("explain")
def issues_explain(
    batch_key: str = typer.Option(..., help="互动包所属批次键"),
    llm_config: Path | None = typer.Option(None, "--llm-config"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """把确定性互动包转成易读文字，不投递、不回答、不修改问题。"""
    from bookkeeper.llm.narrative import narrate_interaction_pack

    def operation(conn):
        pack = build_interaction_pack(
            conn, batch_key=batch_key, registry=load_registry(profile))
        return narrate_interaction_pack(pack, client=_llm_client(llm_config))

    _run_m6_command(db, operation, readonly=True)


@issues_app.command("answer")
def issues_answer(
    issue_id: str,
    category: str | None = typer.Option(None, help="分类问题：类目 ID"),
    kind: str | None = typer.Option(None, help="消费属性问题：consumption_kind"),
    amount: int | None = typer.Option(None, help="金额未决问题：金额（分）"),
    batch_key: str | None = typer.Option(
        None, "--batch-key", help="该问题实际投递过的批次键；多批投递时必填"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    conn = _conn(db)
    registry = load_registry(profile)
    result = answer_issue(conn, registry, issue_id,
                          category=category, consumption_kind=kind,
                          amount_minor=amount, batch_key=batch_key)
    typer.echo(f"answer result: {result}")


@issues_app.command("feedback")
def issues_feedback(
    batch_key: str = typer.Option(..., help="反馈针对的批次键"),
    feedback_id: str = typer.Option(..., help="确定性反馈批次 ID（重放幂等）"),
    answers: Path | None = typer.Option(
        None, help="回答 JSON 文件：[{issue_id, category?|consumption_kind?|amount_minor?|precedent_scope?}]；缺省为空反馈（全部记无进展）"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """提交反馈包（M4-C）：回答＋无进展＋兜底＋原批次恢复。"""
    conn = _conn(db)
    registry = load_registry(profile)
    data = json.loads(answers.read_text(encoding="utf-8")) if answers else []
    result = submit_feedback(conn, registry, batch_key=batch_key,
                             feedback_batch_id=feedback_id, answers=data)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2,
                          default=str))


@issues_app.command("chat")
def issues_chat(
    batch_key: str | None = typer.Option(
        None, "--batch-key",
        help="互动批次键；缺省自动取最近一次投递过问题的批次"),
    llm_config: Path | None = typer.Option(None, "--llm-config"),
    profile: Profile = typer.Option(
        Profile.COURSE, help="规则配置；个人账请显式传 --profile personal"),
    db: Path | None = typer.Option(None),
    max_rounds: int = typer.Option(
        10, "--max-rounds", min=1, max=100,
        help="本次会话最大互动轮数上限，达到后安全退出"),
) -> None:
    """本地自然语言互动会话：LLM 抽取回答 → 人工确认 → submit_feedback。"""
    from bookkeeper.cli.chat import run_interaction_chat
    from bookkeeper.llm.client import LLMClient
    from bookkeeper.llm.config import (
        LLMError, load_llm_settings, require_llm_feature,
    )
    from bookkeeper.services.locks import LockBusy

    try:
        settings = load_llm_settings(llm_config)
        require_llm_feature(settings, "interaction")
    except LLMError as exc:
        _m6_error(exc)
        return

    conn = None
    try:
        conn = _conn(db)
        registry = load_registry(profile)
        run_interaction_chat(
            conn, registry, client=LLMClient(settings),
            batch_key=batch_key, max_rounds=max_rounds)
    except ValueError as exc:
        _m6_error(exc)
    except (sqlite3.Error, OSError, LockBusy):
        _m6_error(ValueError("chat_db_or_io_unavailable"))
    finally:
        if conn is not None:
            conn.close()


@reports_app.command("weekly")
def reports_weekly(
    week_start: str = typer.Option(...),
    week_end: str = typer.Option(...),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """纯派生周报预览，不写快照或业务状态。"""
    from bookkeeper.services.reports import build_weekly_report
    conn = _conn(db)
    result = build_weekly_report(
        conn, load_registry(profile), week_start=week_start, week_end=week_end)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@reports_app.command("monthly")
def reports_monthly(
    period: str = typer.Option(...),
    save_latest: bool = typer.Option(False, "--save-latest"),
    sealed_original: bool = typer.Option(False, "--sealed-original"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """默认预览；只有显式 --save-latest 才追加 latest_analysis。"""
    from bookkeeper.services.reports import build_monthly_report, save_report_snapshot
    if save_latest and sealed_original:
        raise typer.BadParameter("--save-latest 与 --sealed-original 不能同时使用")
    conn = _conn(db)
    registry = load_registry(profile)
    version = "sealed_original" if sealed_original else "preview"
    result = build_monthly_report(conn, registry, period=period, version=version)
    if save_latest:
        latest = build_monthly_report(
            conn, registry, period=period, version="latest_analysis")
        result = save_report_snapshot(
            conn, registry, period=period, report_kind="monthly",
            version="latest_analysis", payload=latest)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@reports_app.command("annual")
def reports_annual(
    year: str = typer.Option(...),
    save_latest: bool = typer.Option(False, "--save-latest"),
    sealed_original: bool = typer.Option(False, "--sealed-original"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """默认年度预览；只有显式 --save-latest 才追加年度分析快照。"""
    from bookkeeper.services.reports import build_annual_report, save_report_snapshot
    if save_latest and sealed_original:
        raise typer.BadParameter("--save-latest 与 --sealed-original 不能同时使用")
    conn = _conn(db)
    registry = load_registry(profile)
    version = "sealed_original" if sealed_original else "preview"
    result = build_annual_report(conn, registry, year=year, version=version)
    if save_latest:
        latest = build_annual_report(
            conn, registry, year=year, version="latest_analysis")
        result = save_report_snapshot(
            conn, registry, period=year, report_kind="annual",
            version="latest_analysis", payload=latest)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@reports_app.command("explain")
def reports_explain(
    period: str = typer.Option(..., help="monthly 使用 YYYY-MM；annual 使用 YYYY"),
    kind: str = typer.Option("monthly", "--kind", help="monthly 或 annual"),
    sealed_original: bool = typer.Option(False, "--sealed-original"),
    llm_config: Path | None = typer.Option(None, "--llm-config"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path = typer.Option(..., "--db"),
) -> None:
    """基于现有月报/年报 JSON 生成解读；不新增快照或修改数字。"""
    from bookkeeper.llm.narrative import narrate_report
    from bookkeeper.services.reports import build_annual_report, build_monthly_report

    def operation(conn):
        if kind not in {"monthly", "annual"}:
            raise ValueError("report_kind_must_be_monthly_or_annual")
        registry = load_registry(profile)
        version = "sealed_original" if sealed_original else "preview"
        report = (build_monthly_report(conn, registry, period=period, version=version)
                  if kind == "monthly" else
                  build_annual_report(conn, registry, year=period, version=version))
        return narrate_report(report, client=_llm_client(llm_config))

    _run_m6_command(db, operation, readonly=True)


@periods_app.command("close-month")
def periods_close_month(
    period: str,
    as_of: str = typer.Option(..., "--as-of"),
    finalize: bool = typer.Option(False, "--finalize"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """初始化月结；显式 --finalize 才在到期后执行封存。"""
    from bookkeeper.services.periods import begin_monthly_close, finalize_monthly_close
    conn = _conn(db)
    registry = load_registry(profile)
    if finalize:
        result = finalize_monthly_close(
            conn, registry, period=period, as_of_at=as_of)
    else:
        result = begin_monthly_close(
            conn, registry, period=period, as_of_at=as_of)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@periods_app.command("close-year")
def periods_close_year(
    year: str,
    as_of: str = typer.Option(..., "--as-of"),
    finalize: bool = typer.Option(False, "--finalize"),
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """初始化年结；显式 --finalize 才执行逐项清算与封存。"""
    from bookkeeper.services.annual import begin_annual_close, finalize_annual_close
    conn = _conn(db)
    registry = load_registry(profile)
    if finalize:
        result = finalize_annual_close(
            conn, registry, year=year, as_of_at=as_of)
    else:
        result = begin_annual_close(
            conn, registry, year=year, as_of_at=as_of)
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@app.command("discrepancies")
def discrepancies(db: Path | None = typer.Option(None)) -> None:
    """本地状态查询：订单显示金额与实付金额的派生差额（M3-B）。"""
    from bookkeeper.services.reconcile import list_amount_discrepancies
    conn = _conn(db)
    typer.echo(json.dumps(list_amount_discrepancies(conn),
                          ensure_ascii=False, indent=2))


@app.command("supplements")
def supplements(
    profile: Profile = typer.Option(Profile.COURSE),
    db: Path | None = typer.Option(None),
) -> None:
    """本地状态查询：定向补证派生清单（M3-D）。"""
    from bookkeeper.services.interaction import derive_supplement_list
    conn = _conn(db)
    typer.echo(json.dumps(derive_supplement_list(conn, profile.value),
                          ensure_ascii=False, indent=2))


@app.command("status")
def status(db: Path | None = typer.Option(None)) -> None:
    conn = _conn(db)
    for table, column, label in [
        ("observation", "record_type", "观察"),
        ("economic_event", "status", "事项"),
        ("ledger_entry", "entry_type", "分录"),
        ("issue", "status", "问题"),
        ("batch", "current_stage", "批次"),
    ]:
        rows = conn.execute(
            f"SELECT {column} AS s, COUNT(*) c FROM {table} GROUP BY 1"
        ).fetchall()
        summary = {r["s"]: r["c"] for r in rows}
        typer.echo(f"{label}: {summary}")


if __name__ == "__main__":
    app()
