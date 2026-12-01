# -*- coding: utf-8 -*-
"""
market_trigger.py — 行情/形态型 TriggerAdapter（契约 B trigger_spec 的 price/indicator
形态；设计 §3 架构图「行情/形态型适配器」、§13.2#4 数据驱动 push）

作用：把 Job（qd_jobs 行）编译成 CompiledJob 并挂进 ConditionScanner 注册表。
     arm = 编译 + 注册（幂等，同 id 覆盖）；disarm = 移除（幂等，缺失不报错）。
     之后 scanner 由数据事件驱动求值，本适配器不再参与每 tick 路径。

关键设计：
  · 编译在 arm 时做（创建/编辑即拒绝非法表达式，§C"非法即拒绝"）——**绝不把
    非法表达式留到求值期**。
  · scanner 可注入（测试/多实例）；缺省走 scanner.get_default_scanner() 单例
    （§13.2#8 条件扫描器单实例化）。
  · 与执行管线的接线不在本层：命中后 scanner 经 components.get_fire_function()
    交给 worker（A 工作流），本适配器只管「何时进入条件求值」（types.TriggerAdapter）。

坑点：
  · 只接 price/indicator 两种形态；cron/interval/once 走 time_trigger（A），
    event/agent 各有其适配器。误路由要响亮报错（ValueError），不猜。
  · TriggerSpec.symbols 为空 = 通配全市场（进通配桶，慎用；建议创建时强制填）。
  · disarm 后 edge 状态会被清（scanner.unregister 内清），重新 arm 视为新武装。

来源：OpenClaw assistant / 后端B条件引擎（多形态任务调度）/ 2026-11-28
"""
from __future__ import annotations

from typing import Iterable, List, Optional

from app.tasks.conditions.parser import CompiledJob, compile_job
from app.tasks.scanner import ConditionScanner, get_default_scanner
from app.tasks.types import Job, TriggerType

__all__ = ["MarketTriggerAdapter"]


class MarketTriggerAdapter:
    """行情/形态型触发适配器（types.TriggerAdapter 实现）。"""

    def __init__(self, scanner: Optional[ConditionScanner] = None) -> None:
        self._scanner = scanner

    @property
    def scanner(self) -> ConditionScanner:
        return self._scanner if self._scanner is not None else get_default_scanner()

    def arm(self, job: Job) -> None:
        """编译条件并注册入 scanner。幂等（同 job.id 覆盖）。"""
        spec = job.trigger_spec
        if spec.type not in (TriggerType.PRICE, TriggerType.INDICATOR):
            raise ValueError(
                "MarketTriggerAdapter 只接 price/indicator 形态，得到 %s（时间型走 "
                "time_trigger，事件/agent 型走各自适配器）" % spec.type.value)
        compiled = self.compile(job)
        self.scanner.register(compiled, job)

    def disarm(self, job_id: int) -> None:
        """移除注册。幂等（不存在不报错）。"""
        self.scanner.unregister(job_id)

    def arm_many(self, jobs: Iterable[Job]) -> List[CompiledJob]:
        out = []
        for job in jobs:
            compiled = self.compile(job)
            self.scanner.register(compiled, job)
            out.append(compiled)
        return out

    @staticmethod
    def compile(job: Job) -> CompiledJob:
        """只编译不注册（dry-run/前端校验用；非法表达式抛 dsl.ExprSyntaxError）。"""
        return compile_job(job.trigger_spec, job.condition,
                           job_id=job.id, name=job.name, one_shot=job.one_shot)
