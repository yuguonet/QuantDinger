# -*- coding: utf-8 -*-
"""上下文预算自动推导（单一事实源）。

用户裁定（2026-12-27）：
  · 只支持 QD_CONTEXT_WINDOW >= 64K 的模型；更低的模型放弃（钳到 64K 并 warning）。
  · 最佳工作窗口 256K；模型窗口更大也不放大工作窗口（不是越大越好）。
  · 少 env：只声明 QD_CONTEXT_WINDOW（模型窗口），其余预算自动派生。

两种模式（避免未配置方/旧测试行为漂移）：
  · AUTO   = QD_CONTEXT_WINDOW / QD_COMPACT_WINDOW 任一非空：
             W = min(声明窗口, 262144)；observe / read / anchor / tail / 压缩阈值
             全部从 W 按比例派生。AUTO 模式下旧的比例型 QD_OBS_* 逐项 env
             被忽略（防旧 .env 把新预算钉死）；非比例项（MAX_LINES / SPILL /
             SUMMARY_KEY / RETENTION 等）仍可 env 覆盖。
  · LEGACY = 两者皆空：保持改造前完全一致（窗口 65536、observe 2KB/1KB/1KB/
             inline 0 等），逐项 QD_OBS_* env 照旧生效。

本模块纯标准库、无领域词、不依赖 app 其他模块（避免 import 环）。
"""
from __future__ import annotations

import logging
import os

logger = logging.getLogger(__name__)

MIN_CONTEXT_WINDOW = 65_536          # 支持下限（<64K 模型放弃）
MAX_WORKING_WINDOW = 262_144         # 最佳工作窗口 256K
LEGACY_CONTEXT_WINDOW = 65_536       # 未声明窗口时的旧默认
PROMPT_OVERHEAD_TOKENS = 8_192       # 系统提示 + 工具 schema 固定开销估计（实测 core≈5.3K）
DEFAULT_REQUEST_OUTPUT_TOKENS = 16_384

_BAD_ENV_WARNED: set = set()


def _warn_once(key: str, msg: str, *args) -> None:
    if key in _BAD_ENV_WARNED:
        return
    _BAD_ENV_WARNED.add(key)
    try:
        logger.warning(msg, *args)
    except Exception:  # pragma: no cover —— 日志自身失败不影响预算计算
        pass


def _env_raw(name: str) -> str:
    return (os.getenv(name) or "").strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_raw(name)
    if not raw:
        return int(default)
    try:
        return int(raw)
    except ValueError:
        _warn_once(f"int:{name}:{raw}", "[budget] %s 非整数，忽略: %r", name, raw)
        return int(default)


def _env_pos(name: str, default: int) -> int:
    """正整数 env；<=0 / 非数字回落默认（口径同旧 artifact_tools._env_int）。"""
    val = _env_int(name, default)
    return val if val > 0 else int(default)


def _env_float(name: str, default: float) -> float:
    raw = _env_raw(name)
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError:
        _warn_once(f"float:{name}:{raw}", "[budget] %s 非数字，忽略: %r", name, raw)
        return float(default)


def _clamp(value: int, lo: int, hi: int) -> int:
    return max(int(lo), min(int(value), int(hi)))


# ── 窗口与压缩阈值 ──────────────────────────────────────────────────────────

def auto_mode() -> bool:
    """是否启用自动派生（声明了模型窗口）。"""
    return bool(_env_raw("QD_CONTEXT_WINDOW") or _env_raw("QD_COMPACT_WINDOW"))


def declared_context_window() -> int:
    """声明的模型上下文窗口。

    优先级同旧口径：QD_CONTEXT_WINDOW > QD_COMPACT_WINDOW（旧名兼容）。
    未声明 → LEGACY_CONTEXT_WINDOW(65536)；<64K → 不支持，钳到 64K。
    非法值 → 告警并跳过（同旧口径）。
    """
    for key in ("QD_CONTEXT_WINDOW", "QD_COMPACT_WINDOW"):
        raw = _env_raw(key)
        if not raw:
            continue
        try:
            value = int(raw)
        except ValueError:
            _warn_once(f"win:{key}:{raw}", "[budget] %s 非整数，忽略: %r", key, raw)
            continue
        if value < MIN_CONTEXT_WINDOW:
            _warn_once(
                f"small:{key}:{value}",
                "[budget] %s=%s 低于支持下限 %s：<64K 模型不支持，按 %s 处理",
                key, value, MIN_CONTEXT_WINDOW, MIN_CONTEXT_WINDOW)
            return MIN_CONTEXT_WINDOW
        return value
    return LEGACY_CONTEXT_WINDOW


def context_window_tokens() -> int:
    """有效工作窗口（token）。

    - LEGACY（未声明窗口）：65536（与改造前一致）。
    - AUTO：min(声明窗口, 262144) —— 最佳工作窗口 256K，更大模型不放大。
    """
    if not auto_mode():
        return LEGACY_CONTEXT_WINDOW
    return min(declared_context_window(), MAX_WORKING_WINDOW)


def request_output_tokens() -> int:
    """单次请求输出上限（只用于安全余量计算，不是模型输出能力）。"""
    for key in ("QD_LLM_MAX_TOKENS", "OPENAI_MAX_TOKENS"):
        raw = _env_raw(key)
        if not raw:
            continue
        try:
            value = int(raw)
        except ValueError:
            _warn_once(f"out:{key}:{raw}", "[budget] %s 非整数，忽略: %r", key, raw)
            continue
        if value > 0:
            return value
    return DEFAULT_REQUEST_OUTPUT_TOKENS


def reserve_tokens() -> int:
    """为单次输出 + 系统提示/工具 schema 预留的安全余量。"""
    return max(4096, request_output_tokens() + PROMPT_OVERHEAD_TOKENS)


def compaction_threshold_tokens() -> int:
    """压缩触发阈值（页脚预算分母）：显式 QD_COMPACT_THRESHOLD 优先，否则比例。

    比例默认 0.55；并用 `W - reserve` 夹住，保证 prompt+输出不越窗。
    """
    raw = _env_raw("QD_COMPACT_THRESHOLD")
    if raw:
        try:
            return max(2048, int(raw))
        except ValueError:
            _warn_once("thr:QD_COMPACT_THRESHOLD", "[budget] QD_COMPACT_THRESHOLD 非整数，忽略: %r", raw)
    window = context_window_tokens()
    ratio = min(max(_env_float("QD_COMPACT_RATIO", 0.55), 0.10), 0.95)
    base = max(2048, int(window * ratio))
    safe = max(2048, window - reserve_tokens())
    return min(base, safe)


def turn_compact_threshold_tokens() -> int:
    """轮界主动压缩阈值：QD_TURN_COMPACT=0 关闭；显式阈值优先；否则 0.40·W。"""
    if _env_raw("QD_TURN_COMPACT").lower() == "0":
        return 0
    raw = _env_raw("QD_TURN_COMPACT_THRESHOLD")
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            _warn_once("thr:QD_TURN_COMPACT_THRESHOLD",
                       "[budget] QD_TURN_COMPACT_THRESHOLD 非整数，忽略: %r", raw)
    window = context_window_tokens()
    ratio = min(max(_env_float("QD_TURN_COMPACT_RATIO", 0.40), 0.05), 0.95)
    return min(max(0, int(window * ratio)), compaction_threshold_tokens())


# ── 观测 / 读取 / 压缩保真预算 ────────────────────────────────────────────────

def obs_budget() -> dict:
    """观测层全部预算的单一来源（每次调用实时算，便于测试 monkeypatch env）。"""
    if not auto_mode():
        # LEGACY：与改造前逐项 env + 默认值完全一致
        return {
            "auto": False,
            "context_window": LEGACY_CONTEXT_WINDOW,
            "window_bytes": _env_int("QD_OBS_MAX_BYTES", 2048),
            "inline_max_bytes": max(0, _env_int("QD_OBS_INLINE_MAX_BYTES", 0)),
            "preview_bytes": max(4, _env_int("QD_OBS_PREVIEW_BYTES", 1024)),
            "summary_key_bytes": max(8, _env_int("QD_OBS_SUMMARY_KEY_BYTES", 96)),
            "summary_bytes": max(256, _env_int("QD_OBS_SUMMARY_BYTES", 1024)),
            "max_lines": _env_pos("QD_OBS_MAX_LINES", 2000),
            "spill_bytes": _env_int("QD_OBS_MAX_SPILL_BYTES", 64 * 1024 * 1024),
            "read_max_bytes": max(1, _env_int("QD_OBS_READ_MAX_BYTES", 8192)),
            "read_default_bytes": _env_pos("QD_ARTIFACT_READ_BYTES", 8192),
            "anchor_bytes": max(256, _env_int("QD_COMPACT_ANCHOR_BYTES", 2000)),
            "tail_chars": max(0, _env_int("QD_COMPACT_TAIL_CHARS", 8000)),
            "table_rows": max(1, _env_int("QD_OBS_TABLE_ROWS", 8)),
            "table_fields": max(1, _env_int("QD_OBS_TABLE_FIELDS", 12)),
            "table_str_max": max(1, _env_int("QD_OBS_TABLE_STR_MAX", 40)),
        }

    window = context_window_tokens()
    # 质量优先（用户裁定 2026-12-27）：摘要预算 0.016·W（256K→4.2KB，表格每行可多带字段），
    # 小结果内联封顶 36k token ×3B≈108KB（覆盖实测最大 103KB 的 126 行候选池，避免
    # 摘要+多次 read_artifact 丢细节）；读取窗口 0.08·W（256K→21KB，减少大 artifact 往返）。
    summary_bytes = _clamp(int(window * 0.016), 1024, 8192)
    stem = _clamp(int(window * 0.08), 8192, 32768)  # 读取窗口（定向读要够用）
    return {
        "auto": True,
        "context_window": window,
        "window_bytes": _clamp(int(window * 0.06), 8192, 16384),
        # 小结果整份内联：0.16·W token × 3 B/token，下限 8k token、上限 36k token ≈108KB
        "inline_max_bytes": _clamp(int(window * 0.16), 8000, 36000) * 3,
        "preview_bytes": _clamp(int(window * 0.004), 1024, 2048),
        "summary_key_bytes": max(8, _env_int("QD_OBS_SUMMARY_KEY_BYTES", 96)),
        "summary_bytes": summary_bytes,
        "max_lines": _env_pos("QD_OBS_MAX_LINES", 2000),
        "spill_bytes": _env_int("QD_OBS_MAX_SPILL_BYTES", 64 * 1024 * 1024),
        "read_max_bytes": stem,
        "read_default_bytes": stem,
        "anchor_bytes": _clamp(int(window * 0.03), 2000, 8000),
        "tail_chars": _clamp(int(window * 0.125), 8000, 32000),
        "table_rows": _clamp(summary_bytes // 192, 8, 16),
        "table_fields": _clamp(summary_bytes // 85, 8, 24),
        "table_str_max": _clamp(summary_bytes // 24, 40, 80),
    }


def read_max_bytes() -> int:
    return int(obs_budget()["read_max_bytes"])


def read_default_bytes() -> int:
    return int(obs_budget()["read_default_bytes"])


def anchor_bytes() -> int:
    return int(obs_budget()["anchor_bytes"])


def tail_chars() -> int:
    return int(obs_budget()["tail_chars"])


__all__ = [
    "MIN_CONTEXT_WINDOW", "MAX_WORKING_WINDOW", "LEGACY_CONTEXT_WINDOW",
    "auto_mode", "declared_context_window", "context_window_tokens",
    "request_output_tokens", "reserve_tokens",
    "compaction_threshold_tokens", "turn_compact_threshold_tokens",
    "obs_budget", "read_max_bytes", "read_default_bytes",
    "anchor_bytes", "tail_chars",
]