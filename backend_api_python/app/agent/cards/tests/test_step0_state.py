# -*- coding: utf-8 -*-
"""Step 0：跨轮状态重置的源码守卫（行为测试需起整 agent，这里锁接线点）。"""
from __future__ import annotations
from ...paths import AGENT_ROOT, backend_root

import inspect
import sys
from pathlib import Path

sys.path.insert(0, str(backend_root()))

from app.agent.qd_agent import QDAgent
from app.agent import qd_service


def test_run_inner_resets_deviation_count():
    src = inspect.getsource(QDAgent._run_inner)
    assert "self._qd_deviation_count = {}" in src


def test_run_sync_resets_declared_calls_before_prefetch():
    src = inspect.getsource(qd_service.QDAgentService._run_sync)
    assert "agent._qd_declared_calls = {}" in src