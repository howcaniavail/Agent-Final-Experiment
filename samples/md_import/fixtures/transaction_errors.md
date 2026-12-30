<!-- import-type: transaction -->
# 含错误的合成流水
| 日期 | 商户 | 金额 | 分类 | 方向 |
| --- | --- | ---: | --- | --- |
| 2026-01-03 | 合法商户 | 0.01 | PE-FOOD | expense |
| 2026-02-30 | 非法日期 | 8.00 | PE-FOOD | expense |
| 2026-01-04 | 非法金额 | 8.005 | PE-FOOD | expense |
| 2026-01-05 | 工资 | 100.00 | unknown | income |
| 2026-01-06 | 缺字段退款 | 1.20 |  | refund |
