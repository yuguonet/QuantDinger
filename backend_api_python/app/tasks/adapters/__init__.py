# -*- coding: utf-8 -*-
"""
app.tasks.adapters — 集成桥接层（多形态任务调度集成F，2026-11-29）

作用：把「已成模块」接线成整体的胶水层，**不承载业务逻辑**：
  · bridge.py         —— market_cn 调度收编桥：TASKS 元数据登记为 qd_jobs 的
                         system 任务（可见性/统一入口，**不迁移执行**）+ mark_event
                         事件转发到 app/tasks/bus（事件型任务的触发源，唯一转发真源）
                         + list_system_tasks 系统任务视图。
                         （2026-12-01：market_cn_bridge.py 已删，唯一真源收口于本文件，
                         退役件见 del/tasks_bridge_cleanup_20261201/）
  · dryrun_replay.py  —— dry-run 条件历史回放引擎（B 的条件引擎真实接口
                         compile_expr/compile_job/IndicatorEngine 的回放应用），
                         经 components.set_dry_run_hook 接入 registry.dry_run。

设计原则：
  · market_cn 既有调度循环**继续原样运行**（稳定性优先）；桥只做「登记/可见性/
    事件转发」，硬迁移（翻 enabled 切执行）留待调度循环退役时进行。
  · 事件只是唤醒，状态真源在 DB（设计 §13.5#15）。
  · 本包 import 全部**惰性**（app.market_cn / app.utils.db 只在函数体内导入），
    保证 app.tasks 子树在无 Flask/无 DB 环境可 import（冒烟约束）。

来源：OpenClaw assistant / 集成F / 2026-11-29
"""
