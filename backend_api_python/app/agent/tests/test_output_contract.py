# -*- coding: utf-8 -*-
"""最终输出字数契约测试（TraeCode / 2026-12-19）。"""
from types import SimpleNamespace

import pytest

from app.agent.qd_agent import QDAgent
from app.agent.qd_grounding import _label_hold
from app.agent.utils.output_contract import COMPACT_HOLD_LABEL, answer_char_limit


@pytest.mark.parametrize("query,expected", [
    ("最终只用不超过100字回答", 100),
    ("全文≤ 120 个字符", 120),
    ("结论控制在80字以内", 80),
    ("每条不超过20字；最终回答不超过100字", 100),
    ("全文100字左右", None),
    ("请分析最近60个交易日", None),
])
def test_answer_char_limit(query, expected):
    assert answer_char_limit(query) == expected


def _host(short_reply):
    calls = []
    replies = short_reply if isinstance(short_reply, list) else [short_reply]
    host = SimpleNamespace(
        _qd_output_char_limit=100, _qd_uncovered=None,
        _qd_task_mode="数据", _qd_force_replan="", trace=None)

    def no_tool(hint, prompt, status, label):
        calls.append((hint, prompt, status, label))
        return status, replies[min(len(calls) - 1, len(replies) - 1)]

    host._no_tool_summary_turn = no_tool
    return host, calls


def test_output_length_compresses_over_limit_once():
    host, calls = _host("短结论")
    status, message = QDAgent._enforce_output_length(host, "Idle", "长" * 200)
    assert (status, message) == ("Idle", "短结论")
    assert len(calls) == 1
    assert "最终总长度不超过 100 个字符" in calls[0][1]


def test_output_length_does_not_call_for_compliant_answer():
    host, calls = _host("不应调用")
    status, message = QDAgent._enforce_output_length(host, "Idle", "短结论")
    assert (status, message) == ("Idle", "短结论")
    assert calls == []


def test_output_length_second_attempt_gets_actual_count_feedback():
    host, calls = _host(["长" * 97, "短结论"])
    status, message = QDAgent._enforce_output_length(host, "Idle", "长" * 200)
    assert (status, message) == ("Idle", "短结论")
    assert len(calls) == 2
    assert "实际为 97 个字符" in calls[1][1]


def test_output_length_failure_is_honest_truncation():
    host, calls = _host("仍超长" * 100)
    status, message = QDAgent._enforce_output_length(host, "Idle", "长" * 200)
    assert status == "truncated"
    assert "100 字上限" in message
    assert len(calls) == 2


def test_compact_hold_label_counts_toward_total_limit():
    body = "短" * (100 - len(COMPACT_HOLD_LABEL))
    labelled = _label_hold(body, "详细原因", compact=True)
    assert len(labelled.strip()) <= 100
    assert labelled.startswith(COMPACT_HOLD_LABEL)
    assert "详细原因" not in labelled
