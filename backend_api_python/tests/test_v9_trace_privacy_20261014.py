# -*- coding: utf-8 -*-
r"""A-04：运行记录里的用户输入脱敏（2026-10-14，审计报告 A-04）。

背景：`app/agent/traces/*.jsonl` 是 Git 跟踪文件，`user_input` / `query`
**明文落盘**（抽样："分析雪天盐业"）。报告标的 P2，但它是**保留面最大**的一类数据
（用户输入会进 JSONL + `qd_agent_traces` 表 + 评测侧车）。

契约：**用户输入只在 `utils.mask.mask_user_text` 这一个入口脱敏**，
所有落盘 sink（现为 `qd_aftercare` 的终答落盘）共用它 ⇒ 不允许出现"半边脱敏"
（漏一个出口 = 等于没脱）。口径开关 `QD_TRACE_MASK_USER_INPUT`（默认开）。

★ 反向对照不可省：只测"敏感串被抹"的话，一个 `return "***"` 的假实现也能全绿
  ⇒ 必须同时证明**正常问句零改动**。
"""
from __future__ import annotations

from app.agent.utils.mask import mask_user_text, user_input_mask_enabled

PHONE = "13812345678"
ID_CARD = "11010119900307123X"
NORMAL_Q = "分析雪天盐业，看看 MACD 和筹码分布"


# ── 脱敏规则本身 ──

def test_mask_user_text_masks_phone():
    out = mask_user_text(f"联系电话 {PHONE} 帮我看下")
    assert PHONE not in out
    assert "138****78" in out          # 手机号按前 3 后 2 保留，仍可定位


def test_mask_user_text_masks_id_card():
    assert ID_CARD not in mask_user_text(f"身份证 {ID_CARD}")


def test_mask_user_text_masks_api_key_kv():
    out = mask_user_text("api_key=abcdef123456 查一下")
    assert "abcdef123456" not in out


def test_mask_user_text_keeps_normal_question():
    """反向对照：正常问句必须原样保留。"""
    assert mask_user_text(NORMAL_Q) == NORMAL_Q


def test_mask_user_text_is_env_toggleable(monkeypatch):
    monkeypatch.setenv("QD_TRACE_MASK_USER_INPUT", "0")
    assert user_input_mask_enabled() is False
    assert mask_user_text(f"电话 {PHONE}") == f"电话 {PHONE}"
    monkeypatch.setenv("QD_TRACE_MASK_USER_INPUT", "1")
    assert user_input_mask_enabled() is True
    assert PHONE not in mask_user_text(f"电话 {PHONE}")


# ── 结构守卫：落盘 sink 必须共用同一个入口 ──

def test_sink_uses_the_shared_mask_entry():
    """★ 脱敏入口唯一：终答落盘 sink 必须直接用 `utils.mask.mask_user_text`，
    不许自建一份（自建 = 开关对那一路失效）。
    """
    import os
    src = open(os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "app", "agent", "qd_aftercare.py"), encoding="utf-8").read()
    assert "from .utils.mask import mask_user_text" in src
    assert "_mask_user_text(answer)" in src


def test_no_sink_calls_raw_mask_text_directly():
    """源码层守卫：sink 里不许出现绕过开关的裸 `mask_text(` 调用。"""
    import ast
    import os
    for rel in ("app/agent/qd_aftercare.py",):
        src = (os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + "/" + rel)
        with open(src, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        bad = [n.lineno for n in ast.walk(tree)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
               and n.func.id == "mask_text"]
        assert not bad, f"{rel} 第 {bad} 行绕过 mask_user_text 直接调 mask_text"