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


def _fail(output: str, metadata=None):
    return {"success": False, "output": output, "metadata": dict(metadata or {})}


def test_read_artifact_limit_error_is_correctable_not_banned():
    ctx = RunContext()
    banned = {}
    act = {"tool": "read_artifact"}
    _err = "[工具执行失败] json_paths 最多 16 段（收到 23），请分批读取"
    # 2026-12-29：可修正性改由工具显式 metadata.correctable=True 声明
    # （不再由 breaker 按错误文案字符串白名单猜语义）。
    hit, hint = on_failure(act, _fail(_err, {"correctable": True}), ctx, banned, True)
    assert hit is False, "参数可修正错误首败不应 ban 工具"
    assert "参数可修正" in (hint or "") and "read_artifact" not in banned
    # 同工具第二次再犯才熔断（防原样空转）
    hit2, _ = on_failure(act, _fail(_err, {"correctable": True}), ctx, banned, True)
    assert hit2 is True and "read_artifact" in banned


def test_read_artifact_path_errors_are_correctable():
    for msg in (
        "[工具执行失败] json_path 读取失败: json_path 'a.b' 的键 'b' 不存在",
        "[工具执行失败] artifact 读取失败: 文件不存在",
        "[工具执行失败] artifact 读取失败: max_bytes 不足以容纳下一个完整 UTF-8 字符",
    ):
        ctx, banned = RunContext(), {}
        hit, hint = on_failure({"tool": "read_artifact"},
                               _fail(msg, {"correctable": True}), ctx, banned, True)
        assert hit is False and "参数可修正" in (hint or ""), msg
        assert not banned, msg


def test_read_artifact_tool_emits_structured_correctable_flag():
    """来源侧结构化标记：真实 read_artifact + FnToolAdapter 透传 metadata.correctable。"""
    from app.agent.tools._fn_adapter import FnToolAdapter
    from app.agent.tools._base import ToolResult
    from app.agent.tools.artifact_tools import read_artifact

    batch = ",".join("a%d" % i for i in range(24))
    res = read_artifact("no_such.json", json_paths=batch)
    assert isinstance(res, ToolResult) and res.success is False
    assert (res.metadata or {}).get("correctable") is True
    adapter = FnToolAdapter(read_artifact, domain="common")
    out = adapter.execute({"path": "no_such.json", "json_paths": batch})
    assert out.success is False
    assert (out.metadata or {}).get("correctable") is True


def test_error_payload_correctable_flag_preserved():
    """字典错误通道（如 run_skill/skill_run 的 ok=False JSON）透传 correctable。"""
    from app.agent.tools._fn_adapter import FnToolAdapter

    def bad_tool():
        """Bad tool."""
        return {"ok": False, "error": "未知参数: ['x']", "correctable": True}

    out = FnToolAdapter(bad_tool, domain="common").execute({})
    assert out.success is False
    assert (out.metadata or {}).get("correctable") is True


def test_real_tool_failure_still_bans_on_first_failure():
    ctx, banned = RunContext(), {}
    hit, _ = on_failure(
        {"tool": "get_kline"}, _fail("Error: 数据源连接超时"), ctx, banned, True)
    assert hit is True and "get_kline" in banned


def test_code_call_first_failure_allows_fix_retry_second_bans():
    """code_call 是可修正产物：首败给一次修代码重跑，二败才熔断。"""
    ctx, banned = RunContext(), {}
    act = {"tool": "code_call"}
    err = "子进程退出码 1"
    hit1, hint1 = on_failure(act, _fail(err), ctx, banned, True,
                             code_call_retry_max=1)
    assert hit1 is False and "code_call 可修复重试" in (hint1 or "")
    assert "code_call" not in banned
    hit2, _ = on_failure(act, _fail(err), ctx, banned, True,
                         code_call_retry_max=1)
    assert hit2 is True and "code_call" in banned


def test_code_call_retry_disabled_bans_first_failure():
    """QD_CODE_CALL_RETRY_MAX=0 时保持原严格语义：首败即熔断。"""
    ctx, banned = RunContext(), {}
    hit, _ = on_failure({"tool": "code_call"}, _fail("子进程退出码 1"),
                        ctx, banned, True, code_call_retry_max=0)
    assert hit is True and "code_call" in banned


def test_code_call_default_preview_covers_common_4k_output():
    from app.agent.tools.code_call import CodeCallTool, _tail_preview
    tool = CodeCallTool({})
    assert tool.config.preview_bytes >= 8192
    text = "x" * 4096
    preview, capped = _tail_preview(text, tool.config.preview_bytes)
    assert capped is False and len(preview) == 4096
