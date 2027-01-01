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
    "blocks", "resolve", "resolve_first", "require", "scan_targets", "summary_projector",
    "deliverables", "soft_notes", "outcome_extra_keys", "post_market_jobs",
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
            "analysis_method": "finance.context_blocks:_analysis_method_block",
            "prob_contract": "finance.context_blocks:_prob_contract_block",
            "pup_inject": "finance.context_blocks:_pup_inject_block",
        },
        # trace 抽取词表整模块（缺席 = 抽取降级为空词表）
        "extractors": "finance.extractors",
        # T+N 验证链取数适配器（存在即"该域有内建 adapter"）
        "adapter": "finance.adapter:FinanceAdapter",
        # 大结果结论摘要投影（工具名 → 投影器；缺 = 观测层只给结构摘要）
        "summary_projectors": "^tools.finance.projections:PROJECTORS",
        # 工具契约提示（工具名 → 一句契约；真实调用后由框架注入一次，见 tool_hint）
        "tool_hints": "finance.tool_hints:TOOL_HINTS",
        # 问句 → 期望交付物抽取器（qd_agent delivery_check 输入源；按域门控）
        "deliverables": "finance.query_deliverables:extract_deliverables",
        # 问句 → **软提醒**（只提醒不拦，2026-12-28 P0-3）：无法确定性核对的
        # 交付意图（如中文名对比），拼进任务文本的【交付提醒】块，不进 uncovered。
        "soft_notes": "finance.query_deliverables:soft_notes",
        # outcome 扩展字段键（evaluation_store adapter_data 过滤；B4 2026-12-26 迁入）
        "outcome_extra_keys": "finance.outcome_keys:OUTCOME_EXTRA_KEYS",
        # claim 追责判定实现（域 → resolver 函数；2027-01-01 自 chain/resolver._RESOLVERS 迁）
        "resolver": "finance.resolver:resolve_finance",
        # 盘后维护 job（域 → {job名: 触发函数引用}；2027-01-01 自动重训闭环）。
        # 框架经 post_market_jobs() 统一收集，不写域名；新增域 job 在此声明即可，零改框架。
        "post_market_jobs": {
            "tail_retrain": "finance.tail_retrain_job:trigger_if_due",
            # 尾部概率评估回路（2027-01-01）：落 top-k 预测台账 + 次日实现事件/Brier。
            "tail_eval": "finance.tail_eval:run_daily",
        },
    },
}


def _base_package() -> str:
    """本文件的包名（`app.agent.domain_packs`）——拼绝对模块名用，兼容任意顶层包。"""
    return str(__package__ or "")


def _root_package() -> str:
    """`domain_packs` 的父包（`app.agent`）——供 `^` 前缀引用兄弟包（如 `tools/`）。"""
    return ".".join(_base_package().split(".")[:-1])


def _load_ref(ref: str) -> Any:
    """按绑定引用延迟装载（`[ ^ ]pkg.module[:attr]`；冒号后为空取模块本身）。

    引用形态：
      · `finance.observe_projection:PROJECTORS` —— **本包内**相对引用（拼 `domain_packs.`）；
      · `^tools.finance.projections:PROJECTORS` —— `^` 前缀 = **本包之外**的兄弟包，
        按 `_root_package()` 拼（2026-12-29 新增：投影器迁到 `tools/` 后需要）。
    两者都**延迟装载**，启动期不引入静态 import 环。
    """
    ref = str(ref)
    sibling = ref.startswith("^")
    if sibling:
        ref = ref[1:]
    mod_path, _, attr = ref.partition(":")
    base = _root_package() if sibling else _base_package()
    mod = importlib.import_module(f"{base}.{mod_path}")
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


def resolve_first(key: Any) -> Any:
    """按绑定 key 取第一个可用值（不写域名；框架通用消费方用）。"""
    for domain in PACK_BINDINGS:
        val = resolve(domain, key)
        if val is not None:
            return val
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


def deliverables(domains: Any, query: str) -> List[str]:
    """按域集合抽取「期望交付物」（B1，2026-12-26；无声明/未知域返回 []）。

    domains 为空/None ⇒ 遍历 PACK_BINDINGS 全部声明域（兼容路由关闭/未判域时的
    旧行为）；单域抽取器异常只跳过该域（warn-once），不阻断其他域/主链。
    结果去重保序。
    """
    keys: List[str] = []
    if isinstance(domains, str):
        # 单域传字符串是自然写法：必须按"仅该域"处理（旧实现落进 else 分支
        # ⇒ 静默扩成全域，属限域失效；2026-12-28 一并修正）
        keys = [domains.strip()] if domains.strip() else []
    elif isinstance(domains, (list, tuple, set)):
        keys = [str(d).strip() for d in domains if str(d or "").strip()]
    if not keys:
        keys = [str(d) for d in PACK_BINDINGS if str(d or "").strip()]
    out: List[str] = []
    seen_dom = set()
    for dom in keys:
        if dom in seen_dom:
            continue
        seen_dom.add(dom)
        fn = resolve(dom, "deliverables")
        if not callable(fn):
            continue
        try:
            for it in (fn(str(query or "")) or []):
                s = str(it).strip()
                if s and s not in out:
                    out.append(s)
        except Exception as e:      # noqa: BLE001 —— 单域抽取失败不拖累其他域
            _warn_once(f"wiring.deliverables:{dom}",
                       "[wiring] deliverables 抽取失败（该域跳过）%s: %s: %s",
                       dom, type(e).__name__, e)
    return out


def soft_notes(domains: Any, query: str) -> List[str]:
    """按域集合取「**软提醒**」（2026-12-28 P0-3：只提醒不拦）。

    与 `deliverables` 的区别只在下游用法：deliverables 进 `delivery_verdicts`
    做 uncovered 判定（可触发回炉）；soft_notes 只拼进任务文本【交付提醒】块，
    不做核对。无声明/未声明该绑定/异常 ⇒ 返回 []（运行期降级，不阻断主链）。
    """
    keys: List[str] = []
    if isinstance(domains, str):
        keys = [domains.strip()] if domains.strip() else []
    elif isinstance(domains, (list, tuple, set)):
        keys = [str(d).strip() for d in domains if str(d or "").strip()]
    if not keys:
        keys = [str(d) for d in PACK_BINDINGS if str(d or "").strip()]
    out: List[str] = []
    for dom in dict.fromkeys(keys):
        fn = resolve(dom, "soft_notes")
        if not callable(fn):
            continue
        try:
            for it in (fn(str(query or "")) or []):
                s = str(it).strip()
                if s and s not in out:
                    out.append(s)
        except Exception as e:      # noqa: BLE001 —— 软提醒失败不影响主链
            _warn_once(f"wiring.soft_notes:{dom}",
                       "[wiring] soft_notes 抽取失败（该域跳过）%s: %s: %s",
                       dom, type(e).__name__, e)
    return out


def outcome_extra_keys(domains: Any = None) -> tuple:
    """遍历域集合（空=全部声明域）声明的 outcome 扩展字段键（去重保序）。

    消费方：`chain/evaluation_store` 的 adapter_data 字段过滤（原 `_FINANCE_ONLY_KEYS`
    常量 B4 2026-12-26 迁 pack）；缺席/解析失败按 "该域无声明" 跳过。
    """
    if isinstance(domains, (list, tuple, set)) and domains:
        keys_dom = [str(d).strip() for d in domains if str(d or "").strip()]
    else:
        keys_dom = [str(d) for d in PACK_BINDINGS if str(d or "").strip()]
    out: List[str] = []
    seen = set()
    for dom in keys_dom:
        if dom in seen:
            continue
        seen.add(dom)
        vals = resolve(dom, "outcome_extra_keys")
        if isinstance(vals, (list, tuple)):
            for k in vals:
                s = str(k).strip()
                if s and s not in out:
                    out.append(s)
    return tuple(out)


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


def post_market_jobs() -> Dict[str, Any]:
    """收集所有声明域的盘后维护 job：`{job_name: callable}`（缺席/失败跳过，不抛）。

    框架（chain/maintenance）只调本函数、不写域名：域 pack 在
    `PACK_BINDINGS[域]["post_market_jobs"]` 声明 `{name: "pkg.module:fn"}` 引用，
    此处统一解析合并。单个 job 解析失败只跳过该 job（warn-once），不影响同域/
    他域 job 与主链——与 `blocks()` 同口径。新增域的盘后 job 零改框架。
    """
    out: Dict[str, Any] = {}
    for domain in PACK_BINDINGS:
        refs = _spec(domain).get("post_market_jobs") or {}
        if not isinstance(refs, dict):
            continue
        for name, ref in refs.items():
            if not isinstance(ref, str) or not ref:
                continue
            try:
                out[name] = _load_ref(ref)
            except Exception as e:      # noqa: BLE001 —— 单 job 缺席 = 降级，不阻断
                _warn_once(f"wiring.post_market_jobs:{domain}:{name}",
                           "[wiring] 盘后 job 解析失败（该 job 跳过）%s.%s=%s: %s: %s",
                           domain, name, ref, type(e).__name__, e)
    return out