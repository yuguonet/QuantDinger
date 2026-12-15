# -*- coding: utf-8 -*-
"""⑦ 参数级熔断文案收敛（方案 P4-1 步 5，2026-12-15）。

**平移契约**：_qd_on_format_error 的文案构建原地迁来——首败即给正确 schema
（根因：按需层模型看不到 schema，只能凭先验编造）、二偏熔断口径一字不改。
台账登记/trace emit/add_message 留在调用方（agent 状态副作用，薄接线）。

**根因**（原 docstring 随迁）：按需层工具（如 write）的 schema **不在**模型上下文里
（T2 降级），模型凭训练先验编造参数名（实测 filePath 驼峰 / content 传 dict）→
校验失败 → 回填观测只有一行短错误、上下文里始终没有正确 schema ⇒ 模型无法修正，
连发 60+ 次烧穿步数。故首败就把**正确 schema** 注入纠正指令——熔断止损，schema
注入给可修正性。
"""
from __future__ import annotations

from typing import Optional


def build_correction(name: str, exc: BaseException, n: int,
                     schema_bits: str, ban_enabled: bool) -> str:
    """⑦ 纠正指令文案——首败给 schema、二偏熔断、否则重试引导（逐字）。"""
    head = f"（参数熔断）工具 {name} 参数非法（第 {n} 次）：{exc}"
    if schema_bits:
        head += f"——正确参数：{schema_bits}。"
    if n >= 2 and ban_enabled:
        head += "该工具本轮已熔断，不要再重试。"
    else:
        head += "请按正确参数重试一次；仍失败将熔断。"
    return head


def should_ban(n: int, ban_enabled: bool) -> bool:
    """二偏（n≥2）且 ban 开 ⇒ 登记熔断台账（调用方 emit trace rehit=False）。"""
    return n >= 2 and ban_enabled
