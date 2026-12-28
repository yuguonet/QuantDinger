# -*- coding: utf-8 -*-
"""W-05 压缩保真契约测试（P2-6，2026-12-28）。

背景：缺陷分析 P2-6 指出压缩保真逻辑（保留最近 N 条工具观测原文、剥
`<context_usage>`、跳过 compact 自身轮、单条 user 只读快照）复杂度高、边界多
（H10 修过一次 user 扫描 break 的实锤 bug），是下一批回归高危区。本文件把
这些不变量钉成红灯，覆盖：

  1. 快照形态：单条 `role=user`、以 `RETAINED_TOOL_PREFIX` 开头，**不含**
     `tool_calls` / `tool_call_id`（模型无从复读旧调用重放）；
  2. 过期信号剥离：tool 正文里的 `<context_usage>…</context_usage>` 必须清掉；
  3. 跳过 compact 自身轮（`compact` 工具输出不进快照）；
  4. 预算：`keep<=0` 返回 []；超 `max_chars` 先丢最早整块、单块超限截断；
  5. 边界：压缩边界之前的工具输出不得被复活（遇 boundary 停扫）；
  6. `_do_compact` 整链形态：重建历史 = system… + boundary + anchor + summary +
     保留快照，且 `_compact_count` 递增。
"""
from __future__ import annotations

import logging
from types import SimpleNamespace

from app.agent.kernel.agent import MimocodeAgent, _recent_tool_tail
from app.agent.kernel.context import (RETAINED_TOOL_PREFIX,
                                      create_compact_boundary_message,
                                      is_compact_boundary_message,
                                      is_compact_summary_message,
                                      is_retained_tool_message)


def _tool_round(tid: str, name: str, content: str) -> list:
    return [
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": tid, "type": "function",
             "function": {"name": name, "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": tid, "content": content},
    ]


def test_snapshot_is_single_user_readonly_block():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "问题"},
        *_tool_round("c1", "get_kline", "close=1481.78"),
        *_tool_round("c2", "get_realtime_quote", "price=1490.20"),
    ]
    tail = _recent_tool_tail(msgs, keep=6)
    assert len(tail) == 1
    snap = tail[0]
    assert snap["role"] == "user"
    assert is_retained_tool_message(snap)
    assert snap["content"].startswith(RETAINED_TOOL_PREFIX)
    # 不得保留旧 tool_calls / tool_call_id（模型无从复读重放）
    assert "tool_calls" not in snap and "tool_call_id" not in snap
    # 两块原文都在，旧→新
    i1 = snap["content"].index("close=1481.78")
    i2 = snap["content"].index("price=1490.20")
    assert i1 < i2


def test_context_usage_footer_is_stripped():
    content = ("close=1481.78\n\n<context_usage>~36000 / ~36044 tokens (98%). "
               "Call compact to summarize history and free context.</context_usage>")
    msgs = [*_tool_round("c1", "get_kline", content)]
    tail = _recent_tool_tail(msgs, keep=6)
    assert len(tail) == 1
    assert "close=1481.78" in tail[0]["content"]
    assert "<context_usage>" not in tail[0]["content"]
    assert "Call compact" not in tail[0]["content"]


def test_compact_own_turn_is_skipped():
    msgs = [
        *_tool_round("c1", "get_kline", "close=1481.78"),
        *_tool_round("c2", "compact", "Compacted conversation (#1)"),
    ]
    tail = _recent_tool_tail(msgs, keep=6)
    assert len(tail) == 1
    assert "close=1481.78" in tail[0]["content"]
    assert "Compacted conversation" not in tail[0]["content"]


def test_keep_zero_returns_empty():
    msgs = [*_tool_round("c1", "get_kline", "close=1481.78")]
    assert _recent_tool_tail(msgs, keep=0) == []
    assert _recent_tool_tail([], keep=6) == []


def test_budget_drops_earliest_block_then_truncates_single():
    old = "A" * 60
    new = "B" * 60
    msgs = [*_tool_round("c1", "t1", old), *_tool_round("c2", "t2", new)]
    tail = _recent_tool_tail(msgs, keep=6, max_chars=80)
    assert len(tail) == 1
    # 最早整块被丢，只留最新块（截断到预算内并标注）
    assert "B" * 60 in tail[0]["content"]
    assert "A" * 60 not in tail[0]["content"]

    tail2 = _recent_tool_tail(msgs[-1:], keep=1, max_chars=40)
    # 单个 tool 消息 = 一块；正文超限 ⇒ 截断 + 标注
    assert "压缩保真截断" in tail2[0]["content"]


def test_boundary_stops_resurrection():
    boundary = create_compact_boundary_message(compact_count=1, pre_tokens=1000)
    msgs = [
        *_tool_round("c0", "old_tool", "old=1"),
        boundary,
        {"role": "user", "content": "new user"},
        *_tool_round("c1", "new_tool", "new=2"),
    ]
    tail = _recent_tool_tail(msgs, keep=6)
    assert len(tail) == 1
    assert "new=2" in tail[0]["content"]
    assert "old=1" not in tail[0]["content"], "压缩边界之前的历史不得被复活"


def test_user_injection_after_tool_does_not_stop_scan():
    """H10 回归：工具后紧跟的 user 注入（tool_hint/卡片 advise）不能截断扫描。"""
    msgs = [
        *_tool_round("c1", "get_kline", "close=1481.78"),
        {"role": "user", "content": "【契约提示】注意口径"},
    ]
    tail = _recent_tool_tail(msgs, keep=6)
    assert len(tail) == 1
    assert "close=1481.78" in tail[0]["content"]


class _FakeModel:
    def __init__(self, summary: str = "SUMMARY-TEXT"):
        self.summary = summary
        self.calls = []

    def query(self, messages):
        self.calls.append(messages)
        return {"role": "assistant", "content": self.summary}


def _bare_agent(messages: list, model=None, tail_chars: int = 8000) -> MimocodeAgent:
    """不走 __init__（重依赖），只挂 `_do_compact` 需要的属性。"""
    ag = object.__new__(MimocodeAgent)
    ag.messages = messages
    ag.model = model or _FakeModel()
    ag._logger_override = logging.getLogger("test.w05")
    ag._compact_count = 0
    ag._compact_instructions = None
    ag.msg_path = ""
    ag.config = SimpleNamespace(compaction_summary_prompt=None,
                                compaction_tail_max_chars=tail_chars)
    return ag


def test_do_compact_rebuilds_history_with_retained_snapshot(monkeypatch):
    monkeypatch.setenv("QD_COMPACT_KEEP_TOOL", "6")
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "原始问题"},
        *_tool_round("c1", "get_kline",
                     "close=1481.78\n\n<context_usage>~36000 / ~36044 (98%) Call compact"
                     "</context_usage>"),
        *_tool_round("c2", "compact", "Compacted conversation (#1)"),
    ]
    ag = _bare_agent(msgs)
    ag._do_compact()

    out = ag.messages
    assert ag._compact_count == 1
    assert out[0] == {"role": "system", "content": "sys"}
    assert is_compact_boundary_message(out[1])
    assert any(m.get("role") == "user" and str(m.get("content") or "").startswith(
        "[original user issue]") for m in out)
    assert any(is_compact_summary_message(m) for m in out)
    snaps = [m for m in out if is_retained_tool_message(m)]
    assert len(snaps) == 1
    assert "close=1481.78" in snaps[0]["content"]
    assert "<context_usage>" not in snaps[0]["content"]
    assert "Compacted conversation" not in snaps[0]["content"]
    assert all("tool_calls" not in m and "tool_call_id" not in m for m in out)
    # 摘要调用只拿到 system + 会话切片 + 摘要请求（无工具）
    assert ag.model.calls and ag.model.calls[0][-1]["role"] == "user"


def test_do_compact_keeps_history_when_summary_empty(monkeypatch):
    monkeypatch.setenv("QD_COMPACT_KEEP_TOOL", "6")
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "问题"},
        *_tool_round("c1", "get_kline", "close=1"),
    ]
    ag = _bare_agent(msgs, model=_FakeModel(summary=""))
    before = [dict(m) for m in msgs]
    ag._do_compact()
    assert ag.messages == before
    assert ag._compact_count == 0
