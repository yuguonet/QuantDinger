# -*- coding: utf-8 -*-
"""工具面 —— 注册 / 分层（core / disabled / code-only）。

从 `qd_agent.py` 拆出（2026-10-13 P3 拆分）。【2026-12-31 F4 瘦身】SDK 路径
（`qd_sdk.agent`）非 code-only 工具**全量常驻**，分层激活栈、工具地图、按需层
目录渲染整套退役（激活是自造机制，SDK 无原生等价物，省掉一轮 activate_tools
往返）。本模块只剩 SDK 仍消费的部分：

  · `_partition_tools`：三分组（core / on_demand / disabled / states / code_only）——
    `is_tool_enabled` 读 `_disabled_names` / `_code_only_names`（SDK 路径唯一活路）；
  · `_sync_tool_tiers`：defs 快照（`_defs_by_name`，SDK 动态上下文渲染描述用）；
  · `_code_only_directory_summary`：code-only 目录（SDK `_dynamic_context_text` 调用）；
  · `_tool_availability_text`：启动期可用性（SDK 系统提示渲染）；
  · `reset_run_activation`：每 run 重算 T7 三分组（qd_service 降级路径调用）。
"""
from __future__ import annotations

import logging
import time as _time
from typing import List, Optional

from .tools._fn_adapter import FnToolAdapter
from .plan import expand_overrides, group_members
from .qd_config import (
    CORE_TOOL_DOMAINS,
    tool_connect_overrides,
)

logger = logging.getLogger(__name__)


#  工具面预加载—— 复刻旧系统「启动时筛一次，消息路径不扫」
# 工具面预加载由 `QDAgent._build_tool_registry` 在
#   会话首建时一次性完成。进程内缓存还在，但**首条消息**要承担冷路径：实测
#   `ToolProvider.get_or_build()` 冷启动 3.11s（import 76 个工具模块）。
#   用户等的是这一条消息，不是启动日志。
_WARM_STATE: dict = {"done": False, "tools": 0, "elapsed": 0.0, "error": ""}


def warmup_tool_face() -> dict:
    """启动期预热工具面：把冷启动成本从**首条消息**挪到**启动**。

    复刻旧系统 `agent.py` 的启动期预热（详见本段头部注释）。fail-open：预热失败
    不阻断启动，首条消息会走原懒加载路径（代价是多等几秒，行为不变）。

    Returns:
        {"done","tools","elapsed","error"}
    """
    if _WARM_STATE["done"]:
        return dict(_WARM_STATE)
    t0 = _time.perf_counter()
    try:
        from .tools._base import ToolProvider
        provider = ToolProvider.get_or_build()
        _WARM_STATE.update({
            "done": True,
            "tools": len(provider.get_functions()),
            "elapsed": round(_time.perf_counter() - t0, 3),
            "error": "",
        })
        logger.info("[启动] 工具面已预热：%d 个工具，耗时 %.2fs",
                    _WARM_STATE["tools"], _WARM_STATE["elapsed"])
    except Exception as e:
        _WARM_STATE.update({"done": False, "error": f"{type(e).__name__}: {e}"})
        logger.warning("[启动] 工具面预热失败（首条消息将懒加载）: %s", e)
    return dict(_WARM_STATE)


def _probe_unavailable(name: str) -> bool:
    """启动期实测不可用 ⇒ True（2026-12-10 审计 M8 修复）。

    仅对 `tools/_availability.py` `_PROBES` 登记的工具生效（当前 web_search）；
    探测带 10 分钟进程内缓存，每 run 一次调用零成本。探测异常 ⇒ False（fail-open：
    探测器自身故障不得摘掉工具面）。
    """
    try:
        from .tools._availability import probe_tools
        info = (probe_tools() or {}).get(name)
        if info is None:
            return False  # 未登记探测的工具（如 bash/read）不参与摘除
        return bool(info.get("available")) is False
    except Exception:
        return False


class ToolFaceService:
    """工具面服务；宿主状态显式读写，核心注册工厂由 QDAgent 注入。"""

    def __init__(self, host) -> None:
        self._host = host

    # 工具分层
    def _partition_tools(self) -> tuple:
        """按「config 基座 + T7 覆盖」派生 (core, on_demand, disabled, states, code_only)。

        ★ T7 接线（2026-10-17，审计 G1）：分层不再裸读 config.on_demand_tools，
          而是经 `tool_connect_overrides()` 叠加 `QD_TOOL_CONNECT` 覆盖——
          此前读口零消费方，改 env 对工具面零效果（哑炮，`tmp/t7_improvement_gaps_
          20261017.md` G1）。推导链（单一推导；states 供快照复用）：
          base     = name ∈ config.on_demand_tools ? deferred : resident
                     （显式 config 口径优先于 env 默认——刻意优先级）
          override = QD_TOOL_CONNECT 覆盖（**组级条目先经 tool_groups
                     expand_overrides 展开到成员**，单项优先、组间冲突
                     disabled 最严格胜出；再赢过 base）
          之后     = resident 走既有规则（extra_core→core / BaseTool 按 domain
                     （""/common→core，业务域→on_demand）/
                     domain∈CORE_TOOL_DOMAINS→core / 其余 on_demand）
          code_only = `tools/<域>/__init__.py` 声明 `TOOLS_VIA_CODE=True` 的域
                     函数工具（requires_confirm 例外）：不进 core/on_demand、
                     不可 activate_tools；只经 code_call 调。
        ★ 默认 env 下与改造前逐位一致。
        """
        forced_on_demand = set(self._host.config.on_demand_tools or ())
        overrides = expand_overrides(tool_connect_overrides(),
                                     group_members(self._host.tool_registry))
        # code-only 域由插件自声明（框架不写域名）；无开关可关。
        # 读取失败 fail-closed：None 表示未知，后续把非 common 的 FnToolAdapter 一律
        # 视作 code-only（宁可隐藏 schema，也不让 code-only 工具直调面泄漏）。
        try:
            from .tools._discovery import code_only_tool_domains
            code_only_domains = code_only_tool_domains()
        except Exception:              # noqa: BLE001 —— 失败闭锁，不回退旧分层
            code_only_domains = None
        core: List[str] = []
        on_demand: List[str] = []
        disabled: List[str] = []
        code_only: List[str] = []
        states: dict = {}
        for name in self._host.tool_registry.list_tools():
            try:
                tool = self._host.tool_registry.get(name)
            except Exception as _ge:
                # M7：get() 异常此前 tool=None ⇒ domain="" ⇒ 落 core「必注入」层；
                # 坏工具被静默核心化（schema 常驻、执行撞墙）。改 warn-once + 标 disabled
                # 剔除出注入面（disabled 仍登记，便于排查，但不注入）。
                from .utils.env_helpers import _warn_once
                _warn_once("tool_registry_get:" + name,
                           "[tool_face] 注册表读取失败，剔除工具 %s: %s: %s",
                           name, type(_ge).__name__, _ge)
                states[name] = "disabled"
                disabled.append(name)
                continue
            domain = getattr(tool, "domain", "") or ""
            state = overrides.get(name.lower()) or (
                "deferred" if name in forced_on_demand else "resident")
            states[name] = state
            # M8（2026-12-10 审计）：启动期实测不可用的探测工具（web_search 引擎
            # 全缺）**从面里摘除**——core schema 与工具地图同步消失，杜绝
            # 「探测说不可用、schema 仍下发、模型照调撞墙」。注册表与 defs 仍在
            # ⇒ 被历史/网关点名时 execute_action 的 fail-open 仍可直调（最后手段）。
            if _probe_unavailable(name):
                states[name] = "unavailable"
                continue
            if state == "disabled":
                disabled.append(name)   # 注册表与 defs 仍在 ⇒ 回退可救（§8.3）
                continue
            # 2026-12-29：code-only 域的函数工具（requires_confirm 例外，交易确认闸
            # 仍需直调 schema 走人工确认）。不进 core/on_demand、不可激活；调用
            # 只经 code_call 的 tools.<name>(**params)，直调由 execute_action 改道。
            _is_code_only = (
                isinstance(tool, FnToolAdapter)
                and not getattr(tool, "requires_confirm", False)
                and (
                    (code_only_domains is None and bool(domain) and domain != "common")
                    or (code_only_domains is not None and domain in code_only_domains)
                )
            )
            if _is_code_only:
                code_only.append(name)
                states[name] = "code_only"
                continue
            if state == "deferred":
                on_demand.append(name)
                continue
            # resident：既有规则不动
            if name in (self._host.config.extra_core_tools or []):
                core.append(name)
            elif not isinstance(tool, FnToolAdapter):
                # BaseTool 按 `domain` 分：""（通用）/ common ⇒ 必注入；业务域 ⇒ on_demand。
                if domain in ("", "common"):
                    core.append(name)
                else:
                    on_demand.append(name)
            elif domain in CORE_TOOL_DOMAINS:
                core.append(name)
            else:
                on_demand.append(name)
        return core, on_demand, disabled, states, code_only

    def _sync_tool_tiers(self) -> None:
        """快照工具定义并按域切分必注入层 / 按需层 / 禁用层。

        【必注入层的判定】两类工具同一条判据：`domain` 为空（内核机制工具）或
        `common`（tools/ 根目录，含 web_search）⇒ 必注入；业务子域
        （finance/knowledge/code…）⇒ 按需层。
        """
        defs = {}
        for d in self._host.tool_registry.get_function_definitions():
            name = (d.get("function") or {}).get("name")
            if name:
                defs[name] = d
        self._host._defs_by_name = defs
        self._host._all_defs = [defs[n] for n in self._host.tool_registry.list_tools() if n in defs]
        self._apply_tool_connect()

    def _apply_tool_connect(self) -> None:
        """（重）算 T7 三分组：core / on_demand / disabled + 生效态字典。

        【热生效载体】改 `QD_TOOL_CONNECT` 后**下一 run** 工具面即变，
        无需重启进程（方案 §8.6「无重启」验收项）。
        【为什么不重建 defs】`_defs_by_name` 是全量 schema 快照，与 T7 状态
        无关；本方法只做 O(工具数) 的字符串/集合比较，零网络零 schema 序列化。
        """
        core, on_demand, disabled, states, code_only = self._partition_tools()
        self._host._core_names = core
        self._host._on_demand_names = on_demand
        self._host._disabled_names = disabled
        self._host._code_only_names = code_only
        self._host._connect_states = states

    def reset_run_activation(self) -> None:
        """每 run 开头刷新 T7 三分组（P2-c + T7 热生效）。

        【为什么按 run】分层激活栈已随 SDK 路径退役（原按 run 清 `_activated`
        的语义不再存在）；本方法只剩重算三分组，保证"改配置 ⇒ 下一 run 生效"。
        """
        self._apply_tool_connect()

    def _code_only_directory_summary(self, *, max_desc: int = 60, max_tools: int = 80) -> str:
        """仅代码调用工具目录：名称 + 参数签名 + 一句话（**无直调 schema**）。

        2026-12-29 code-only 边界：这些工具（`tools/<域>/__init__.py` 声明
        `TOOLS_VIA_CODE=True`）不进 core/on_demand，
        但模型必须**看得见名字与参数形状**才写得出 `tools.<name>(**params)`。
        """
        try:
            from .agent_config import ObserveConfig
            oc = ObserveConfig.from_env()
            if not oc.tool_directory:
                return ""
            max_tools = oc.tool_directory_max
            max_desc = oc.tool_directory_desc
            source = list(getattr(self._host, "_code_only_names", None) or [])
            if not source:
                return ""
            shown = source[:max_tools] if max_tools > 0 else source
            defs = getattr(self._host, "_defs_by_name", {}) or {}
            lines: List[str] = []
            for name in shown:
                fn = (defs.get(name) or {}).get("function") or {}
                desc = str(fn.get("description") or "").strip().replace("\n", " ")
                sig = self._param_sig(name)
                if desc:
                    lines.append(f"- {name}({sig})（{desc[:max_desc]}）")
                else:
                    lines.append(f"- {name}({sig})")
            tail = (f"\n（另有 {len(source) - len(shown)} 个仅代码工具未列出）"
                    if len(source) > len(shown) else "")
            return ("[工具目录·仅代码调用（不直调，无 schema）：用 code_call 写 "
                    "tools.<name>(**params) 或 call_tool(name, **params)]\n"
                    + "\n".join(lines) + tail)
        except Exception:   # noqa: BLE001 —— 目录是提示面，fail-open
            return ""

    def _param_sig(self, name: str) -> str:
        """单工具参数签名（参数名: 类型，逗号分隔；上限 8 个防目录膨胀）。"""
        try:
            tool = self._host.tool_registry.get(name)
            params = tool.get_function_parameters() or {}
        except Exception:
            return ""
        props = params.get("properties") or {}
        if not props:
            return ""
        bits = []
        for pname, pdef in list(props.items())[:8]:
            ptype = str((pdef or {}).get("type") or "any")
            bits.append(f"{pname}: {ptype}")
        return ", ".join(bits)

    def _tool_availability_text(self) -> str:
        """工具可用性（启动期探测 + 服务级事实）——写进系统提示，防模型被放鸽子。"""
        try:
            from .tools._availability import probe_tools
            info = dict(probe_tools())
        except Exception:
            info = {}
        for k, v in (self._host.config.service_availability or {}).items():
            info[k] = {"available": bool(v),
                       "reason": "服务已装配" if v else "服务未装配（依赖缺失，调用必失败）"}
        if not info:
            return "（未探测）"
        return "\n".join(
            f"- {n}: {'可用' if d.get('available') else '不可用'} —— {d.get('reason', '')}"
            for n, d in sorted(info.items()))
