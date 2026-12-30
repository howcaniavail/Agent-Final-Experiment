"""周期性个人支出记账智能体 —— M1 可信本地内核。

模块边界（开发计划 v2.0 §3.3）：
    domain    核心对象、枚举、金额和时间口径
    storage   SQLite、迁移、事务、唯一约束、符合性校验
    state     五类状态机执行器（迁移规则加载自 spec/state_machines.yaml）
    services  结构化、关联、分类、互动、入账、批次
    cli       本地触发、恢复、查询
"""
