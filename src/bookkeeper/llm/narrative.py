"""把确定性互动包/报告 JSON 转成文字；源数据与业务状态不变。"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from bookkeeper.llm.client import LLMClient, LLMResponseError


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _NarrativeItem(_StrictModel):
    id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=2000)


class _PackNarrative(_StrictModel):
    title: str = Field(min_length=1, max_length=200)
    summary: str = Field(min_length=1, max_length=4000)
    items: list[_NarrativeItem] = Field(max_length=100)


class _ReportNarrative(_StrictModel):
    summary: str = Field(min_length=1, max_length=4000)
    highlights: list[str] = Field(default_factory=list, max_length=12)
    caveats: list[str] = Field(default_factory=list, max_length=12)


def _canonical(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _source_hash(value: dict) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _validate(exc: ValidationError, code: str):
    raise LLMResponseError(code) from None


def narrate_interaction_pack(pack: dict, *, client: LLMClient) -> dict:
    """模型必须且只能解释输入包中的 issue_id，不能增删问题。"""
    expected = sorted(
        item["issue_id"] for items in pack["sections"].values() for item in items)
    if len(expected) > 100:
        raise LLMResponseError("llm_interaction_pack_too_large")
    prompt = (
        "你是账本互动包的文字编辑。只解释下列 JSON，不改变问题状态，不增删问题，"
        "不编造金额，不替用户回答。逐项使用输入中的 issue_id 作为 id。"
        "只输出 JSON：{title,summary,items:[{id,text}]}。\n" + _canonical(pack))
    result = client.complete_json(
        feature="interaction", messages=[{"role": "user", "content": prompt}])
    try:
        narrative = _PackNarrative.model_validate(result)
    except ValidationError as exc:
        _validate(exc, "llm_interaction_narrative_invalid")
    actual = sorted(item.id for item in narrative.items)
    if actual != expected:
        raise LLMResponseError("llm_interaction_narrative_ids_mismatch")
    return {
        "kind": "interaction_pack_narrative",
        "batch_key": pack["batch_key"],
        "source_pack_hash": pack["pack_hash"],
        **narrative.model_dump(),
    }


def narrate_report(report: dict, *, client: LLMClient,
                   narrative_kind: Literal["summary"] = "summary") -> dict:
    """只返回派生文字；报告中的 totals/categories/coverage 不由模型重算。"""
    if narrative_kind != "summary":
        raise LLMResponseError("llm_report_narrative_kind_invalid")
    prompt = (
        "你是财务报告文字编辑。仅根据给定 JSON 写中文解读，不得计算新指标、"
        "不得补造缺失数据、不得改变分类或覆盖状态。金额若提及，保持输入中的"
        "整数minor单位，不换算成元。明确未知金额、缺口和核账限制。"
        "只输出 JSON：{summary,highlights:[...],caveats:[...]}。\n"
        + _canonical(report))
    result = client.complete_json(
        feature="report", messages=[{"role": "user", "content": prompt}])
    try:
        narrative = _ReportNarrative.model_validate(result)
    except ValidationError as exc:
        _validate(exc, "llm_report_narrative_invalid")
    if any(len(text) > 2000 for text in narrative.highlights + narrative.caveats):
        raise LLMResponseError("llm_report_narrative_invalid")
    return {
        "kind": "report_narrative",
        "report_kind": report.get("report_kind"),
        "period": report.get("period"),
        "version": report.get("version"),
        "source_report_sha256": _source_hash(report),
        **narrative.model_dump(),
    }
