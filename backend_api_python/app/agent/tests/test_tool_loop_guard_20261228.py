# -*- coding: utf-8 -*-
"""工具循环病灶回归（2026-12-28 实盘：明天买什么股? 21 步）。

根因链（trace 实证）：
  1. 模型 `read_artifact(json_paths=23 段)`（上限 16）→ 工具返回 success=False；
  2. `tool_fail` 把这种**参数可修正错误**按工具故障处理，首败即整轮 ban
     `read_artifact` ⇒ 后续 3 次读取全被熔断短路；
  3. 模型转 `code_call`（stdout 3~4KB > 预览 2KB 只回尾部）→ 反复改格式重跑 5 次。

本文件钉住：参数/路径类错误不熔断工具（二败才 ban）；真实故障仍首败即 ban；
code_call 默认预览窗口能容纳常见 4KB 级打印（不再逼模型重跑缩输出）。
"""
from __future__ import annotations

from app.agent.breakers.tool_fail import on_failure
from app.agent.run_context import RunContext


def _fail(output: str):
    return {"success": False, "output": output, "metadata": {}}


def test_read_artifact_limit_error_is_correctable_not_banned():
    ctx = RunContext()
    banned = {}
    act = {"tool": "read_artifact"}
    _err = "[工具执行失败] json_paths 最多 16 段（收到 23），请分批读取"
    hit, hint = on_failure(act, _fail(_err), ctx, banned, True)
    assert hit is False, "参数可修正错误首败不应 ban 工具"
    assert "参数可修正" in (hint or "") and "read_artifact" not in banned
    # 同工具第二次再犯才熔断（防原样空转）
    hit2, _ = on_failure(act, _fail(_err), ctx, banned, True)
    assert hit2 is True and "read_artifact" in banned


def test_read_artifact_path_errors_are_correctable():
    for msg in (
        "[工具执行失败] json_path 读取失败: json_path 'a.b' 的键 'b' 不存在",
        "[工具执行失败] artifact 读取失败: 文件不存在",
        "[工具执行失败] artifact 读取失败: max_bytes 不足以容纳下一个完整 UTF-8 字符",
    ):
        ctx, banned = RunContext(), {}
        hit, hint = on_failure({"tool": "read_artifact"}, _fail(msg), ctx, banned, True)
        assert hit is False and "参数可修正" in (hint or ""), msg
        assert not banned, msg


def test_real_tool_failure_still_bans_on_first_failure():
    ctx, banned = RunContext(), {}
    hit, _ = on_failure(
        {"tool": "get_kline"}, _fail("Error: 数据源连接超时"), ctx, banned, True)
    assert hit is True and "get_kline" in banned


def test_code_call_default_preview_covers_common_4k_output():
    from app.agent.tools.code_call import CodeCallTool, _tail_preview
    tool = CodeCallTool({})
    assert tool.config.preview_bytes >= 8192
    text = "x" * 4096
    preview, capped = _tail_preview(text, tool.config.preview_bytes)
    assert capped is False and len(preview) == 4096
