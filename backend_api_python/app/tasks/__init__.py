# -*- coding: utf-8 -*-
"""
app.tasks — 多形态任务调度**底座层**（Trigger → Condition → Action 任务调度引擎）

★ 依赖方向契约（由 tests/test_v6_cron_boundary.py 钉住，删改会先红）：

    app.routes / app.agent / app.market_cn / app.services ──► app.tasks   （允许）
    app.tasks ──X─► app.agent / app.services / app.routes                （禁止，铁律）

    · app/tasks 不 import app.agent / app.services —— agent 能力（agent_prompt、
      告警推送、trace）与交易能力全部走 **components.py 启动期注入**
      （泛化 set_alert_notifier 模式）；热插拔函数按 DB 里的函数路径**动态加载**
      （components.resolve_callable，契约 A 口径）。
    · 对外消费方：app/__init__.py（启动 worker + 注入组件）、
      app/routes/cron.py（CRUD/手动触发/runs/dry-run/health）、
      app/routes/health.py（健康检查 / SSE 订阅）、
      app/agent/tools/schedule/（Agent 自然语言工具）。

模块布局（契约 A；标注为其他工作流的文件不在本包 P0 交付内）：
  types.py       共享类型/协议（契约冻结层，勿改）
  worker.py      执行机：claim/超时/并发预算/catch-up/交易日闸/runs/SSE + 契约 G 管线
  scheduler.py   APScheduler 触发器封装（cron/interval/once 时间推导）
  guards.py      cron 字段防线（周字段 7=周日归一化、整体拒绝、最短间隔）
  registry.py    qd_jobs/qd_job_runs CRUD + trigger_spec 校验 + NL 时间解析
  alert_eval.py  结构化告警条件的确定性求值（零 LLM 成本）
  components.py  组件注册中心（B/C 注入 condition_eval/data_quality_gate/
                 action_adapter/trigger_adapter/risk_gate 等）
  migrations/    qd_jobs 等 DDL + 旧表数据搬迁（与 worker._SCHEMA_STATEMENTS 同源）
  bus/scanner/conditions/triggers/actions/risk/idempotency —— B/C/编排者分期落地

★ 语义要点（设计 §13 / 契约 G）：
  · 条件求值三态 TRUE/FALSE/UNDECIDABLE——UNDECIDABLE 绝不当 False 用。
  · edge：命中置 fired 位（qd_jobs.last_fire_at），条件复位才清除；
    level：按 remind_interval_sec 重复。
  · one_shot 带条件任务「命中才消费」（DELETE 凭 run_token）。
  · confirm=bar_close 且 bar 未定型 ⇒ 预警态，仅 alert 动作放行。
  · trade 动作必经风控闸；风控闸未注入 ⇒ 一律拒绝（fail-loud，资金安全）。
  · 组件缺失时记 error/blocked 留痕，绝不静默降级（数据质量闸可空除外）。

★ 历史包袱：app/agent/cron/ 保留 re-export 薄壳（旧 function_path 字符串与
  历史测试的动态加载仍指向 app.agent.cron.*，见该包 docstring）。

来源：OpenClaw assistant / 后端A·多形态任务调度 P0 / 2026-11-28
"""

from . import components, registry  # noqa: F401 — 对外注册中心/注册表
from .worker import (  # noqa: F401 — 对外能力出口（契约导出面）
    execute_manual_job,
    get_scheduled_jobs,
    schedule_job_from_db,
    set_alert_notifier,
    start_cron_worker,
    stop_cron_worker,
    subscribe,
    unschedule_job,
    unsubscribe,
)

__all__ = [
    "components",
    "registry",
    "start_cron_worker",
    "stop_cron_worker",
    "schedule_job_from_db",
    "unschedule_job",
    "get_scheduled_jobs",
    "subscribe",
    "unsubscribe",
    "set_alert_notifier",
    "execute_manual_job",
]
