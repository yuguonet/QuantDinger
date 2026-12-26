# -*- coding: utf-8 -*-
"""domain_packs/wiring.py —— 域装配唯一真源（组合根，方案 2026-12-19 落地）。

【它是什么】框架层**唯一**允许出现域名的位置：`PACK_BINDINGS` 显式声明
「域名 → 绑定点」，框架只问表、不认域名。换 pack = 改表一处；域缺席 =
`resolve` 返回 `None` → 调用方跳过（运行期降级，**不 ImportError**）——
这就是拔插四件套④「缺席语义」的统一落点。

【绑定值形态】
  · `"pkg.module:attr"`  延迟取属性（模块 import 发生在**调用时**，框架顶层不 import 域）
  · `"pkg.module"`       延迟取模块（如 extractors 词表整包）
  · `"rel/path.json"`    仅 `scan_targets` 用：相对本目录（domain_packs/）的文件路径
  · 非字符串字面量       声明式标记（如 `single_target=True`），`resolve` 原样返回

【对外四函数】
  · `blocks(domain)`            逻辑块名 → 可调用对象映射（缺席返回 `{}`）
  · `resolve(domain, key)`      取单个绑定（缺席/解析失败返回 `None`，**不抛**）
  · `require(domain, key)`      严格模式（缺席/解析失败抛 `PackBindingError`；lint 用）
  · `scan_targets(domain, default=None)`  pack 声明的扫描目标，缺失回退框架默认

【易错点】
  · 本文件**不得 import 任何 pack**（只存字符串引用）——顶层 import 会把域缺席
    重新变成 ImportError，等于把组合根做成第二个硬连接点；
  · `resolve` 不缓存结果：`sys.modules` 已缓存模块 import，函数级缓存会让测试
    里"删表项 → 期望降级"读到旧值；
  · `context_blocks` 的值是**嵌套表**（块名 → 引用），只能经 `blocks()` 取，
    不要拿它去喂 `resolve`（那会返回 dict 本身，误当可调用对象）。
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..utils.env_helpers import _warn_once

__all__ = [
    "PACK_BINDINGS", "PackBindingError",
    "blocks", "resolve", "require", "scan_targets", "summary_projector",
]


class PackBindingError(KeyError):
    """绑定点缺失/解析失败（严格模式）：启动或 lint 期显性报错，不静默降级。"""


# ═══════════════════════════════════════════════════════════════
#  唯一装配面：域 → 绑定点（框架只读本表）
# ═══════════════════════════════════════════════════════════════
PACK_BINDINGS: Dict[str, Dict[str, Any]] = {
    "finance": {
        # 逻辑块名 → 延迟 getter（值签名见各 pack 函数；框架只按块名取用）
        "context_blocks": {
            "market_rules": "finance.context_blocks:_market_rules_block",
            "discipline": "finance.context_blocks:_finance_discipline_block",
            "prob_contract": "finance.context_blocks:_prob_contract_block",
            "pup_inject": "finance.context_blocks:_pup_inject_block",
        },
        # 能力扫描目标（相对 domain_packs/ 的 json 路径）
        "scan_targets": "finance/capability_scan.json",
        # trace 抽取词表整模块（缺席 = 抽取降级为空词表）
        "extractors": "finance.extractors",
        # 能力层让位判定词表（getter，返回词集合）
        "vocab": "finance.vocab:finance_generic_names",
        # T+N 验证链取数适配器（存在即"该域有内建 adapter"）
        "adapter": "finance.adapter:FinanceAdapter",
        # 域内核心子集排序钩子（A3：原 tool_plan 的 finance 特判）
        "core_order": "finance.core_order:order",
        # 单标的十维代表表（A5：原 tool_plan 的 A 股工具名表）
        "dim_tools": "finance.core_order:SINGLE_STOCK_DIM_TOOLS",
        # 大结果结论摘要投影（工具名 → 投影器；缺 = 观测层只给结构摘要）
        "summary_projectors": "finance.observe_projection:PROJECTORS",
        # 面向单标的（个股）分析的域标记（A4：原 _SINGLE_STOCK_DOMAINS 字面量）
        "single_target": True,
        # 工具契约提示（工具名 → 一句契约；真实调用后由框架注入一次，见 tool_hint）
        "tool_hints": "finance.tool_hints:TOOL_HINTS",
    },
}


def _base_package() -> str:
    """本文件的包名（`app.agent.domain_packs`）——拼绝对模块名用，兼容任意顶层包。"""
    return str(__package__ or "")


def _load_ref(ref: str) -> Any:
    """按绑定引用延迟装载（`pkg.module[:attr]`；冒号后为空取模块本身）。"""
    mod_path, _, attr = str(ref).partition(":")
    mod = importlib.import_module(f"{_base_package()}.{mod_path}")
    return getattr(mod, attr) if attr else mod


def _spec(domain: Any) -> Dict[str, Any]:
    spec = PACK_BINDINGS.get(str(domain or ""))
    return spec if isinstance(spec, dict) else {}


def blocks(domain: Any) -> Dict[str, Any]:
    """该域声明的上下文注入块：`{块名: 可调用对象}`（缺席返回 `{}`）。

    单个块解析失败只跳过该块（warn-once），不影响同域其他块——
    "一块坏了不该让整域上下文消失"。
    """
    out: Dict[str, Any] = {}
    refs = _spec(domain).get("context_blocks") or {}
    if not isinstance(refs, dict):
        return out
    for name, ref in refs.items():
        if not isinstance(ref, str) or not ref:
            continue
        try:
            out[name] = _load_ref(ref)
        except Exception as e:      # noqa: BLE001 —— 单块缺席 = 降级，不阻断
            _warn_once(f"wiring.blocks:{domain}:{name}",
                       "[wiring] 上下文块解析失败（该块跳过）%s.%s=%s: %s: %s",
                       domain, name, ref, type(e).__name__, e)
    return out


def resolve(domain: Any, key: Any) -> Any:
    """取单个绑定；**缺席或解析失败返回 `None`（不抛）**——运行期降级入口。

    非字符串声明值（如 `single_target=True`）原样返回，供框架读标记。
    """
    ref = _spec(domain).get(str(key or ""))
    if ref is None or ref == "":
        return None
    if not isinstance(ref, str):
        return ref
    try:
        return _load_ref(ref)
    except Exception as e:          # noqa: BLE001 —— 运行期缺席语义：不抛
        _warn_once(f"wiring.resolve:{domain}:{key}",
                   "[wiring] 绑定点解析失败（按缺席处理）%s.%s=%s: %s: %s",
                   domain, key, ref, type(e).__name__, e)
        return None


def require(domain: Any, key: Any) -> Any:
    """严格模式取绑定：未声明或解析失败抛 `PackBindingError`（lint/启动期用）。

    与 `resolve` 的区别只在失败语义——"没有它就不该上线"的绑定走这里，
    避免拼写错误到运行期才静默降级。
    """
    spec = _spec(domain)
    if str(key or "") not in spec:
        raise PackBindingError(
            f"域 {domain!r} 未声明绑定 {key!r}（PACK_BINDINGS 缺项）")
    val = resolve(domain, key)
    if val is None:
        raise PackBindingError(
            f"域 {domain!r} 绑定 {key!r} 解析失败（引用={spec.get(key)!r}）")
    return val


def summary_projector(tool_name: Any) -> Any:
    """按工具名取「大结果结论摘要投影器」（缺席/解析失败返回 `None`，不抛）。

    观测层只认工具名、不认域：遍历各域声明的 `summary_projectors` 表
    （工具名在工具注册表里全局唯一，跨域同名先到先得）。投影器签名
    `(payload) -> str | None`，只挑结论级数值；长度由观测层 `SUMMARY_BYTES` 兜底，
    因此本函数不做缓存——`sys.modules` 已缓存模块，遍历 1~2 个域的开销远小于
    observe 自身的落盘 + sha256。
    """
    name = str(tool_name or "")
    if not name:
        return None
    for domain in PACK_BINDINGS:
        table = resolve(domain, "summary_projectors")
        if isinstance(table, dict):
            fn = table.get(name)
            if callable(fn):
                return fn
    return None


def tool_hint(tool_name: Any) -> Optional[str]:
    """按工具名取「域工具契约提示」（缺席/解析失败返回 None，不抛）。

    消费者 = `qd_agent._notify_tool_called`：某工具**真实调用成功一次**后，把该域声明
    的一句话契约注入一次（每轮每工具至多一次）。框架不认识工具名与域名——遍历各域
    声明的 `tool_hints` 表即可（工具名全局唯一，跨域同名先到先得，与 summary_projector 同口径）。
    """
    name = str(tool_name or "")
    if not name:
        return None
    for domain in PACK_BINDINGS:
        table = resolve(domain, "tool_hints")
        if isinstance(table, dict):
            hint = table.get(name)
            if isinstance(hint, str) and hint:
                return hint
    return None


def scan_targets(domain: Any, default: Optional[List[str]] = None) -> List[str]:
    """该域 pack 声明的能力扫描目标；声明缺失/损坏回退 `default`（行为冻结）。"""
    ref = _spec(domain).get("scan_targets")
    if isinstance(ref, str) and ref:
        p = Path(__file__).resolve().parent / ref
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            tg = (data or {}).get("scan_targets") or []
            if tg:
                return list(tg)
        except Exception as e:      # noqa: BLE001 —— 损坏 = 回退框架默认
            _warn_once(f"wiring.scan_targets:{domain}",
                       "[wiring] scan_targets 声明读取失败（回退框架默认）%s: %s: %s",
                       ref, type(e).__name__, e)
    return list(default or ())