# -*- coding: utf-8 -*-
"""预算自动派生测试（2026-12-27）。

契约：
  · QD_CONTEXT_WINDOW 声明模型窗口；工作窗口 = min(声明, 256K)，<64K 不支持钳到 64K；
  · 未声明窗口 → LEGACY 65536，observe 旧默认/逐项 env 原样保留；
  · AUTO 下 observe/read/anchor/tail 预算全部从工作窗口按比例派生，旧比例型
    QD_OBS_* env 不再钉死预算；显式阈值/比例 env 仍可覆盖。
"""
import importlib

import pytest

from app.agent.runtime import budget as B


_ENV_KEYS = [
    "QD_CONTEXT_WINDOW", "QD_COMPACT_WINDOW",
    "QD_LLM_MAX_TOKENS", "OPENAI_MAX_TOKENS",
    "QD_COMPACT_THRESHOLD", "QD_COMPACT_RATIO",
    "QD_TURN_COMPACT", "QD_TURN_COMPACT_THRESHOLD", "QD_TURN_COMPACT_RATIO",
    "QD_OBS_MAX_BYTES", "QD_OBS_INLINE_MAX_BYTES", "QD_OBS_PREVIEW_BYTES",
    "QD_OBS_SUMMARY_KEY_BYTES", "QD_OBS_SUMMARY_BYTES", "QD_OBS_MAX_LINES",
    "QD_OBS_MAX_SPILL_BYTES", "QD_OBS_TABLE_ROWS", "QD_OBS_TABLE_FIELDS",
    "QD_OBS_TABLE_STR_MAX", "QD_OBS_READ_MAX_BYTES", "QD_ARTIFACT_READ_BYTES",
    "QD_COMPACT_ANCHOR_BYTES", "QD_COMPACT_TAIL_CHARS",
]


@pytest.fixture(autouse=True)
def _clean_budget_env(monkeypatch):
    for k in _ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    yield


def test_legacy_mode_when_window_undeclared():
    assert B.auto_mode() is False
    assert B.context_window_tokens() == 65_536
    assert B.compaction_threshold_tokens() == int(65_536 * 0.55)
    assert B.turn_compact_threshold_tokens() == int(65_536 * 0.40)
    b = B.obs_budget()
    assert b["auto"] is False
    assert b["window_bytes"] == 2048
    assert b["inline_max_bytes"] == 0
    assert b["preview_bytes"] == 1024
    assert b["summary_bytes"] == 1024
    assert b["read_max_bytes"] == 8192
    assert b["anchor_bytes"] == 2000
    assert b["tail_chars"] == 8000
    assert b["table_rows"] == 8 and b["table_fields"] == 12 and b["table_str_max"] == 40


def test_auto_mode_caps_working_window_at_256k(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "1024000")  # 1M 模型声明
    assert B.auto_mode() is True
    assert B.context_window_tokens() == 262_144          # 工作窗口封顶 256K
    assert B.compaction_threshold_tokens() == int(262_144 * 0.55)
    assert B.turn_compact_threshold_tokens() == int(262_144 * 0.40)
    b = B.obs_budget()
    assert b["auto"] is True
    assert b["context_window"] == 262_144
    assert b["window_bytes"] == 15_728                   # 0.06·W
    assert b["inline_max_bytes"] == 108_000              # 36k token ×3B（封顶）
    assert b["summary_bytes"] == 4_194                   # 0.016·W
    assert b["preview_bytes"] == 1_048
    assert b["read_max_bytes"] == 20_971                 # 0.08·W
    assert b["anchor_bytes"] == 7_864
    assert b["tail_chars"] == 32_000
    assert b["table_rows"] == 16 and b["table_fields"] == 24 and b["table_str_max"] == 80


def test_declared_window_below_64k_is_clamped(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "32768")
    assert B.context_window_tokens() == 65_536
    b = B.obs_budget()
    assert b["summary_bytes"] == 1048
    assert b["read_max_bytes"] == 8192
    assert b["anchor_bytes"] == 2000


def test_declared_window_mid_value_scales(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "131072")
    assert B.context_window_tokens() == 131_072
    assert B.compaction_threshold_tokens() == int(131_072 * 0.55)
    assert B.turn_compact_threshold_tokens() == int(131_072 * 0.40)
    b = B.obs_budget()
    assert b["summary_bytes"] == 2097                    # 131072*0.016
    assert 8192 <= b["read_max_bytes"] <= 32768
    assert 2000 < b["anchor_bytes"] <= 8000


def test_auto_ignores_legacy_scaled_obs_env(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "262144")
    monkeypatch.setenv("QD_OBS_MAX_BYTES", "2048")
    monkeypatch.setenv("QD_OBS_INLINE_MAX_BYTES", "0")
    b = B.obs_budget()
    assert b["window_bytes"] == 15_728
    assert b["inline_max_bytes"] == 108_000


def test_threshold_reserve_clamp(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "65536")
    monkeypatch.setenv("QD_LLM_MAX_TOKENS", "30000")
    # reserve = 30000 + 8192 = 38192；safe = 65536 - 38192 = 27344
    assert B.reserve_tokens() == 38_192
    assert B.compaction_threshold_tokens() == 27_344
    assert B.turn_compact_threshold_tokens() == int(65_536 * 0.40)


def test_explicit_overrides_win(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "262144")
    monkeypatch.setenv("QD_COMPACT_THRESHOLD", "5000")
    assert B.compaction_threshold_tokens() == 5000
    monkeypatch.delenv("QD_COMPACT_THRESHOLD")
    monkeypatch.setenv("QD_COMPACT_RATIO", "0.30")
    assert B.compaction_threshold_tokens() == int(262_144 * 0.30)
    monkeypatch.setenv("QD_TURN_COMPACT", "0")
    assert B.turn_compact_threshold_tokens() == 0


def test_invalid_window_falls_back(monkeypatch):
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "abc")
    assert B.context_window_tokens() >= 65_536
    # 不抛错，且仍是可用的正值
    assert B.compaction_threshold_tokens() >= 2048


def test_qd_config_delegates_to_budget(monkeypatch):
    qd_config = importlib.import_module("app.agent.qd_config")
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "262144")
    assert qd_config._context_window() == 262_144
    assert qd_config._compaction_threshold() == B.compaction_threshold_tokens()
    assert qd_config._turn_compact_threshold() == B.turn_compact_threshold_tokens()
    monkeypatch.setenv("QD_CONTEXT_WINDOW", "100000")
    assert qd_config._context_window() == 100_000
    assert qd_config._compaction_threshold() == 55_000