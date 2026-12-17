# -*- coding: utf-8 -*-
"""Step 0 回归：长期记忆在 hist 为空时仍必须注入（P0-5 修复）。"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import sys
from pathlib import Path

sys.path.insert(0, str(backend_root()))

from app.agent.qd_service import _memory_block


class _M:
    async def search(self, q, limit=3, session_id=None):
        return [{"content": "600519 用户偏好长期持有，不要频繁交易"}]

    async def get_history(self, session_id, limit=6):
        return []


def test_long_term_memory_injected_when_history_empty():
    txt, blk, cap = _memory_block(_M(), "帮我看看 600519", "newsession")
    assert "长期记忆" in txt, txt
    assert "600519" in txt
    assert blk.get("injected") is True
    assert cap is not None


class _M2:
    async def search(self, q, limit=3, session_id=None):
        return [{"content": "600519 用户偏好长期持有"}]

    async def get_history(self, session_id, limit=6):
        return [{"role": "user", "content": "随便聊聊天气"}]  # 与问题无关


def test_long_term_memory_survives_irrelevant_history():
    txt, blk, cap = _memory_block(_M2(), "帮我看看 600519", "s2")
    assert "长期记忆" in txt
    assert "会话记忆近史" not in txt
    assert blk.get("injected") is True


class _M3:
    async def search(self, q, limit=3, session_id=None):
        return []

    async def get_history(self, session_id, limit=6):
        return []


def test_no_memory_returns_empty():
    txt, blk, cap = _memory_block(_M3(), "帮我看看 600519", "s3")
    assert txt == ""
    assert blk.get("injected") is False
    assert cap is None