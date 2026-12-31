"""互动反馈的自然语言答案抽取（只抽取、严格校验，绝不写库或改状态）。

口径：
- 只允许为当前候选问题集合中的 issue_id 生成答案；禁止编造 issue_id；
- 每条答案只能包含一种主值（category / consumption_kind / amount_minor），
  且取值必须在注册表或合法枚举内；校验失败抛 LLMResponseError，
  由调用方决定是否重新提问，不进入 submit_feedback，不消耗互动次数；
- 用户未明确提及的问题绝不猜测答案；整段未识别出有效回答时返回空列表。
"""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from bookkeeper.llm.client import LLMResponseError
from bookkeeper.services.rules import Registry

VALID_CONSUMPTION_KINDS = frozenset({
    "ordinary_consumption", "fee", "investment_transfer", "transfer",
    "credit_card_or_loan_repayment", "top_up_withdrawal", "paid_by_other",
    "refund",
})

_MAX_USER_TEXT_CHARS = 4000
_MAX_ANSWERS = 100


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _ExtractedAnswer(_StrictModel):
    issue_id: str = Field(min_length=1, max_length=200)
    category: str | None = Field(default=None, max_length=200)
    consumption_kind: str | None = Field(default=None, max_length=100)
    amount_minor: int | None = Field(default=None, ge=0)
    precedent_scope: Literal["single_event", "scenario"] | None = None

    @model_validator(mode="after")
    def single_primary_value(self):
        primaries = [
            self.category is not None,
            self.consumption_kind is not None,
            self.amount_minor is not None,
        ]
        if sum(primaries) != 1:
            raise ValueError("exactly_one_primary_value_required")
        if self.precedent_scope is not None and self.category is None:
            raise ValueError("precedent_scope_requires_category")
        return self


class _ExtractionResult(_StrictModel):
    answers: list[_ExtractedAnswer] = Field(default_factory=list,
                                            max_length=_MAX_ANSWERS)


def _system_prompt(registry: Registry) -> str:
    category_options = [
        {"category_id": cid, "name": name}
        for cid, name in sorted(registry.categories.items())
    ]
    kind_options = [
        {"value": "ordinary_consumption", "label": "普通个人日常消费"},
        {"value": "fee", "label": "手续费/服务费"},
        {"value": "transfer", "label": "转账（非消费）"},
        {"value": "investment_transfer", "label": "投资理财划转/赎回转入"},
        {"value": "credit_card_or_loan_repayment", "label": "信用卡或贷款还款"},
        {"value": "top_up_withdrawal", "label": "充值/提现划转"},
        {"value": "paid_by_other", "label": "他人代付"},
        {"value": "refund", "label": "退款"},
    ]
    rules = (
        "你是记账互动反馈的答案抽取器。只把用户对候选问题的明确回答映射为结构化答案。\n"
        "严格纪律：\n"
        "1. 只能使用 candidate_issues 中出现过的 issue_id，严禁编造；每个 issue_id 最多出现一次。\n"
        "2. 只抽取用户明确回答的问题；用户没提到的、含糊不清的或互相矛盾的，一律不要猜，直接省略该条。\n"
        "3. 每条答案只能给 category、consumption_kind、amount_minor 三者之一（按问题缺少的信息选择），"
        "另一个都不要填；整条答案没有任何主值时不要输出。\n"
        "4. 分类问题：category 必须从给定 category_options 的 category_id 中选择（可结合中文名与商户语义匹配）；"
        "用户明确说“以后这类/这个商户都归某类”等可复用意图时 precedent_scope 填 scenario，"
        "否则填 single_event 或不填。拿不准对应哪个 category_id 就不要输出该条。\n"
        "5. 消费属性问题：consumption_kind 只能从给定 consumption_kind_options 的 value 中选。\n"
        "6. 金额问题：amount_minor 为整数“分”（如 35.5 元或 35 块 5 输出 3550），必须 >=0，不确定不要编。\n"
        "7. 如果用户的话是闲聊、与所有候选问题无关、或让你替他决定，返回 {\"answers\": []}。\n"
        "8. 只输出 JSON 对象：{\"answers\": [...]}，不要输出多余字段或解释文字。\n"
        "category_options: " + _json_compact(category_options) + "\n"
        "consumption_kind_options: " + _json_compact(kind_options)
    )
    return rules


def _json_compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def extract_feedback_answers(
    *,
    items: list[dict],
    user_text: str,
    registry: Registry,
    client,
) -> list[dict]:
    """把用户回复抽取为可传给 submit_feedback 的 answers 列表。

    items 每项至少含 issue_id、issue_type，可附 merchant、amount_minor、
    business_time、missing、fallback_consequence 供模型理解指代（如“第一笔”）。
    校验失败抛 LLMError（含 LLMResponseError），不产生任何副作用。
    """
    if not items:
        return []
    if not isinstance(user_text, str):
        raise LLMResponseError("llm_feedback_input_invalid")
    text = user_text.strip()
    if not text or len(text) > _MAX_USER_TEXT_CHARS:
        raise LLMResponseError("llm_feedback_input_invalid")

    allowed_ids = {str(item["issue_id"]) for item in items}
    messages = [
        {"role": "system", "content": _system_prompt(registry)},
        {"role": "user", "content": _json_compact({
            "candidate_issues": items,
            "user_reply": text,
        })},
    ]
    raw = client.complete_json(feature="interaction", messages=messages)
    try:
        parsed = _ExtractionResult.model_validate(raw)
    except ValidationError:
        raise LLMResponseError("llm_feedback_extract_invalid") from None

    seen: set[str] = set()
    answers: list[dict] = []
    for item in parsed.answers:
        if item.issue_id not in allowed_ids:
            raise LLMResponseError("llm_feedback_unknown_issue")
        if item.issue_id in seen:
            raise LLMResponseError("llm_feedback_duplicate_issue")
        seen.add(item.issue_id)
        if item.category is not None and not registry.category_exists(item.category):
            raise LLMResponseError("llm_feedback_unknown_category")
        if item.consumption_kind is not None \
                and item.consumption_kind not in VALID_CONSUMPTION_KINDS:
            raise LLMResponseError("llm_feedback_invalid_kind")
        answers.append(item.model_dump(exclude_none=True))
    return answers
