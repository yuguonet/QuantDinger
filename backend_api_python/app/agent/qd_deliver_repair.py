# -*- coding: utf-8 -*-
"""交付前校验命中的「定向修复」回合（validate → repair → revalidate，2026-12-26）。

【为什么要有】
num_linter 卡在 pre_deliver 命中确定性 lint 后会给交付文本前置「【交付前校验·拦截】
…不得直接采信」横幅。实测出现两类问题：① 启发式误报把合规交付贴成「疑似编造」；
② 就算命中了，很多点（如「分位未标统计期间」）模型本来可以一句话改对，直接贴横幅
对用户是噪声，对答案也没帮助。
用户裁定「可以接受多一次 LLM」⇒ 命中后先做一次**有界的定向修复**：
  1. 把校验报告原文喂回模型，只让它改被指出的点，数字/结构/其余文字保持原样；
  2. 调用方拿到修复稿后**复验**（再走一遍 pre_deliver）+ 安全门
     （字数上限/禁用承诺/数字溯源，走 `guard_deliver_segment`）；
  3. 复验通过 ⇒ 用修复稿交付（不再贴横幅）；否则沿用原拦截（fail-open）。

【口径与纪律】
- 只发 1 次 LLM 调用（`llm.complete`，temperature=0）；env `QD_DELIVER_REPAIR=0/off`
  可一键关回旧行为（直接贴横幅）。
- 失败一律返回 None，由调用方沿用原流程；本模块自身不抛异常给主链。
- 不接受「复述校验报告」「缩水到一半以下」「原样返回」的修复稿——防模型把答案改没。
- 提示词零领域词（框架层）；领域词表只在域卡片/技能里。
"""
from __future__ import annotations

import os
import re
from typing import Optional

from .log import logger

_REPAIR_ENV = "QD_DELIVER_REPAIR"     # 0/false/off/no 关闭（默认开）
_MAX_TOKENS = 3000
_TIMEOUT_S = 90.0

_SYSTEM = ("你是交付文本的定向修复器。只按给定校验报告修点：不重写全文、"
           "不改数字与口径、不新增事实。直接输出修复后的完整交付正文。")

_USER = """下面这篇交付文本被交付前自动校验命中以下问题：
----- 校验报告 -----
{report}
----- 报告结束 -----

请修复：
1. 只改校验报告指出的问题点（如给「分位/名次」补上统计期间、删改无出处的日期、
   让正文数字与表格一致）；其余文字、数字、标题、结构保持原样，不得新增数字或事实。
2. 若某一条是误报（例如「布林带带内 40% 分位」本来就不需要期间），该句保持原样。
3. 直接输出修复后的完整正文：不要解释、不要加前后缀、不要包代码块。

原文：
{answer}"""

_CODE_FENCE_RE = re.compile(r"^```[^\n]*\n?(.*?)\n?```\s*$", re.S)


def repair_enabled() -> bool:
    v = (os.getenv(_REPAIR_ENV) or "").strip().lower()
    return v not in ("0", "false", "off", "no")


def _strip_fence(s: str) -> str:
    t = str(s or "").strip()
    m = _CODE_FENCE_RE.match(t)
    return m.group(1).strip() if m else t


def repair_blocked_text(answer: str, report: str, *,
                        timeout: float = _TIMEOUT_S) -> Optional[str]:
    """对校验命中的交付文本做 1 次定向修复；失败/不可用返回 None（fail-open）。"""
    src = str(answer or "")
    rep = str(report or "")
    if not src.strip() or not rep.strip():
        return None
    try:
        from .llm import complete
        resp = complete(
            [{"role": "system", "content": _SYSTEM},
             {"role": "user", "content": _USER.format(report=rep[:1200], answer=src)}],
            temperature=0.0, max_tokens=_MAX_TOKENS, timeout=timeout)
        text = _strip_fence(str(getattr(resp, "content", "") or ""))
    except Exception as e:                       # noqa: BLE001 —— 修复是增强，异常不阻断
        logger.warning("[deliver-repair] 定向修复调用失败(fail-open): %s: %s",
                       type(e).__name__, e)
        return None
    if not text or text == src:
        return None
    if "【交付前校验" in text:
        return None
    if len(text) < max(40, int(len(src) * 0.4)):
        return None                               # 明显缩水 ⇒ 不可信，沿用原文
    return text