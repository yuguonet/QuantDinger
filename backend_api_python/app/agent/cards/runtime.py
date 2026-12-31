# -*- coding: utf-8 -*-
"""CardRuntime —— 执行核内部能力的统一宿主钩子总线。

设计边界（与 qd_hooks.py 不互通）：
- qd_hooks = session 级外部请求钩子（SSE/停止/step_checks）；
- CardRuntime = 卡片与原生执行能力的内部钩子，共用 HookRegistry 排序和幂等。
禁止把 step_checks/probes/event_cb 注册进来。

Phase A 语义：
- 卡片按 manifest.status（env 可覆盖）分 draft/shadow/active/disabled；
- shadow 卡照常执行，但宿主**不应用**其 Effect（只落 card_shadow 观测）；
- active 卡才应用；disabled 卡直接跳过；
- 注入额度：QD_CARD_CTX_BUDGET（`rough_token_count_estimation` 估算）按 run 累计，
  **仅作调试/运行观测，不拦截注入**——估算不精确，不得因 token 大小导致功能缺失；
  超阈值只记 `over` 计数。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence
import os
import threading
import time

from ..hook_registry import HookExecutionError, HookRegistry
from ..context_utils import rough_token_count_estimation
from ..log import logger
from .scope import card_applies


@dataclass
class Effect:
    """卡片对宿主的唯一作用方式。"""
    kind: str                 # inject_context | block | advise | rewrite | annotate | metric
    payload: Any = None
    terminal: bool = False


@dataclass
class CardSpec:
    id: str
    name: str
    layer: str
    generic: Any
    version: int
    kind: str
    fail_mode: str
    status: str
    impl: str
    hooks: List[str] = field(default_factory=list)
    metrics: List[str] = field(default_factory=list)
    switch_env: str = ""
    switch_default: str = ""
    path: str = ""
    module: Any = None
    # K4 域装配（2026-12-19）：manifest `domains`；空 = 全域通用（恒执行）。
    domains: List[str] = field(default_factory=list)

    def effective_status(self) -> str:
        raw = (os.getenv(self.switch_env, "") if self.switch_env else "").strip().lower()
        if not raw:
            raw = (self.switch_default or self.status or "shadow").strip().lower()
        # prompt 卡常用 on/off；统一映射
        if raw in ("on", "true", "1", "enabled", "active"):
            return "active"
        if raw in ("off", "false", "0", "disabled"):
            return "disabled"
        if raw in ("draft", "shadow", "active"):
            return raw
        return "shadow"


@dataclass
class Emission:
    card: CardSpec
    status: str
    effects: List[Effect]


class CardRuntime:
    def __init__(self) -> None:
        self._hooks = HookRegistry()
        self._cards: Dict[str, CardSpec] = {}
        self._lock = threading.RLock()
        self._turn_usage: Dict[str, Dict[str, float]] = {}
        self._calls: Dict[str, Dict[str, int]] = {}
        # P0（2026-12-24）：卡片命中/跳过留痕的去重集合（per-run，见 `_note`）
        self._seen: Dict[str, set] = {}

    # ---- registration -------------------------------------------------
    def register(self, card: CardSpec, hook: str, fn: Callable[[dict], Sequence[Effect]],
                 priority: int = 50) -> None:
        with self._lock:
            self._hooks.register(f"card:{card.id}", hook, fn,
                                 priority=priority, owner=card)
            self._cards[card.id] = card

    def register_native(self, subscriber: str, hook: str, fn: Callable[[dict], Any],
                        priority: int = 50) -> None:
        """注册主链原生能力；异常用信封上抛，不套卡片的 fail-open。"""
        self._hooks.register(f"native:{subscriber}", hook, fn, priority=priority)

    def add_card(self, card: CardSpec) -> None:
        with self._lock:
            self._cards[card.id] = card

    def cards(self) -> List[CardSpec]:
        with self._lock:
            return list(self._cards.values())

    def card(self, card_id: str) -> Optional[CardSpec]:
        return self._cards.get(card_id)

    # ---- budget -------------------------------------------------------
    def begin_turn(self, run_id: str) -> None:
        if not run_id:
            return
        with self._lock:
            self._turn_usage[run_id] = {"tokens": 0.0, "over": 0.0}
            self._calls[run_id] = {}
            self._seen[run_id] = set()

    def end_turn(self, run_id: str) -> None:
        with self._lock:
            self._turn_usage.pop(run_id, None)
            self._calls.pop(run_id, None)
            self._seen.pop(run_id, None)

    @staticmethod
    def _ctx_budget() -> int:
        try:
            from ..qd_config import _card_ctx_budget
            return int(_card_ctx_budget())
        except Exception:
            try:
                return int(os.getenv("QD_CARD_CTX_BUDGET", "4000"))
            except Exception:
                return 4000

    @staticmethod
    def _calls_budget() -> int:
        try:
            from ..qd_config import _card_calls_budget
            return int(_card_calls_budget())
        except Exception:
            try:
                return int(os.getenv("QD_CARD_CALLS_BUDGET", "4"))
            except Exception:
                return 4

    def reserve_call(self, run_id: str, card_id: str) -> bool:
        """LLM 调用预算（review/voi 等卡用；Phase A 无消费方）。"""
        with self._lock:
            used = self._calls.setdefault(run_id or "", {})
            total = sum(used.values())
            if total >= self._calls_budget():
                return False
            used[card_id] = used.get(card_id, 0) + 1
            return True

    # ---- emit ---------------------------------------------------------
    def _note(self, run_id: str, trace: Any, event: str, card: CardSpec,
              hook: str, **extra) -> None:
        """卡片「命中 / 跳过」留痕（P0 可观测性，2026-12-24）。

        【为什么必须有】此前只有 `card_metric`（卡片自己上报的指标），
        `emit` 里被 disabled/域不匹配跳过的卡片**完全不可见** ⇒ 无法回答
        「这张卡本轮到底生效了吗」，也无法在退役 plan 预选（P2）后回归卡片。

        【为什么去重】`emit` 每步都会跑（一轮可达 40 步），逐次落 trace 会刷爆。
        每 run 每个 `(hook, card_id, event)` 只留第一条 ⇒ 上限 = 卡片数 × hook 数。
        非安全语义：留痕失败一律吞掉（fail-open），绝不影响主链。
        """
        if trace is None:
            return
        try:
            key = f"{hook}|{getattr(card, 'id', '')}|{event}"
            with self._lock:
                seen = self._seen.setdefault(run_id or "", set())
                if key in seen:
                    return
                seen.add(key)
            payload = {"card_id": getattr(card, "id", ""),
                       "card_version": getattr(card, "version", 1),
                       "hook": hook,
                       "declared_status": getattr(card, "status", "")}
            # 注意：**不能**再把 `event` 放进 kwargs —— `trace.emit(event, **kw)`
            # 的第一个位置参数就叫 event，同名 kw 会 TypeError（实测被 fail-soft 吞掉）。
            payload.update(extra)
            trace.emit(event, **payload)
        except Exception:
            pass

    def emit(self, hook: str, ctx: dict) -> List[Emission]:
        run_id = str((ctx or {}).get("run_id") or "")
        trace = (ctx or {}).get("trace")
        budget = self._ctx_budget()
        out: List[Emission] = []
        # K4（2026-12-19）：按 run 域装配。域列表为空 = 未知（plan 前）⇒ 通用执行；
        # 非空时仅执行 manifest `domains` 与之相交（或未声明域）的卡片——金融卡
        # 不再串进 code/control 轮。判定函数单一真源 = `cards/scope.card_applies`。
        _doms = (ctx or {}).get("domains")
        run_domains = ([str(d) for d in _doms]
                       if isinstance(_doms, (list, tuple, set, frozenset)) else [])
        handlers = self._hooks.subscriptions(hook)
        for subscription in handlers:
            card = subscription.owner
            fn = subscription.fn
            if card is None:
                try:
                    fn(dict(ctx or {}))
                except Exception as e:
                    raise HookExecutionError(subscription, e) from e
                continue
            status = card.effective_status()
            if status == "disabled":
                self._note(run_id, trace, "card_skip", card, hook, reason="disabled")
                continue
            if run_domains and card.domains and not card_applies(card.domains, run_domains):
                logger.debug("[card] %s 跳过（域不匹配: %s ∉ %s）",
                             card.id, list(card.domains), run_domains)
                self._note(run_id, trace, "card_skip", card, hook,
                           reason="domain_mismatch:" + ",".join(card.domains))
                continue
            effects: List[Effect] = []
            try:
                raw = fn(dict(ctx or {})) or []
                for e in raw:
                    if isinstance(e, Effect):
                        effects.append(e)
                    elif isinstance(e, dict) and e.get("kind"):
                        effects.append(Effect(str(e["kind"]), e.get("payload"),
                                              bool(e.get("terminal", False))))
            except Exception as e:
                # 卡片异常按 fail_mode：增强类 fail-open；安全/交易类 fail-closed
                logger.warning("[card] %s.%s 执行失败(%s): %s",
                               card.id, hook, card.fail_mode, e)
                if str(card.fail_mode) == "fail-closed" and hook in ("pre_action", "pre_deliver"):
                    effects = [Effect("block", {"error": f"card {card.id} failed"},
                                      terminal=True)]
            # 注入额度只做运行观测：口径统一走 rough_token_count_estimation（CJK
            # 1 token/字符、其余 4 字符/token，与上下文压缩同源）；**不因超阈值丢弃注入**
            # （2026-12-20 用户裁定：估算不精确，不得因 token 大小导致功能缺失）。
            if status == "active" and run_id:
                with self._lock:
                    usage = self._turn_usage.setdefault(
                        run_id, {"tokens": 0.0, "over": 0.0})
                    for e in effects:
                        if e.kind != "inject_context":
                            continue
                        usage["tokens"] += max(
                            1.0, float(rough_token_count_estimation(str(e.payload or ""))))
                    if usage["tokens"] > budget:
                        usage["over"] += 1
            out.append(Emission(card=card, status=status, effects=effects))
            self._note(run_id, trace, "card_hit", card, hook,
                       effective=status, effects=len(effects))
        return out

    def prompt_text(self) -> str:
        """active 的 prompt 卡文本（qd_config 组装 system 时调用）。"""
        blocks: List[str] = []
        for card in self.cards():
            if card.effective_status() != "active" or str(card.kind) != "prompt":
                continue
            fn = getattr(card.module, "prompt_text", None) if card.module else None
            if callable(fn):
                try:
                    txt = str(fn() or "").strip()
                    if txt:
                        blocks.append(txt)
                except Exception as e:
                    logger.warning("[card] prompt_text %s 失败(fail-open): %s", card.id, e)
        return "\n\n".join(blocks)


# ---- singleton --------------------------------------------------------
_RUNTIME: Optional[CardRuntime] = None
_RUNTIME_LOCK = threading.Lock()


def get_runtime() -> CardRuntime:
    global _RUNTIME
    if _RUNTIME is None:
        with _RUNTIME_LOCK:
            if _RUNTIME is None:
                _RUNTIME = CardRuntime()
    return _RUNTIME


def load_cards(force: bool = False) -> CardRuntime:
    rt = get_runtime()
    try:
        from .registry import load_registry
        load_registry(rt, force=force)
    except Exception as e:
        logger.warning("[card] registry 装载失败(fail-open): %s", e)
    return rt