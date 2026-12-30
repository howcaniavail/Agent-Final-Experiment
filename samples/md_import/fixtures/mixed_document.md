<!-- import-type: mixed -->
# 混合合成导入
## transaction
| 日期 | 商户 | 金额 | 分类 | 方向 |
| --- | --- | ---: | --- | --- |
| 2026-03-01 | 混合商户 | 9.99 | PE-FOOD | expense |
## note
这一行只是说明，不是交易。
## rule
rule_id：MD-MIXED-001
优先级：80
条件关键词：merchant=混合商户
目标类目：PE-FOOD
有效期：2026-01-01 至 2026-12-31
## report
期间：2026-03
profile：course
外部总额：9.99
来源：alipay
## precedent
建议目标：PE-FOOD
scope：scenario
上下文：merchant=混合商户
## 无法归属
这段文字不自动猜测类型。
