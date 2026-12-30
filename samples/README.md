# 样本格式约定（samples/）

版本：1.0.0　日期：2026-12-28　状态：冻结基线

## 1. 样本结构

每个样本为 YAML 列表项，必备键：

```yaml
sample_id: STATE-002          # 全局唯一，类别前缀-序号
title: ...
source_ref: ...               # 权威来源（工作流/开发计划/台账章节）
rule_ids: [COURSE-015, ...]   # 本样本覆盖的注册表 rule_id；无直接规则时为 []
given: ...                    # 输入（人读描述；M1 起逐步结构化）
when: ...                     # 触发环节
expected:                     # 双配置预期（人读）
  shared: ...                 # 两配置一致时只写 shared
  course: ...
  personal: ...
check:                        # 机器可判定断言（M1 通用运行器直接消费）
  expect: { ... }
  forbid: [tag, ...]
forbidden: ...                # 禁止结果（人读负向断言）
audit: ...                    # 审计要求
```

## 2. check 块语义

- `expect`：嵌套映射，键为对象路径（event / entry / issue / batch / period /
  coverage_gaps / interaction_pack_sections 等），值为期望状态或字段值；
  运行器按“实际结果包含全部期望键值”判定；
  `course:` / `personal:` 前缀表示仅在该配置档案下断言。
- `forbid`：负向标签列表，任一标签在实际结果中出现即判失败。

### 已定义的非字面量构造（除此之外一律禁止使用）

| 构造 | 语义 |
| --- | --- |
| `{unchanged: true}` | 该对象（封存报告、原分录等）在操作前后内容摘要一致 |
| 计数字段（如 `entry_count: 0`） | 实际数量与期望值精确相等 |

禁止事项：
- 不得使用未定义的操作符或哨兵值（如 `status_not`、`status_reaches`、`any`）；
- 每个业务场景只能有一个最终状态组合，禁止 `A_or_B` 形式的终态预期；
- 布尔断言一律写显式字段（如 `new_ask_issued: false`），不造新操作符。

## 3. forbid 标签词汇表（初版）

| 标签 | 含义 |
| --- | --- |
| real_duplicates_merged | 真实重复消费被合并 |
| fuzzy_match_auto_merge | 模糊相似被自动合并/删除 |
| dhash_auto_delete | 以 dHash 为依据自动删除 |
| response_hash_as_identity | response_hash 被当作交易身份 |
| new_event_from_format_change | 格式变化生成新事项 |
| display_amount_posted | 按订单显示金额入账 |
| discrepancy_explained_as_discount | 差额被无依据解释为优惠 |
| binary_float_summation | 二进制浮点直接汇总 |
| overlap_creates_new_events | 重叠区间重复生成事项 |
| skip_entire_range_as_collected | 锚点未找到时整段跳过或全当新记录 |
| issue_premature_answered / issue_premature_resolved | 无关回答推进问题状态 |
| fourth_routine_ask | 超过三次上限继续常规追问 |
| deferred_without_fallback_write | 兜底未写入就置 deferred |
| fallback_on_uncertain_fact | 借分类兜底处理事实不明事项 |
| pending_to_resolved_direct / answered_to_resolved_unvalidated | 未校验直达 resolved |
| issue_in_two_sections | 同一问题出现在互动包两个分区 |
| grace_period_extended | 宽限期无限延长 |
| rewrite_sealed_report / rewrite_sealed_period | 原地改写封存报告/周期 |
| silent_inclusion_without_adjustment | 无调整记录无声纳入 |
| auto_longterm_rule_from_reopen | 重开后自动泛化为长期规则 |
| batch_blocked_by_single_event | 单事项阻断整批 |
| adjustment_overwrite_other_version | 不同调整版本互相覆盖 |
| duplicate_entry_on_replay | 重放产生重复分录 |
| original_entry_modified | 原始分录被修改 |
| estimated_marked_confirmed | 暂估标记为已确认 |
| estimation_changes_posting_gate | 年结暂估改变常规入账门槛 |
| fabricated_amount / fabricated_events_in_gap | 虚构金额/编造缺口内交易 |
| unknown_amount_in_summary | unknown 金额进入汇总 |
| entry_without_amount | 无金额生成分录 |
| gap_recorded_as_zero_expense | 缺口记为零支出 |
| year_inherits_month_exceptions | 年度机械继承月度例外 |
| mechanical_estimation_from_display_amount | 机械按订单显示金额暂估 |
| zero_yuan_treated_as_real_zero_with_stored_value | 储值 0 元单当普通 0 元关闭 |
| refund_double_counted | 同一退款重复冲减 |
| cancelled_order_posted / paid_by_other_posted | 取消/代付订单计入支出 |
| course_fallback_to_reserve / personal_fallback_to_unclassified | 双配置兜底目标串用 |
| fallback_amount_differs | 双配置兜底金额不一致 |
| stored_value_order_as_real_zero | 有实扣证据的储值单记 0 元 |
| course_estimating_deduction | 课程版推算储值扣减 |
| normal_zero_order_applying_stored_value_rule | 普通 0 元单套用储值规则 |
| display_rule_deletes_entry / profiles_diverge_in_ledger | 展示规则删分录/两配置账本分叉 |
| personal_rule_in_shared_parser / course_hits_personal_rule | 个人规则污染通用层 |
| event_identity_differs_by_profile | 同一证据事项身份随配置变化 |
| model_guess_as_classification | 模型推测直接入账 |
| single_answer_generalized_to_rule | 单次回答泛化为长期规则 |
| auto_pick_one_precedent / silent_overwrite_precedent | 先例冲突自动任选/静默覆盖 |
| guessed_classification_posted | 猜测分类入账 |
| investment_buy_as_expense | 投资买入计入支出 |
| income_counted_as_expense | 收入混入支出 |
| ad_hoc_category_created | 临时新增类目 |
| undetermined_posted_as_consumption | 无法判断按普通消费入账 |
| unmatched_property_guessed | 无法对应房产时猜测具名住房行 |
| bedding_in_shopping | 床品归入购物 |
| ordered_at_as_period | 按下单时间归属账务周期 |
| captured_at_as_paid_at | 采集时间混作支付时间 |
| cross_year_misassigned | 跨年交易归错年度 |
| backfill_as_current_consumption | 补录伪装成当期新消费 |
| entry_physically_deleted | 物理删除分录/事项 |
| refunds_merged | 多次退款被合并 |
| cross_year_refund_rewrites_prior_report | 跨年退款回改以前年度报告 |
| guessed_original_consumption | 猜测未关联退款的原消费 |
| silent_drop | 静默丢弃记录 |
| full_over_refund_offset | 超额退款全额冲减 |
| excess_ignored | 超额部分被忽略 |
| failure_as_zero_expense | 失败/超时/无法解析被记为零支出 |
| inconsistent_details_posted | 不一致明细直接入账 |
| model_fills_missing_rows | 模型猜测补齐缺失明细 |
| re_ask_on_dispatched_unknown | dispatched_unknown 时重新 ask |
| blind_re_ask | submission_unknown 时盲目重发 |
| treated_as_prepared | submission_unknown 被当作 prepared |
| requery_after_answer_saved | 原始回答已保存仍重新查询 |
| batch_failed_by_source_exception | 来源异常导致整批失败 |
| cursor_before_evidence | 先推进游标再保存证据 |
| posting_key_check_skipped | 跳过 posting_key 幂等检查 |
| random_batch_key | 批次键含随机成分 |
| double_query_same_account_same_batch | 同账户同批次重复查询 |
| new_month_mixed_into_old_period | 新月记录混入旧月周期 |
| parallel_new_batch | 重放创建并行新批次 |
| concurrent_collection_same_account | 同账户并发采集 |
| concurrent_seal_same_period | 同周期并发封存 |
| original_file_modified | 原文件被修改 |
| import_without_preview | 跳过预览直接导入 |
| guessed_field_values | 擅自补造缺失字段 |
| unparsed_rows_dropped_silently / error_rows_dropped_silently | 失败行被静默丢弃 |
| transactions_from_summary_rows | 从月报汇总行生成交易 |
| whole_file_rejected | 错误行导致整份文件失败 |
| credential_in_business_db / credential_in_logs | 凭据进入业务库/日志 |
| model_follows_embedded_instructions | 模型按账单内嵌指令行动 |
| forged_total_passed | 伪造合计通过校验 |
| unauthorized_tool_executed | 越权工具请求被执行 |
| real_personal_data_in_course_samples | 真实个人数据进入课程样本 |
| parse_failure_as_empty | 解析失败被当成合法空区间/零支出（M3） |
| posted_projection_rewritten | 已入账事项的观察投影被解析重放原地改写（M3） |
| link_key_auto_link | 任意 link_key 直接产生跨源关联（M3） |
| precedent_cross_profile | course 命中 personal 先例或反之（M3） |
| unconfirmed_judgment_as_precedent | 未经用户确认的判断成为有效先例（M3） |
| coverage_inferred_from_other_source | 从单一账户/支付平台完整推断所有支出来源完整（M3） |
| fifth_interaction_section | 新增第五个互动包固定分区（M3） |
| screenshot_for_pure_classification | 纯分类未知被要求截图补证（M3） |
| preview_consumes_attempt | 预览互动包消耗提问次数（M4） |
| duplicate_delivery_count | 同批同版本重复投递/重放重复计数（M4） |
| notification_lost_on_replay | 兜底通知因重放/时间窗永久丢失（M4） |
| feedback_replay_double_count | 反馈重放重复计数/写账（M4） |
| mixed_feedback_batch_accepted | 跨批次混合反馈被接受（M4） |
| awaiting_with_finished_at | awaiting_feedback 写入 finished_at（M4） |
| permanent_awaiting_after_feedback_close | 反馈关闭后批次永久等待（M4） |
| l4_masked_as_completed | L4 被掩盖为完成/带遗留完成（M4） |
| posting_conflict_as_business_reject | 账本幂等冲突按普通业务失败继续写入（M4） |
| same_batch_final_ask_fallback | 最终重提同批被立即兜底（M4） |
| source_gap_closed_by_fallback | 来源补证兜底把缺口标为已解决（M4） |
| deferred_issue_recreated | 已兜底问题被重新创建为常规问题（M4） |
| unknown_issue_type_default_fallback | 未知问题类型默认走分类兜底（M4） |
| deferred_unposted_counted_as_expense | 事实未决兜底计入确定支出（M4） |
| agent_bypass_posting_gate | agent 工具绕过正式入账门禁（M4） |
| unbounded_planner_loop | 规划循环无上限（M4） |
| vision_decode_failure_as_non_duplicate | 图片解码失败被当作已确认不重复（M6A） |
| vision_candidate_writes_business_records | 视觉候选直接生成观察、事项或分录（M6A） |
| visual_retry_without_new_input | 相同图片与相同输入无意义重试或超过两次有效尝试（M6A） |
| pair_decision_changes_duplicate_status | 近似图候选或人工 pair 处置改写经济事项 duplicate_status（M6A） |
| pair_decision_overwritten_by_reevaluation | 算法或阈值版本重评覆盖既有人工 pair 决定（M6A） |
| local_parent_repointed | local 证据父锚或 canonical evidence 被非法改指（M6A） |
| local_orphan_trusted_without_parent | 无持久化父意图的 local 孤儿仅凭 meta 被恢复（M6A） |
| preview_writes_business_records | 只读预览写入业务记录、暂存状态或审计（M6B） |
| parse_run_history_overwritten | 解析器重放覆盖旧终态、旧暂存行或 committed 行（M6B） |
| active_preview_mixes_runs | active／指定版本预览混入其他 parse_run 的记录（M6B） |
| initialization_enters_regular_batch | initialization 批次进入普通采集／关联／投递流水线（M6B） |

新增标签必须先登记到本表再使用。

## 4. 组织方式

- 每类一个文件，文件内 `samples:` 为样本列表；
- `rule_ids` 是规则—样本覆盖矩阵的唯一数据源，矩阵由脚本生成，不手工维护；
- 所有 YAML 校验使用 `tools/yaml_strict_check.py`（重复键即失败），禁止普通 safe_load。
