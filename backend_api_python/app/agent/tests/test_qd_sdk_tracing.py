# -*- coding: utf-8 -*-
"""SDK tracing 替换 trace_collector 的机制测试（2026-12-31）。

覆盖：processor 收 span → collector 并入 function span 为 tool 节点；
hook 路径已登记的调用按 (name, 入参) 计数去重，不双记。
"""
from __future__ import annotations

import types

from app.agent.qd_sdk.tracing import (
    QDTraceProcessor,
    SDKTraceCollector,
    get_trace_processor,
)


class _SD:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class _Span:
    def __init__(self, trace_id, span_id, sd, error=None):
        self.trace_id = trace_id
        self.span_id = span_id
        self.parent_id = None
        self.span_data = sd
        self.started_at = 100.0
        self.ended_at = 100.25
        self.error = error


class _Trace:
    def __init__(self, trace_id, name="qd_agent"):
        self.trace_id = trace_id
        self.name = name


def _fn_span(tid, name, args_json, out):
    return _Span(tid, "s-" + name, _SD(type="function", name=name,
                                       input=args_json, output=out))


def test_processor_records_and_pops_trace():
    proc = QDTraceProcessor(cap=4)
    proc.on_trace_start(_Trace("t1"))
    proc.on_span_end(_fn_span("t1", "read_artifact", '{"path": "a.txt"}', "ok"))
    rec = proc.pop("t1")
    assert rec and rec["spans"][0]["type"] == "function"
    assert rec["spans"][0]["name"] == "read_artifact"
    assert proc.pop("t1") is None


def test_collector_ingests_sdk_function_span_as_tool_node():
    proc = get_trace_processor()
    proc.clear()
    proc.on_trace_start(_Trace("t2"))
    proc.on_span_end(_fn_span("t2", "get_kline", '{"code": "600519"}', "bars"))
    c = SDKTraceCollector(session_id="s", user_query="分析 600519")
    n = c.ingest_sdk_traces(["t2"])
    assert n == 1
    assert c._all_tools_called == ["get_kline"]
    assert [x.name for x in c._orphan_tools] == ["get_kline"]
    assert c.stock_code == "600519"


def test_collector_dedupes_hook_recorded_call_against_sdk_span():
    proc = get_trace_processor()
    proc.clear()
    proc.on_trace_start(_Trace("t3"))
    proc.on_span_end(_fn_span("t3", "get_kline", '{"code": "600519"}', "bars"))
    c = SDKTraceCollector(session_id="s", user_query="分析 600519")
    # hook 路径先记了同一次调用 → SDK span 不得双记
    c.on_tool_call("get_kline", {"code": "600519"}, "bars", 1.0)
    n = c.ingest_sdk_traces(["t3"])
    assert n == 0
    assert len(c._orphan_tools) == 1


def test_dedupe_hit_backfills_elapsed_from_sdk_span():
    """hook 路径耗时为 0（SDK 路径传 0.0）⇒ SDK span 按同参回填 elapsed_ms。"""
    proc = get_trace_processor()
    proc.clear()
    proc.on_trace_start(_Trace("t5"))
    proc.on_span_end(_fn_span("t5", "code_call", '{"code": "x"}', "ok"))  # 100.0→100.25s
    c = SDKTraceCollector(session_id="s", user_query="q")
    c.on_tool_call("code_call", {"code": "x"}, "ok", 0.0)
    assert c.ingest_sdk_traces(["t5"]) == 0
    assert c._orphan_tools[0].elapsed_ms == 250.0


def test_collector_records_sdk_trace_ids_in_root_factors():
    proc = get_trace_processor()
    proc.clear()
    proc.on_trace_start(_Trace("t4"))
    proc.on_span_end(_fn_span("t4", "read", '{"path": "x"}', "y"))
    c = SDKTraceCollector(session_id="s", user_query="q")
    c.ingest_sdk_traces(["t4"])
    root = c.on_agent_finish("答", total_steps=1, total_tokens=10, model="m")
    assert root.factors.get("sdk_trace_ids") == ["t4"]
    proc.clear()
