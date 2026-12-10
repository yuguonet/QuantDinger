# -*- coding: utf-8 -*-
"""resolvers/bridge — 实体解析接线（2026-10-01；域拔插化步骤 2，2026-12-09）。

【它原本为什么是死的】`resolvers/`（base/composite/stock/time）的调用方在旧系统是
`agents/task_agent.py` 里的 `NodeContext(entity_resolver=CompositeResolver(...))`
—— 随 nodes.py / task_agent.py 退役，整条链**没有任何调用点**。后果：
  · 股票名/代码消歧与"标的待澄清反问"从未在现网跑过（"帮我看看平安" 会被静默
    当成某个平安系标的，整份分析作废甚至据此下单）；
  · 相对时间（"最近/明天/上周三"）的交易日口径与"时间窗不明"反问同样失效。

【为什么值得接回来】这是**防错**，不是润色：代价不对称——猜错标的/猜错时间窗
会让整份结论作废，反问只花一轮对话（base.ResolveResult 的澄清契约）。

【挂在哪】`QDAgentService._run_sync` 的**取数之前**（chat 阶段等价物）：
  ① clarify_question 非空 → 直接反问，**不进执行**（与旧 chat_node 同语义）；
  ② 解析出的 entity / 时间口径 → 作为上下文块注入，并顺带供
     技能选择（有标的 → 个股类技能）与结果格式化（domain 选择）使用。

【成本】一次 DB 模糊搜索（10s 超时 + 线程池隔离）+ 纯正则，无 LLM 调用；
  失败一律 fail-open（按"没解析出东西"处理，不改变原行为）。

【域拔插化装配模型（设计 §4.2/§5.1）】
  · **装配与选用分离**：启动**急切全量装配**——按 `domain_profiles/` 目录面装配
    所有卡片的 resolver（不按 enabled 过滤），词表由卡片 `resolver_profile`
    **单向注入**（resolver 不反向 load_profile）；进程级缓存（_resolver 表）。
  · **选用**：每次 `resolve()` **实时读库**判 enabled（§5.1：翻开关立即生效、
    无需重启），停用域的 resolver 跳过；`resolve(text)` 签名/domain 倒推/
    fail-open 契约都不变（resolve 无 domain 入参，域集合不来自调用方）。
  · **失败语义（设计 §5.1 生命周期总纲 / 坑 3 时机边界）**：
      - **装配期**失败（import 卡片 / `load_profile` / resolver 构造）发生在**启动
        急切装配**时 = `ProfileCoverageError` 显性 raise，进程拒绝带病上线
        （故障前置，与 coverage_gap/环境门同一哲学）；
      - **执行期**失败（`resolve()` 解析抛异常）= fail-open + warning（I5：永不抛，
        不阻断主对话）。
    两哲学靠「装配期 vs 执行期」这条时机边界收口，不打架。启动急切装配的触发点
    见 `app/agent/__init__`（包导入即装配，错误在首请求之前暴露）。
  · Lock 保留为保险丝（启动装配本为单线程）。
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Dict, Optional

logger = logging.getLogger(__name__)

# _resolver 表（按域的 resolver 表）构建受 _lock 互斥保护
_lock = threading.Lock()
_resolver: Optional[Dict[str, object]] = None   # 进程内单例表：domain → resolver
_resolver_built = False


def _env_on(key: str, default: str = "1") -> bool:
    return os.getenv(key, default).strip().lower() not in ("0", "false", "no", "off")


def enabled() -> bool:
    """总开关 QD_RESOLVER=0 可整体关闭（排障时用）。"""
    return _env_on("QD_RESOLVER")


def clarify_enabled() -> bool:
    """澄清反问开关 QD_RESOLVER_CLARIFY（默认开）。

    关掉后仍会解析实体/时间（注入上下文），但**不阻断**执行 —— 用于澄清误伤
    过多时的降级，而不是默认姿势。
    """
    return _env_on("QD_RESOLVER_CLARIFY")


def _load_profile_or_raise(domain: str):
    """卡片加载（**装配期**）：失败显性抛出，不静默回退（设计 §5.1 / 坑 3）。

    装配发生在启动急切装配（见 `app/agent/__init__`）；import 卡片 / load_profile
    失败 = coverage_gap ⇒ 进程拒绝带病上线。执行期 `resolve()` 仍 fail-open。
    """
    from ..domain_profiles import load_profile
    return load_profile(domain)


def _build():
    """启动急切装配：按目录全量装配各卡 resolver（不按 enabled 过滤）。

    单例表 `domain → resolver`；装配顺序 = 卡片注册序（文件名升序），
    时间解析器恒**殿后**（顺序即语义：先标的、后时间，时间口径靠标的倒推）。
    """
    global _resolver, _resolver_built
    if _resolver_built:
        return _resolver
    with _lock:
        if _resolver_built:
            return _resolver
        from .composite import CompositeResolver  # noqa: F401  (直跑冒烟)
        from ..domain_profiles import ProfileCoverageError, registered_domains

        table: Dict[str, object] = {}
        for dom in registered_domains():
            prof = _load_profile_or_raise(dom)   # 装配期失败 ⇒ 显性抛出
            if prof.subject is None:
                continue                        # 无 subject 段 ⇒ 不挂实体 resolver
            try:
                resolver_cls = prof.subject.resolver
                table[dom] = resolver_cls(prof.resolver_profile)   # 词表单向注入
            except ProfileCoverageError:
                raise
            except Exception as e:
                raise ProfileCoverageError(
                    f"域 {dom} resolver 装配失败（coverage_gap）: {type(e).__name__}: {e}"
                ) from e

        def _time_factory(ctx):
            """时间解析必须拿到"由标的反推的领域"，否则交易日口径不生效。"""
            types = (ctx or {}).get("entity_types") or []
            return TimeResolver(entity_type=types[0] if types else "")

        from .time import TimeResolver
        _resolver = {"__time__": _time_factory, **table}
        _resolver_built = True
        logger.debug("[resolver] resolver 表已装配：%s（time 殿后）",
                     [d for d in _resolver if d != "__time__"])
    return _resolver


# 启动急切装配（设计 §5.1：装配错误前置到启动）。装配期失败 = 显性抛出
# （`ProfileCoverageError`），**不在此 try/except 吞掉** —— 进程拒绝带病上线。
# 触发点：`app/agent/__init__` 包导入即装配（首请求之前暴露）。
_build()


def _selected_children():
    """选用：实时读库判 enabled（§5.1，翻开关立即生效），组装本次执行的孩子表。"""
    table = _build() or {}
    try:
        from ..domain_profiles import _policy
        pol = _policy.load_domain_policy()      # 库优先、内置兜底（每 resolve 实时）
    except Exception as e:
        logger.debug("[resolver] 读域策略失败，全部域按启用处理: %s", e)
        pol = None
    children = []
    for dom, resolver in table.items():
        if dom == "__time__":
            continue
        if pol is not None:
            cfg = pol.get(dom) or {}
            if not cfg.get("enabled", False):
                logger.debug("[resolver] 域 %s 已停用，跳过（实时选用）", dom)
                continue
        children.append(resolver)
    if "__time__" in table:
        children.append(table["__time__"])      # 时间殿后（顺序即语义）
    return children


def resolve(text: str) -> Dict[str, object]:
    """解析用户输入。**永不抛异常**，返回一个可预测的 dict。

    Returns:
        {
          "ran": bool,              # 是否真的跑了解析（开关/异常时为 False）
          "clarify": str,           # 非空 = 必须先反问用户，不得继续执行
          "entity_code": str, "entity_name": str, "entity_type": str,
          "domain": str,            # 由实体类型倒推（空 = 没推出来）
          "time_note": str,         # 时间口径说明（相对日/交易日口径）
          "effective_input": str,   # 扩写后的输入（含 名称(代码) 与默认参数）
        }
    """
    empty = {"ran": False, "clarify": "", "entity_code": "", "entity_name": "",
             "entity_type": "", "domain": "", "time_note": "", "effective_input": ""}
    if not enabled():
        return empty
    try:
        from .composite import CompositeResolver
        r = CompositeResolver(_selected_children())
    except Exception as e:
        logger.warning("[resolver] 装配失败（已忽略）: %s: %s", type(e).__name__, e)
        return empty
    if r is None:
        return empty
    try:
        res = r.resolve(text or "")
    except Exception as e:
        # fail-open：解析失败按"没解析出东西"处理，绝不阻断用户
        logger.warning("[resolver] 解析异常（已忽略）: %s: %s", type(e).__name__, e)
        return empty
    if res is None:
        return dict(empty, ran=True)

    out = dict(empty)
    out["ran"] = True
    out["clarify"] = str(getattr(res, "clarify_question", "") or "")
    out["entity_code"] = str(getattr(res, "entity_code", "") or "")
    out["entity_name"] = str(getattr(res, "entity_name", "") or "")
    out["entity_type"] = str(getattr(res, "entity_type", "") or "")
    out["effective_input"] = str(getattr(res, "effective_input", "") or "")
    # 领域倒推：chat 阶段拿不到 selected_domain，只能由实体类型反推
    # （映射来源 = domain_profiles 卡片注册表，见 domain_registry.entity_to_domain）
    if out["entity_type"] and out["entity_type"] not in ("entity_clarify",):
        try:
            from ..domain_registry import entity_to_domain
            out["domain"] = str(entity_to_domain(out["entity_type"]) or "")
        except Exception:
            pass
    return out


def context_block(info: Dict[str, object]) -> str:
    """把解析结果渲染成一段**可注入**的上下文（无信息时返回空串，不占位）。"""
    if not info.get("ran"):
        return ""
    parts = []
    if info.get("entity_code"):
        nm = info.get("entity_name") or ""
        parts.append("已识别标的：%s" % (f"{nm}({info['entity_code']})" if nm
                                     else info["entity_code"]))
    if info.get("domain"):
        parts.append("领域：%s" % info["domain"])
    if info.get("time_note"):
        parts.append(info["time_note"])
    if not parts:
        return ""
    return "[实体解析]\n" + "\n".join("- " + p for p in parts)
