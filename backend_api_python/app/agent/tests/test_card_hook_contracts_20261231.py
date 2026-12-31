# -*- coding: utf-8 -*-
"""卡片 hook 契约守卫（2026-12-31 openclaw 助手新增，修改文档 A-3）。

【为什么加它】SDK 移植后，`card.yaml` 里声明的 hook 与 SDK 宿主实际派发的 hook
**曾经不一致**：`on_replan` / `on_compact` 两个生命周期点在整个 `qd_sdk/` 里没有任何
派发源 ⇒ 声明了这两个 hook 的卡（ledger / web_ref）从未被执行过一次，而 manifest
仍写着 active —— 即「假契约」。

2026-12-31 的更新把 ledger 的两个死函数删掉、web_ref 降为 disabled，但**根因未除**：
将来任何人再在 card.yaml 写 `hooks: [on_replan]`，仍会得到一张永不执行的卡，
而且读代码的人（含 LLM）会以为它生效。**本测试把这个漏洞永久封住。**

【红了说明什么】某张 card.yaml 声明了一个 SDK 宿主不派发的 hook。修法二选一：
  ① 在 `qd_sdk/` 补上该 hook 的派发点（确认确有其业务需要）；
  ② 从 card.yaml 与卡实现中删掉该 hook 声明（按「能扔就扔」，多数情况应走这条）。

【为什么用源码文本扫描而非运行时探针】派发点是 `host._card_dispatch("<name>", ...)`，
分散在 `qd_sdk/agent.py` 与 `qd_sdk/deliver_repair.py`。静态扫描不触发 import
（本仓部分模块依赖 psycopg2 等外部件），在任何环境都能跑，且与实现同源。

【为什么不 skip】skip 等于把假契约重新变回静默——正是本测试要消灭的东西。
"""
from __future__ import annotations

import pathlib
import re

AGENT = pathlib.Path(__file__).resolve().parents[1]
QD_SDK = AGENT / "qd_sdk"
CARDS = AGENT / "cards"

#: 允许「声明但无派发源」的 hook 白名单。加入白名单必须有明确理由并写在这里，
#: 否则一律视为假契约。当前为空 —— 所有声明的 hook 都必须有派发源。
ALLOW_UNDISPATCHED: set[str] = set()


def _dispatched_hooks() -> set[str]:
    """扫出 qd_sdk/ 里所有 hook 派发点的 hook 名。

    ★ 2026-12-31（openclaw 助手修正）：本仓有两种派发写法，必须**都**认 ——
      ① `host._card_dispatch("<hook>", ...)` —— qd_sdk/agent.py、deliver_repair.py
      ② `run_cards("<hook>", ...)`        —— qd_sdk/cards.py（pre_action 走这条，
         经 make_pre_action_guardrail 包成 SDK ToolInputGuardrail）
      初版只扫 ①，导致 `anti_pattern` 的 `pre_action` 被误报为「无派发源」。
      误报比漏报更糟 —— 会让人去删一个**正常工作**的接线。故此处两式并扫，
      且下方 test_dispatch_sites_are_discoverable 额外断言 `pre_action` 在集合内，
      防止将来有人再加第三种写法而本正则静默漏扫。
    """
    hooks: set[str] = set()
    for p in QD_SDK.rglob("*.py"):
        src = p.read_text(encoding="utf-8", errors="replace")
        hooks |= set(re.findall(r'_card_dispatch\(\s*["\'](\w+)["\']', src))
        hooks |= set(re.findall(r'\brun_cards\(\s*["\'](\w+)["\']', src))
        hooks |= set(re.findall(r'\bdispatch\(\s*["\'](\w+)["\']', src))
    return hooks


def _declared_hooks() -> dict[str, list[str]]:
    """扫出每张 card.yaml 声明的 hooks（不引 yaml 依赖，正则足够且更稳）。"""
    out: dict[str, list[str]] = {}
    for y in sorted(CARDS.glob("*/card.yaml")):
        src = y.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"^hooks:\s*(\[[^\]]*\])", src, re.M)
        raw = m.group(1) if m else "[]"
        names = re.findall(r"[\w]+", raw)
        out[y.parent.name] = [n for n in names if n not in ("hooks",)]
    return out


def test_dispatch_sites_are_discoverable():
    """前提校验：派发点集合非空 —— 否则下面的断言会因扫描失效而假绿。"""
    hooks = _dispatched_hooks()
    assert hooks, (
        "在 qd_sdk/ 里一个 _card_dispatch(...) 都没扫到 —— "
        "要么 SDK 宿主改用了别的派发写法（请同步更新本测试的正则），要么派发链已断。"
    )
    # 这几个是主链核心，缺失说明链路退化（且同时证明两种派发写法都被扫到）
    for core in ("pre_plan", "pre_deliver", "pre_action", "post_action"):
        assert core in hooks, f"主链核心 hook {core!r} 无派发点，实际扫到：{sorted(hooks)}"


def test_every_declared_hook_has_a_dispatch_site():
    """每张卡声明的每个 hook，都必须在 qd_sdk/ 里有派发源（否则即假契约）。"""
    dispatched = _dispatched_hooks()
    declared = _declared_hooks()
    offenders: list[str] = []
    for cid, hooks in declared.items():
        for h in hooks:
            if h in dispatched or h in ALLOW_UNDISPATCHED:
                continue
            offenders.append(f"  cards/{cid}/card.yaml 声明 hooks: [{h}] —— qd_sdk/ 无派发源")
    assert not offenders, (
        "发现假契约（声明了 SDK 宿主不派发的 hook，这些卡永不执行）：\n"
        + "\n".join(offenders)
        + f"\n  qd_sdk/ 实际派发的 hook：{sorted(dispatched)}"
        + "\n  修法二选一：① 在 qd_sdk/ 补派发点；② 删掉该 hook 声明（多数情况应走这条）。"
    )


def test_disabled_or_hookless_cards_declare_no_hooks():
    """status=disabled 的卡不该声明 hook（声明了也不会被注册，属误导性 manifest）。"""
    offenders: list[str] = []
    for y in sorted(CARDS.glob("*/card.yaml")):
        src = y.read_text(encoding="utf-8", errors="replace")
        st = re.search(r"^status:\s*(\w+)", src, re.M)
        hooks = _declared_hooks().get(y.parent.name) or []
        if st and st.group(1) == "disabled" and hooks:
            offenders.append(f"  cards/{y.parent.name}: status=disabled 却声明 hooks: {hooks}")
    assert not offenders, (
        "disabled 的卡仍在 manifest 里声明 hook（注册器不会加载它 ⇒ 纯误导）：\n"
        + "\n".join(offenders)
    )
