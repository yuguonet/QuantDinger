# -*- coding: utf-8 -*-
"""qd_sdk smoke —— SDK 路径机制级冒烟（离线、脚本化假模型，不调真实 LLM）。

替代已归档的 legacy `qd_smoke.py`（原脚本测 QDAgent/mimo 机制，随 legacy 一起退役）。
覆盖：
  1. 装配：SDKBridgeAgent 构造、工具面（code_call/read/task 直调，code-only 域隐藏）
  2. 主链 happy path：ScriptedModel → run() 返回 ("Idle", 文本)
  3. stray <tool_call> 文本纠正：第一次输出 <tool_call> → 重试后交付正常文本
  4. 工具结果回写：_record_tool_result → messages 有 tool 消息 + grounding 语料可见
  5. 交付物闭合核对：delivery_verdicts 判未覆盖 + delivery_check trace 事件
  6. SDK Session：SQLiteSession 实例复用

运行：
  python app/agent/scripts/qd_sdk_smoke.py
"""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
AGENT_DIR = HERE.parent.parent            # app/agent
BACKEND_ROOT = HERE.parent.parent.parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("LLM_PROVIDER", "openai")
os.environ.setdefault("OPENAI_API_KEY", "smoke-key")
os.environ.setdefault("QD_EVIDENCE_REVIEW", "0")
os.environ.setdefault("QD_TAIL_WAIT_S", "1")

PASS: list = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    PASS.append((name, bool(ok), detail))
    print(("  [PASS] " if ok else "  [FAIL] ") + name + ((" — " + detail) if detail else ""))
    return bool(ok)


def _scripted(steps_text):
    from agents.testing import ScriptedModel, ModelStep, assistant_message
    return ScriptedModel([ModelStep(output=[assistant_message(t)]) for t in steps_text])


def main() -> int:
    logging.disable(logging.WARNING)
    from app.agent.runtime.env import get_environment
    from app.agent.paths import backend_root
    from app.agent.qd_sdk.agent import SDKBridgeAgent

    env = get_environment({"environment_class": "local", "cwd": str(backend_root())})
    host = SDKBridgeAgent(None, env)
    # 离线冒烟：不跑收尾链（aftercare tail 落库需要 DB；本 smoke 只验证主链机制）
    try:
        host._aftercare._spawn_tail = lambda *a, **k: None
    except Exception:
        pass

    print("test 1: 装配与工具面")
    names = host.tool_registry.list_tools()
    check("工具面装配（含 code_call/read/task）",
          all(n in names for n in ("code_call", "read", "task")) and len(names) >= 50,
          f"n={len(names)}")
    check("非 code-only 直调（code_call 启用）", host.is_tool_enabled("code_call") is True)
    check("code-only 域不直调（get_kline 隐藏）", host.is_tool_enabled("get_kline") is False)
    check("activate_tools 已退役", host.is_tool_enabled("activate_tools") is False)

    print("test 2: 主链 happy path（ScriptedModel）")
    host._thread_model = lambda: _scripted(["可用"])
    st, msg = host.run("你好")
    check("返回 Idle + 文本", st == "Idle" and msg == "可用", f"{st}/{msg!r}")

    print("test 3: stray <tool_call> 文本纠正")
    host.messages.clear()
    host._thread_model = lambda: _scripted([
        "<tool_call>code_call<param_key>code</param_key></tool_call>",
        "正常答复",
    ])
    st, msg = host.run("你好")
    check("stray 重试后交付正常文本", st == "Idle" and "<tool_call>" not in msg and "正常答复" in msg,
          f"{st}/{msg[:40]!r}")

    print("test 4: 工具结果回写（messages + grounding 语料）")
    host.messages.clear()
    host._qd_run_msg_anchor_idx = 0
    host._record_tool_result("get_kline", '{"close": 1680.5}', ok=True,
                             args_json='{"code": "600519"}', tool_call_id="t1")
    check("tool 消息入 messages", host.messages[-1].get("role") == "tool")
    check("grounding 语料可见", "1680.5" in host._grounding._observation_corpus())

    print("test 5: 交付物闭合核对")
    host.messages[:] = [{"role": "user",
                         "content": "[用户问题]\n明天买什么股?\n\n[当前时间] 2026-01-01"}]
    q = host._last_user_query_from_messages()
    v, unc = host._delivery_verdicts("一句话")
    check("问句抽取", q == "明天买什么股?", repr(q))
    check("未覆盖可判定", bool(v) and bool(unc), f"unc={unc}")
    events = []
    from types import SimpleNamespace
    old_trace = host.trace
    host.trace = SimpleNamespace(emit=lambda ev, **kw: events.append((ev, kw)))
    try:
        host._emit_delivery_check(v, unc, True)
        check("delivery_check trace 事件",
              bool(events) and events[0][0] == "delivery_check"
              and events[0][1].get("continuation") is True)
    finally:
        host.trace = old_trace

    print("test 6: SDK Session 复用")
    s1, s2 = host._get_session(), host._get_session()
    check("SQLiteSession 单例复用", s1 is not None and s1 is s2)

    ok = sum(1 for _, o, _ in PASS if o)
    fail = len(PASS) - ok
    print(f"== {ok}/{len(PASS)} passed · {fail} failed ==")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
