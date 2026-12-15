# -*- coding: utf-8 -*-
"""任务类型门控·方法论轮禁数据取证（方案 P4-1 步 6 收敛，2026-12-15）。

**平移契约**：qd_agent._execute_action_impl 内联段原地迁来——文案一字不改。

**根因**（原注释随迁）：规划器已声明任务类型=方法论（用户问方法、非取证任务）
时，域内数据工具直调被拦，逼模型基于注入的技能框架/检索结果直接合成方法论
答案。根除 1.log seq2-16「方法论问题被跑成 15 次取数管线」的病灶。只拦 FnToolAdapter
域内工具（finance/knowledge/schedule…），common/meta（检索、元工具）与 mimo
原生工具（read/grep/glob/bash…）不动——方法论合成仍可读技能/检索。
"""
from __future__ import annotations

from typing import Any, Dict, Optional


def check(action: dict, task_mode: str,
          tool_registry: Any) -> Optional[dict]:
    """方法论轮域内数据工具 ⇒ 短路观测体；否则 None（放行）。"""
    name = str(action.get("tool") or "")
    if str(task_mode or "数据") != "方法论":
        return None
    dom = ""
    try:
        tool = tool_registry.get(name) if name else None
        dom = str(getattr(tool, "domain", "") or "")
    except Exception:
        dom = ""
    if not dom or dom in ("common", "meta"):
        return None
    return {"output": (f"[方法论轮门控] 本轮是方法论问答"
                      f"（任务类型=方法论），工具 {name}（域 {dom}）"
                      "属数据取证——本轮不执行。请基于已注入的技能框架与"
                      "检索结果直接合成方法论交付；确需示例数据演示时，"
                      "用 search_resources 检索知识库，或如实标注"
                      "「该维度以示例数据演示」并说明数据缺口。"),
            "success": False,
            "metadata": {"tool": name, "methodology_gate": True,
                         "domain": dom}}
