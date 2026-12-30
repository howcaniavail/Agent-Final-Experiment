# 规则—样本覆盖矩阵（M0）

生成方式：由 `tools/generate_coverage_matrix.py` 依据各样本 `rule_ids` 自动生成，
禁止手工维护；新增/修改样本或规则后必须重新生成并复核。
规则总数：39　样本总数：190

## 1. 规则 → 样本

| rule_id | 规则 | 覆盖样本 |
| --- | --- | --- |
| COURSE-001 | 衣物鞋帽与床品 | CLASS-CO-001 |
| COURSE-002 | 日用小物 | CLASS-CO-002 |
| COURSE-003 | 教育类 | CLASS-CO-003 |
| COURSE-004 | 住房费用 | CLASS-CO-004 |
| COURSE-005 | 伙食费 | CLASS-CO-005 |
| COURSE-006 | 医疗健康 | CLASS-CO-006 |
| COURSE-007 | 交通 | CLASS-CO-007 |
| COURSE-008 | 娱乐 | CLASS-CO-008 |
| COURSE-009 | 慈善 | CLASS-CO-009 |
| COURSE-010 | 扫码转账给个人（非餐饮） | CLASS-INT-003 |
| COURSE-011 | 投资划转不计支出 | CLASS-INT-005 |
| COURSE-012 | 以实扣为准 | IDENTITY-004 |
| COURSE-013 | 退款展示（课程版） | DUAL-003, REFUND-003 |
| COURSE-014 | 猫超卡/购物金 0 元订单（课程版） | ANNUAL-007, DUAL-002 |
| COURSE-015 | 互动上限（课程版） | DUAL-001, STATE-001, STATE-002, STATE-005 |
| PERSONAL-001 | 衣物鞋帽与床品 | CLASS-PE-001 |
| PERSONAL-002 | 日用小物 | CLASS-PE-002 |
| PERSONAL-003 | 教育类 | CLASS-PE-003 |
| PERSONAL-004 | 水电煤到具名住房 | CLASS-PE-004 |
| PERSONAL-005 | 物业费到具名住房 | CLASS-PE-005 |
| PERSONAL-006 | 伙食费 | CLASS-PE-006 |
| PERSONAL-007 | 医疗健康 | CLASS-PE-007 |
| PERSONAL-008 | 交通 | CLASS-PE-008 |
| PERSONAL-009 | 娱乐 | CLASS-PE-009 |
| PERSONAL-010 | 慈善 | CLASS-PE-010 |
| PERSONAL-011 | 党费 | DUAL-004 |
| PERSONAL-012 | 扫码转账给个人（非餐饮） | CLASS-INT-003 |
| PERSONAL-013 | 猫超卡/购物金 0 元订单（个人版） | ANNUAL-007, DUAL-002 |
| PERSONAL-014 | 投资划转与理财收益 | CLASS-INT-005 |
| PERSONAL-015 | 余额宝微小收益忽略 | DUAL-004 |
| PERSONAL-016 | 以实扣为准 | IDENTITY-004 |
| PERSONAL-017 | 退款展示（个人版） | DUAL-003, REFUND-003, REFUND-007 |
| PERSONAL-018 | 微信个人姓名商户（铁规矩3） | CLASS-INT-004, DUAL-004 |
| PERSONAL-019 | 收入归类 | CLASS-INT-006 |
| PERSONAL-020 | 互动上限（个人版） | DUAL-001, STATE-001, STATE-002, STATE-005 |
| PERSONAL-021 | 不新增类目（铁规矩2） | CLASS-INT-007, PREC-009 |
| SHARED-001 | 消费属性区分义务 | CLASS-INT-008 |
| SHARED-002 | 明确非支出情形 | ANNUAL-006, ANNUAL-010, CLASS-INT-009 |
| SHARED-003 | 金额差额保留 | IDENTITY-004, RECON-006, RECON-007, VERT-001 |

## 2. M0 必测清单 → 样本

| 必测项（开发计划 v2.0 §6） | 样本 |
| --- | --- |
| 同商户、同时间、同金额的两笔真实消费 | IDENTITY-001 |
| 完全重复图片与近似图片 | IDENTITY-002 |
| 重叠订单与格式变化后的同一支付响应 | IDENTITY-003, IDENTITY-006 |
| 订单 100 元、支付 98 元 | IDENTITY-004 |
| 普通 0 元订单与猫超卡/购物金 0 元订单 | DUAL-002 |
| 无先例商户、先例冲突、用户无关回答、多次无进展 | CLASS-INT-001, CLASS-INT-002, STATE-001, STATE-002 |
| 同月全额/部分/多次退款 | REFUND-001, REFUND-002 |
| 跨月和跨年退款 | REFUND-003, REFUND-004 |
| 月结宽限期跨一次周记账 | STATE-005 |
| 年初例外、年末确认入账/暂估/无法量化 | ANNUAL-001, ANNUAL-002, ANNUAL-003 |
| 空区间、查询失败、明细截断、笔数或合计不一致 | EXT-001, EXT-002 |
| dispatched_unknown、submission_unknown、Cookie 失效 | EXT-003, EXT-004, EXT-005 |
| Cron 重复、周月同日、手动重放与自动批次重合 | CONC-001, CONC-002, CONC-003 |
| Markdown 正常表格、非标准文本、重复月报和错误行 | MD-001, MD-002, MD-003, MD-004 |
