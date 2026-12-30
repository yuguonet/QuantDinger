# -*- coding: utf-8 -*-
"""code_call L2 窗口：head+tail + 省略标记（2026-12-29 三层分离裁定）。

只改 L2（进上下文的窗口渲染）：L1 落盘原文（stdout/stderr artifact）与
L3 索引行（result_path/stdout_path/...）都不动。本文件钉住：
  · 长输出保留头段（traceback/首行）+ 尾段，中间有真实省略字节数标记；
  · 窗口严格不超 preview_bytes（UTF-8 安全，不劈汉字/emoji）；
  · 落盘 stdout 仍是完整原文（可被 read_artifact 精确取块）；
  · 小输出不受影响；极小预算退化为尾窗（与旧 _tail_preview 行为一致）。
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.agent.tools.code_call import CodeCallTool, _head_tail_preview, _tail_preview


@pytest.fixture()
def artifact_env(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    monkeypatch.setenv("QD_OBS_DIR", str(root))
    monkeypatch.setenv("QD_RUN_ID", "ht_test")
    return root


def test_head_tail_preview_keeps_head_and_tail_with_marker():
    text = "HEAD-LINE\n" + ("中文😀abcdef" * 500) + "\nTAIL-LINE"
    budget = 512
    preview, capped = _head_tail_preview(text, budget)
    assert capped is True
    assert preview.startswith("HEAD-LINE")
    assert preview.endswith("TAIL-LINE")
    assert "bytes omitted" in preview
    assert len(preview.encode("utf-8")) <= budget
    # UTF-8 安全：无替换符/截断异常
    preview.encode("utf-8").decode("utf-8")
    assert "\ufffd" not in preview


def test_head_tail_preview_passthrough_and_tiny_budget_fallback():
    assert _head_tail_preview("short output", 128) == ("short output", False)
    # <32B 退化为尾窗，与旧 _tail_preview 逐字一致（保留多字节字符完整性）
    for budget in (1, 2, 3):
        assert _head_tail_preview("前😀", budget) == ("", True)
    assert _head_tail_preview("前😀", 4) == ("😀", True)
    assert _tail_preview("前😀", 4) == ("😀", True)


def test_code_call_l2_window_head_tail_while_l1_stdout_keeps_full_text(artifact_env):
    tool = CodeCallTool({"timeout": 20, "preview_bytes": 256})
    code = (
        "print('FIRST-ERROR-LINE')\n"
        "print('A' * 1200)\n"
        "print('MIDDLE-SENTINEL')\n"
        "print('B' * 1200)\n"
        "print('LAST-SUMMARY-LINE')\n"
    )
    out = tool.execute({"code": code})
    assert out.success
    # L2 窗口：头尾都在，中间缺口有标记，且受 preview_bytes 约束
    assert "FIRST-ERROR-LINE" in out.output
    assert "LAST-SUMMARY-LINE" in out.output
    assert "bytes omitted" in out.output
    assert "MIDDLE-SENTINEL" not in out.output
    assert out.metadata["preview_bytes"] <= 256
    # L1 落盘：stdout 文件仍是完整原文（三层未混）
    stdout_path = Path(out.metadata["artifacts"]["stdout"])
    full = stdout_path.read_text(encoding="utf-8")
    assert "MIDDLE-SENTINEL" in full and "LAST-SUMMARY-LINE" in full
    assert len(full.encode("utf-8")) > 2000
    # L3 索引行仍在，不被窗口截断影响
    for key in ("result_path:", "stdout_path:", "stderr_path:", "calls_path:"):
        assert key in out.output
