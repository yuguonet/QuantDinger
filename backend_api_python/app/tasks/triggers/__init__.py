# -*- coding: utf-8 -*-
"""
triggers/__init__.py — 触发器适配器包（契约 A：time/event/agent 由 A 工作流与编排者
提供；market_trigger.py 由 B 工作流提供）。

作用：形态适配器的包出口。各适配器实现 types.TriggerAdapter（arm/disarm 幂等）：
  · time_trigger.py   [A]          时间型（APScheduler）
  · event_trigger.py  [A]          事件型（mark_event 收编）
  · market_trigger.py [B]          行情/形态型（编译条件入 scanner 注册表）
  · agent_trigger.py  [编排者]     Agent 型

坑点：
  · 本包不做聚合导出——A/编排者的适配器文件后落地，__init__ 若抢先 import 会
    ImportError 炸掉整个包。需要哪个适配器就直接 import 哪个模块。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
