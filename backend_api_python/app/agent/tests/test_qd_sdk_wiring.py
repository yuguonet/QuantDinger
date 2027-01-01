# -*- coding: utf-8 -*-
"""SDK 宿主接线验收：工具结果回写 → grounding 语料/域门；重写轮；run-scoped 语料隔离。"""
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def host():
    mp = pytest.MonkeyPatch()
    mp.setenv("LLM_PROVIDER", "openai")
    mp.setenv("OPENAI_API_KEY", "test-key")
    from app.agent.qd_sdk.agent import SDKBridgeAgent
    from app.agent.runtime.env import get_environment
    from app.agent.paths import backend_root
    env = get_environment({"environment_class": "local", "cwd": str(backend_root())})
    h = SDKBridgeAgent(None, env)
    yield h
    mp.undo()


def _reset(host):
    host.messages.clear()
    host._qd_run_msg_anchor_idx = 0
    host._qd_run_domains = []
    host.last_user_query = ""


def test_record_tool_result_feeds_grounding_corpus_and_domain_gate(host):
    _reset(host)
    host._record_tool_result("get_kline", '{"close": 1680.5}', ok=True,
                             args_json='{"code": "600519"}', tool_call_id="c1")
    assert host.messages[-1]["role"] == "tool" and host.messages[-1]["name"] == "get_kline"
    assert host.messages[-2]["role"] == "assistant" and host.messages[-2].get("tool_calls")
    corpus = host._grounding._observation_corpus()
    assert "1680.5" in corpus
    # 调过 finance 域工具 ⇒ 证据审查适用（只凭标的、无域关键词也判 True）
    assert host._grounding._evidence_review_applies("600519 今天怎么样") is True


def test_scoped_messages_isolates_previous_run(host):
    _reset(host)
    host.messages.append({"role": "tool", "name": "old_tool", "content": "OLD_MARK 999.99"})
    host._qd_run_msg_anchor_idx = len(host.messages)
    host._record_tool_result("get_kline", '{"close": 1680.5}', ok=True,
                             args_json="{}", tool_call_id="c2")
    corpus = host._grounding._observation_corpus()
    assert "OLD_MARK" not in corpus
    assert "1680.5" in corpus


def test_sdk_session_is_sqlite_session_and_reused(host):
    s1 = host._get_session()
    s2 = host._get_session()
    assert s1 is not None and s1 is s2
    import asyncio
    asyncio.run(s1.add_items([{"role": "user", "content": "hello-session"}]))
    items = asyncio.run(s1.get_items())
    assert any("hello-session" in str(i) for i in items)


def test_sdk_usage_flows_to_model_token_stats(host):
    from types import SimpleNamespace
    # 既有欠账（2027-01-01 发现）：此处原写 `from app.agent.qd_sdk.agent import _ModelTokenStats`，
    # 但全仓查无此符号（从未定义）。按测试 intent（宿主 _note_usage 回填 model.token_stats 四字段）
    # 改为复用真实 TokenStats 类（token_stats.py）。
    from app.agent.token_stats import TokenStats
    fake_model = SimpleNamespace(token_stats=TokenStats(), config=None)
    old_model = host.model
    host.model = fake_model
    try:
        host._sdk_usage = {"input": 0, "output": 0, "cached": 0}
        res = SimpleNamespace(context_wrapper=SimpleNamespace(usage=SimpleNamespace(
            input_tokens=120, output_tokens=30,
            input_tokens_details=SimpleNamespace(cached_tokens=50))))
        host._note_usage(res)
        host._flush_usage_to_model()
        ts = fake_model.token_stats
        assert ts.input_tokens == 120 and ts.output_tokens == 30
        assert ts.cache_read_tokens == 50
        assert ts.total_tokens == 200
    finally:
        host.model = old_model


def test_tool_bridge_passes_env_and_state_to_basetool(host):
    import asyncio
    from types import SimpleNamespace
    from app.agent.qd_sdk.tool_bridge import to_function_tool

    seen = {}

    class _T:
        def get_function_definition(self):
            return {"function": {"name": "dummy_tool", "description": "",
                                 "parameters": {"type": "object", "properties": {}}}}

        def execute(self, params, context=None):
            seen.update(context or {})
            return SimpleNamespace(output="ok", success=True)

    ft = to_function_tool(_T())
    asyncio.run(ft.on_invoke_tool(SimpleNamespace(context=host, tool_call_id="tid1"), "{}"))
    assert seen.get("env") is host.env
    assert seen.get("agent") is host
    assert isinstance(seen.get("state"), dict) and seen.get("state") is host._tool_state


def test_run_config_wires_sdk_context_governance(host, monkeypatch):
    rc = host._run_config()
    assert rc.call_model_input_filter is not None        # SDK ToolOutputTrimmer
    assert rc.session_settings is not None
    assert rc.session_settings.limit == 400
    eh = host._error_handlers()
    assert "max_turns" in eh
    from types import SimpleNamespace
    res = eh["max_turns"](SimpleNamespace(run_data=SimpleNamespace(new_items=[])))
    assert "最大步数上限" in str(res.final_output)

    monkeypatch.setenv("QD_SDK_TRIM_TOOL_OUTPUTS", "0")
    monkeypatch.setenv("QD_SDK_SESSION_LIMIT", "0")
    rc2 = host._run_config()
    assert rc2.call_model_input_filter is None
    assert rc2.session_settings is None


def test_delivery_check_verdicts_and_trace_emit(host):
    from types import SimpleNamespace
    old_msgs = list(host.messages)
    old_trace = host.trace
    events = []
    try:
        host.messages[:] = [{"role": "user",
                             "content": "[用户问题]\n明天买什么股?\n\n[当前时间] 2026-01-01"}]
        assert host._last_user_query_from_messages() == "明天买什么股?"
        v, unc = host._delivery_verdicts("一句话")
        assert v and unc and unc[0] == "明天走势(1日)"
        host.trace = SimpleNamespace(emit=lambda ev, **kw: events.append((ev, kw)))
        host._emit_delivery_check(v, unc, True)
        assert events and events[0][0] == "delivery_check"
        assert events[0][1]["continuation"] is True and events[0][1]["uncovered"]
        v2, unc2 = host._delivery_verdicts("明天走势(1日)：预计上涨 3%")
        assert v2 and not unc2
    finally:
        host.messages[:] = old_msgs
        host.trace = old_trace


def test_grounding_gate_triggers_rewrite_for_unsourced_numbers(host):
    _reset(host)
    host.last_user_query = "分析一下贵州茅台 600519 最近走势"
    host._record_tool_result("get_kline", '{"close": 1680.5}', ok=True,
                             args_json="{}", tool_call_id="c3")
    prompts = []

    def _rewrite(prompt):
        prompts.append(prompt)
        return "Idle", "收盘价 1680.5 元（来源 get_kline）。"

    status, message = host._grounding._run_grounding_gate(
        "Idle", "股价 9999.99 元，涨跌幅 88.8%，市盈率 77.7，成交额 66.6 亿，换手率 55.5%。",
        run_rewrite=_rewrite)
    assert prompts, "未溯源数字应触发 grounding 重写轮"
    assert "9999.99" not in message
    assert "1680.5" in message
