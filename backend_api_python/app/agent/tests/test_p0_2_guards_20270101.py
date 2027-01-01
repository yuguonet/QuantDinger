# -*- coding: utf-8 -*-
"""P0-2 回归守卫（2027-01-01）——三条主链接线不许再断。

1. **pre_plan 注入真的进了「模型看到的任务文本」**（2026-12-31 A-5 修）：
   原实现把注入走 `self.add_message(...)` 只写 host.messages，SDK session 路径下
   `Runner.run_sync(self._agent, text ...)` 的 input 就是 text ⇒ 模型看不到。
   守卫：用 ScriptedModel 包一层采集 `get_response(input=...)`，断言含
   「【工作记忆注入】」+ 注入正文（防再退回 add_message）。
2. **`_run_config()` 的 tool_not_found_behavior == "return_error_to_model"**：
   SDK 默认 "raise_error"（0.30.0 实测），幻觉工具名会变成整轮异常。
3. **域事实回填（P0-1）**：`_prefetch` report 带 `domain`；`_run_sync` 单点回填
   `_qd_run_domains`（`_apply_run_domain_backfill` 可直测；NO_DOMAIN/空 → 空列表 fail-open）。
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


@pytest.fixture(scope="module")
def host():
    mp = pytest.MonkeyPatch()
    mp.setenv("LLM_PROVIDER", "openai")
    mp.setenv("OPENAI_API_KEY", "test-key")
    mp.setenv("QD_EVIDENCE_REVIEW", "0")
    mp.setenv("QD_TAIL_WAIT_S", "1")
    from app.agent.qd_sdk.agent import SDKBridgeAgent
    from app.agent.runtime.env import get_environment
    from app.agent.paths import backend_root
    env = get_environment({"environment_class": "local", "cwd": str(backend_root())})
    h = SDKBridgeAgent(None, env)
    # 离线：不跑收尾链（aftercare tail 落库需要 DB；本守卫只验主链机制）
    try:
        h._aftercare._spawn_tail = lambda *a, **k: None
    except Exception:
        pass
    yield h
    mp.undo()


def _flatten(x) -> str:
    """把 SDK 的 input（str / list[dict] / pydantic item）尽量拍成可搜的文本。"""
    if x is None:
        return ""
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        return " ".join(_flatten(v) for v in x.values())
    if isinstance(x, (list, tuple)):
        return "\n".join(_flatten(i) for i in x)
    for attr in ("content", "text"):
        v = getattr(x, attr, None)
        if isinstance(v, str):
            return v
        if isinstance(v, (list, tuple, dict)):
            return _flatten(v)
    return str(x)


def _capturing_scripted(texts, captured):
    """ScriptedModel 包一层：记录每次 get_response 的入参（input 等）。"""
    from agents.testing import ScriptedModel, ModelStep, assistant_message
    sm = ScriptedModel([ModelStep(output=[assistant_message(t)]) for t in texts])
    _orig = sm.get_response

    async def _rec(*a, **k):
        captured.append("\n".join(
            [_flatten(v) for v in a] + [_flatten(v) for v in k.values()]))
        return await _orig(*a, **k)

    sm.get_response = _rec
    return sm


def test_pre_plan_injection_reaches_model_input(host, monkeypatch):
    """pre_plan 卡片的注入正文必须出现在首次 LLM 调用的 input 里（不是 host.messages）。"""
    PROBE = "PROBE-PREPLAN-INJECT-42"
    monkeypatch.setattr(
        host, "_card_dispatch",
        lambda hook, **kw: (None, PROBE) if str(hook) == "pre_plan" else (None, None))
    captured: list = []
    host._thread_model = lambda: _capturing_scripted(["flat answer"], captured)
    st, msg = host.run("你好")
    assert st == "Idle", f"status={st}"
    assert captured, "模型未被调用（ScriptedModel 无 get_response 记录）"
    joined = "\n".join(captured)
    assert "【工作记忆注入】" in joined, "pre_plan 注入没进模型 input（A-5 回归）"
    assert PROBE in joined, "注入正文没进模型 input（A-5 回归）"


def test_run_config_tool_not_found_behavior(host):
    """tool_not_found_behavior 必须是 return_error_to_model（SDK 默认 raise_error 会整轮抛错）。"""
    cfg = host._run_config()
    assert getattr(cfg, "tool_not_found_behavior", None) == "return_error_to_model"


def test_domain_backfill_apply():
    """P0-1：`_apply_run_domain_backfill` 三态（域 / NO_DOMAIN 哨兵 / 缺字段）。"""
    from app.agent.qd_service import _apply_run_domain_backfill

    a = SimpleNamespace()
    _apply_run_domain_backfill(a, {"domain": "finance"})
    assert a._qd_run_domains == ["finance"]
    assert a._qd_pending_run_domains == ["finance"]

    b = SimpleNamespace()
    _apply_run_domain_backfill(b, {"domain": "general"})   # NO_DOMAIN 哨兵
    assert b._qd_run_domains == [], "NO_DOMAIN 应视同未判出域（fail-open 通用执行）"
    assert b._qd_pending_run_domains == []

    c = SimpleNamespace()
    _apply_run_domain_backfill(c, {})                      # report 无 domain 字段
    assert c._qd_run_domains == []


def test_prefetch_report_carries_domain():
    """P0-1：`_prefetch` 的 report 必须带 `domain` 字段（`_run_sync` 回填的唯一来源）。"""
    from app.agent.qd_service import QDAgentService
    svc = QDAgentService()
    _task, rep = svc._prefetch("分析一下 600519 明天走势", "__p0_2_domain_probe__")
    assert "domain" in rep, "report 缺 domain 字段（P0-1 回填源缺失）"
    assert rep.get("domain") == "finance", f"域判定异常: {rep.get('domain')!r}"
