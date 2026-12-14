# -*- coding: utf-8 -*-
"""CardRuntime —— 提智能力卡的宿主钩子总线（Phase A 最小实现）。

设计边界（与 qd_hooks.py 不互通）：
- qd_hooks = session 级外部请求钩子（SSE/停止/step_checks）；
- CardRuntime = 执行核内部能力卡钩子（数据/护栏/校验）。
禁止把 step_checks/probes/event_cb 注册进来。

Phase A 语义：
- 卡片按 manifest.status（env 可覆盖）分 draft/shadow/active/disabled；
- shadow 卡照常执行，但宿主**不应用**其 Effect（只落 card_shadow 观测）；
- active 卡才应用；disabled 卡直接跳过；
- 全局预算 QD_CARD_CTX_BUDGET（inject_context token 估算）与
  QD_CARD_CALLS_BUDGET（LLM 调用数），超预算低优先丢弃并记 dropped。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import os
import threading
import time

from ..log import logger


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
        self._handlers: List[Tuple[int, CardSpec, str, Callable[[dict], Sequence[Effect]]]] = []
        self._cards: Dict[str, CardSpec] = {}
        self._lock = threading.RLock()
        self._turn_usage: Dict[str, Dict[str, float]] = {}
        self._calls: Dict[str, Dict[str, int]] = {}

    # ---- registration -------------------------------------------------
    def register(self, card: CardSpec, hook: str, fn: Callable[[dict], Sequence[Effect]],
                 priority: int = 50) -> None:
        with self._lock:
            self._handlers.append((int(priority), card, hook, fn))
            self._cards[card.id] = card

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
            self._turn_usage[run_id] = {"tokens": 0.0, "dropped": 0.0}
            self._calls[run_id] = {}

    def end_turn(self, run_id: str) -> None:
        with self._lock:
            self._turn_usage.pop(run_id, None)
            self._calls.pop(run_id, None)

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
    def emit(self, hook: str, ctx: dict) -> List[Emission]:
        run_id = str((ctx or {}).get("run_id") or "")
        budget = self._ctx_budget()
        out: List[Emission] = []
        with self._lock:
            handlers = sorted(
                [h for h in self._handlers if h[2] == hook],
                key=lambda h: (-h[0], h[1].id))
        for _pri, card, _hook, fn in handlers:
            status = card.effective_status()
            if status == "disabled":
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
            # 预算只对 active 卡的 inject_context 生效（shadow 不影响宿主）
            if status == "active" and run_id:
                for e in effects:
                    if e.kind == "inject_context":
                        cost = max(1.0, len(str(e.payload or "")) / 2.0)
                        usage = self._turn_usage.setdefault(run_id, {"tokens": 0.0, "dropped": 0.0})
                        if usage["tokens"] + cost > budget:
                            usage["dropped"] += 1
                            effects = [x for x in effects if x is not e]
            out.append(Emission(card=card, status=status, effects=effects))
            if status == "active" and run_id:
                usage = self._turn_usage.setdefault(run_id, {"tokens": 0.0, "dropped": 0.0})
                usage["tokens"] += sum(
                    max(1.0, len(str(e.payload or "")) / 2.0)
                    for e in effects if e.kind == "inject_context")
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