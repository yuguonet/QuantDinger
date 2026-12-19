# -*- coding: utf-8 -*-
"""瞬态控制消息收口守卫（2026-12-19，TraeCode）。

背景：瞬态控制消息的登记是**字符串契约**——注入点写新前缀却忘记登记，就会在会话复用
的 `self.messages` 里活到下一轮，把"已停止探索"变成对下一轮任务的约束（H13 已复发
一次）。根治手段有两条，本文件同时守住：

1. `qd_config.control_message()` = 唯一拼接入口：已登记前缀零副作用；未登记前缀
   **自动登记**（自愈：`is_transient_control` 立即可见 ⇒ 下一轮必被清掉）并把
   前缀留在 `_EXTRA_CONTROL_MARKERS` 里（留痕：证明有人忘了补静态表）。
2. AST 扫描：绕过 API 直接 `add_message("user"/"assistant", "（…")` 的裸前缀，必须
   已在静态表里——覆盖"新代码不走 API"这个残余口子。

易错点：
- 只扫**字面量最左段**（`Constant` / f-string 首段 / `BinOp` 左递归）：变量拼接的
  注入（如 `add_message("user", _tf_msg)`）扫不到，只能靠静态表人工登记；
- `kernel/` 不得 import `qd_config`（领域无关约束），它的两条前缀由静态表登记，
  所以第 2 条对内核是**唯一**防线，不要改成"必须走 API"。
"""
import ast
import pathlib

import pytest

from app.agent import qd_config

_AGENT_DIR = pathlib.Path(__file__).resolve().parents[1]
_SKIP_PARTS = {"tests", "tmp", "traces", "__pycache__", "scripts"}


def test_registered_marker_has_no_side_effect():
    before = list(qd_config._EXTRA_CONTROL_MARKERS)
    assert qd_config.control_message(qd_config.M_PLAN_EXEC, "正文") == "（按计划执行）正文"
    assert qd_config._EXTRA_CONTROL_MARKERS == before


def test_unregistered_marker_self_heals_and_leaves_trace(monkeypatch):
    """未登记 ⇒ 当轮即可被 `is_transient_control` 识别（不污染）+ extras 留痕（可发现）。"""
    monkeypatch.setattr(qd_config, "_EXTRA_CONTROL_MARKERS", [])
    msg = qd_config.control_message("（未登记的新前缀）", "正文")
    assert msg == "（未登记的新前缀）正文"
    assert qd_config._EXTRA_CONTROL_MARKERS == ["（未登记的新前缀）"]
    assert qd_config.is_transient_control(msg) is True
    qd_config.control_message("（未登记的新前缀）", "又一次")
    assert qd_config._EXTRA_CONTROL_MARKERS == ["（未登记的新前缀）"], "同一前缀不得重复登记"


def test_empty_marker_rejected():
    with pytest.raises(ValueError):
        qd_config.control_message("", "正文")


def _literal_head(node):
    """取表达式的**最左**字符串常量（Constant / f-string 首段 / BinOp 左递归）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    if isinstance(node, ast.BinOp):
        return _literal_head(node.left)
    return None


def _marker_of(text):
    """括号开头的文本 → 到**同种**闭括号为止的前缀；非括号开头返回 None。

    不能"取第一个闭括号"：前缀里允许嵌套另一种括号（如 `【工作记忆（压缩保全）】`，
    首个 `）` 属于内部词），按同种配对才能取到真实前缀。
    """
    if not text:
        return None
    pair = {"（": "）", "【": "】"}
    close = pair.get(text[0])
    if close is None:
        return None
    i = text.find(close)
    return text[: i + 1] if i > 0 else text


def _iter_unregistered():
    for fp in _AGENT_DIR.rglob("*.py"):
        if _SKIP_PARTS & set(fp.parts):
            continue
        try:
            tree = ast.parse(fp.read_text(encoding="utf-8"), filename=str(fp))
        except SyntaxError:      # 语法错误由 compileall 管，此处不重复报
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not isinstance(fn, ast.Attribute) or fn.attr != "add_message":
                continue
            if len(node.args) < 2:
                continue
            role = node.args[0]
            if not (isinstance(role, ast.Constant) and role.value in ("user", "assistant")):
                continue
            marker = _marker_of(_literal_head(node.args[1]))
            if marker and not qd_config.is_transient_control(marker):
                yield f"{fp.relative_to(_AGENT_DIR)}:{node.lineno} {marker!r}"


def test_literal_control_messages_are_registered():
    """绕过 control_message 的裸前缀必须已登记（否则下一轮跨轮污染）。"""
    offenders = list(_iter_unregistered())
    assert not offenders, (
        "以下注入前缀未登记进 TRANSIENT_CONTROL_MARKERS（跨轮污染风险）:\n"
        + "\n".join(offenders))