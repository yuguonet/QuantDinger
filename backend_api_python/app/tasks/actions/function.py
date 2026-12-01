# -*- coding: utf-8 -*-
"""function.py — 函数动作（契约 G / 设计 §12.2：**代码执行原语，RCE 边界**）。

作用：按函数路径动态加载并调用后端 Python 函数（热插拔扩展点）。
     路径解析自实现受限版（参考 app/agent/modpath.py 的 resolve_function_path 思路，
     **不 import 它**）：白名单模块前缀 + 拒绝下划线私有段 + 函数名非私有。
来源：OpenClaw assistant / 多形态任务调度-后端C（动作层+风控横切层+幂等）/ 2026-11-28

关键设计 / 坑点：
  · **安全默认（§12.2 默认裁定）**：
      1) 模块解析白名单：默认只允许 `app.` 前缀（项目自有代码；禁 stdlib/三方/任意包），
         前缀集合可配置（set_allowed_module_prefixes）；
      2) 私有拒绝：任何以 `_` 开头的模块段/函数名一律拒绝（含 dunder），不猜；
      3) owner_kind=user 的任务**默认禁止** function 动作：函数路径必须命中 admin
         白名单前缀（set_admin_function_whitelist，默认空=全禁）；owner_kind=agent/system
         仅受 1)+2) 约束（agent 为系统内可信客户端，见报告偏离说明）。
      多用户 + 面向公网部署时这是 RCE 边界——白名单是**放行**机制不是过滤器，宁缺毋滥。
  · **执行留痕**：每次调用（含拒绝）都产出 audit 记录（job/run/路径/参数摘要/结果），
     走注入 set_function_auditor，并始终写入 ActionResult.data["audit"]（runs 表
     action_results JSONB 天然落审计）。
  · 调用约定：action["params"]（dict）以关键字传入 fn(**params)；空则 fn()（沿遗留
     cron function 模式）。params 必须是 dict（不猜）。
  · 动态加载只 import 模块一次后 getattr（同遗留 _import_function 行为）；模块内副作用
     无法拦截——白名单是唯一防线，因此默认全关。
"""
from __future__ import annotations

import importlib
import logging
import re
from datetime import datetime
from typing import Any, Callable, Dict, Optional, Tuple

from ..types import ActionResult, TriggerContext
from . import base

logger = logging.getLogger(__name__)

__all__ = ["FunctionAction", "set_allowed_module_prefixes", "set_admin_function_whitelist",
           "set_function_auditor", "reset_config", "resolve_function_path"]

#: 模块解析白名单（受限版 resolve_function_path）：默认只认项目自有代码
_allowed_module_prefixes: Tuple[str, ...] = ("app.",)
#: admin 函数路径白名单（owner_kind=user 的放行前缀；默认空=用户任务全禁）
_admin_function_whitelist: Tuple[str, ...] = ()
_auditor: Optional[Callable[..., Any]] = None

_PATH_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$")


def set_allowed_module_prefixes(prefixes: Tuple[str, ...]) -> None:
    """配置允许动态加载的模块前缀集合（如 ("app.market_cn.", "app.services.")）。"""
    global _allowed_module_prefixes
    _allowed_module_prefixes = tuple(_norm_prefix(p) for p in prefixes if p)


def set_admin_function_whitelist(prefixes: Tuple[str, ...]) -> None:
    """配置 admin 白名单函数路径前缀（owner_kind=user 的唯一放行通道）。"""
    global _admin_function_whitelist
    _admin_function_whitelist = tuple(_norm_prefix(p) for p in prefixes if p)


def set_function_auditor(fn: Callable[..., Any]) -> None:
    """注入执行留痕回调：fn(record: dict) -> Any（record 含 job_id/run_id/path/params/result）。"""
    global _auditor
    _auditor = fn


def reset_config() -> None:
    global _allowed_module_prefixes, _admin_function_whitelist, _auditor
    _allowed_module_prefixes = ("app.",)
    _admin_function_whitelist = ()
    _auditor = None


def _norm_prefix(prefix: str) -> str:
    p = (prefix or "").strip()
    return p if p.endswith(".") else p + "."


def _match_prefix(path: str, prefixes: Tuple[str, ...]) -> bool:
    return any(path.startswith(p) for p in prefixes)


def resolve_function_path(path: str) -> Tuple[str, str]:
    """受限解析 `"mod.path.func"` → (模块名, 函数名)。

    与 app/agent/modpath.py 的差异（有意为之）：不做裸名补包前缀（那是 app.agent 域的
    存量数据兼容），只做**安全校验**：格式、私有段拒绝、白名单前缀。非法即抛 ValueError。
    """
    raw = (path or "").strip()
    if not _PATH_RE.match(raw):
        raise ValueError(f"非法函数路径（需 mod.path.func 形态、字母开头）: {path!r}")
    module_path, _, func_name = raw.rpartition(".")
    segments = module_path.split(".") + [func_name]
    for seg in segments:
        if seg.startswith("_"):
            raise ValueError(f"拒绝私有/下划线段（RCE 边界，不猜）: {path!r}")
    if not _match_prefix(raw, _allowed_module_prefixes):
        raise ValueError(f"函数路径不在模块白名单内: {path!r}（允许前缀={_allowed_module_prefixes}）")
    return module_path, func_name


from .base import self_guarded


@self_guarded
class FunctionAction:
    """函数动作适配器（ActionAdapter 协议）。"""

    action_type = "function"

    def execute(self, ctx: TriggerContext, action: Dict[str, Any]) -> ActionResult:
        job = ctx.job
        key = action.get("_action_key") or ""
        run_id = action.get("_run_id")
        path = (action.get("function_path") or action.get("path") or "").strip()
        params = action.get("params") or {}
        audit: Dict[str, Any] = {
            "ts": datetime.now().isoformat(), "job_id": job.id, "run_id": run_id,
            "owner_kind": job.owner_kind, "path": path,
            "params": {k: str(v)[:120] for k, v in params.items()} if isinstance(params, dict) else str(params)[:120],
        }

        def _deny(reason: str) -> ActionResult:
            audit["decision"] = "deny"
            audit["reason"] = reason
            self._trace(audit)
            return ActionResult(action_type=self.action_type, ok=False, action_key=key,
                                detail=f"function 动作拒绝：{reason}",
                                data={"outcome": "blocked", "audit": audit})

        if not path:
            return _deny("缺 function_path")
        if not isinstance(params, dict):
            return _deny(f"params 必须是 dict: {type(params).__name__}")

        # ── owner 策略（§12.2）：user 任务默认禁，须命中 admin 白名单 ──
        if job.owner_kind == "user":
            if not _match_prefix(path, _admin_function_whitelist):
                return _deny(f"owner_kind=user 的任务禁止 function 动作（§12.2）："
                             f"路径未命中 admin 白名单（当前白名单={_admin_function_whitelist or '空=全禁'}）")

        # ── 受限解析（白名单前缀 + 私有拒绝）──
        try:
            module_path, func_name = resolve_function_path(path)
        except ValueError as e:
            return _deny(str(e))

        try:
            mod = importlib.import_module(module_path)
            fn = getattr(mod, func_name)
        except Exception as e:  # noqa: BLE001 — 加载失败显式报错（不猜）
            audit["decision"] = "error"
            audit["reason"] = f"加载失败: {e}"
            self._trace(audit)
            return ActionResult(action_type=self.action_type, ok=False, action_key=key,
                                detail=f"函数加载失败: {e}",
                                data={"outcome": "error", "audit": audit})
        if not callable(fn):
            return _deny(f"目标不是可调用对象: {path}")

        # ── 调用（留痕）──
        try:
            result = fn(**params) if params else fn()
        except Exception as e:  # noqa: BLE001
            audit["decision"] = "error"
            audit["reason"] = f"调用异常: {e}"
            self._trace(audit)
            return ActionResult(action_type=self.action_type, ok=False, action_key=key,
                                detail=f"函数调用异常: {e}",
                                data={"outcome": "error", "audit": audit})

        audit["decision"] = "allow"
        audit["result"] = str(result)[:500] if result is not None else "ok"
        self._trace(audit)
        return ActionResult(action_type=self.action_type, ok=True, action_key=key,
                            detail=audit["result"],
                            data={"outcome": "executed", "audit": audit, "result": audit["result"]})

    @staticmethod
    def _trace(audit: Dict[str, Any]) -> None:
        if _auditor is None:
            return
        try:
            _auditor(audit)
        except Exception as e:  # noqa: BLE001 — 留痕失败不阻断
            logger.warning("[Function] 留痕回调失败: %s", e)


base.register_action(FunctionAction())
