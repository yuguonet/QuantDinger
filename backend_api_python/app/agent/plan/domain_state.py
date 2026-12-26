# -*- coding: utf-8 -*-
"""domain_state.py — 数据域表 · 装配（叶子）。

【职责】"域 → 域内工具"与"域 → 中文标签"两张运行表的唯一装配点：
  · `DATA_DOMAIN_TOOLS`：由工具注册表派生（域名 = `tools/<子目录>` 目录名）；
  · `DOMAIN_LABELS`：由 `tools/<域>/__init__` docstring 首行派生。

【消费者】`plan/tool_groups`（组展开与组描述）、`qd_tool_face`（域描述文案）。

⚠ 两张表都是**原地更新**的容器（消费方多在导入期绑定对象）：重装只能
  `clear()` + `update()`，不得重建对象，否则消费方永远读到空表。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT

import re
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

__all__ = [
    "DATA_DOMAIN_TOOLS", "DOMAIN_LABELS",
    "init_domain_tables", "init_domain_labels", "data_domain_tools",
]


#  一、数据域表（域 → 域内工具名，一级域化后由注册表派生）
# ★ 一级域化（终态）：域名从 tools 子目录派生（provider._domains），不靠词表、
#   不靠工具声明 ⇒ 工具名从此只住工具自己的文件，"补位补出不存在的名字"
#   结构上不可能发生。
#   装配点唯一：`plan/__init__._assemble_domain_tables`（包导入时执行）。
# ⚠️ 域内按名字升序（域内首选 = 注册表首个）。
DATA_DOMAIN_TOOLS: Dict[str, Tuple[str, ...]] = {}

#域名 → 中文标签（**从 tools/<域>/__init__ docstring 派生**，原地更新）。
#  约束来源：tools 拔插、域知识只能来自扫描+docstring，
#  代码里不得维护域名/中文标签硬编码表。
DOMAIN_LABELS: Dict[str, str] = {}

#提取模块 docstring 首行（多行 docstring 只取第一行）
_DOMAIN_DOC_RE = re.compile(r'"""\s*(.+?)(?:"""|\n)')


def init_domain_labels(tools_root: Optional[str] = None,
                       domains: Optional[Iterable[str]] = None) -> None:
    """从 `tools/<域>/__init__.py` 的模块 docstring 派生域中文标签（原地更新）。

    【格式约定】docstring 首行写 `<domain> — <中文用途>。`（" — "可换 "-"，
    若干域沿用 "域工具包（…）" 旧写法也可解析）——提取"域名字符之后、第一个
    括号/句号之前"的中文片段；提不出中文 ⇒ 回退域名本身（fail-open）。

    Args:
        tools_root: 工具目录根（缺省 `app/agent/tools`；测试可指向临时目录）
        domains: 要派生的域名（缺省 DATA_DOMAIN_TOOLS 的键）

    ⚠ 原地更新（容器对象身份不变）：消费方（tool_groups.init_group_desc、
    qd_tool_face 的域描述）在导入期绑定本字典。
    """
    root = Path(tools_root) if tools_root else (AGENT_ROOT / "tools")
    names = list(domains if domains is not None else DATA_DOMAIN_TOOLS)
    out: Dict[str, str] = {}
    for dom in names:
        label = ""
        try:
            text = (root / dom / "__init__.py").read_text(encoding="utf-8")
            m = _DOMAIN_DOC_RE.search(text)
            if m:
                first = re.sub(rf"^{re.escape(dom)}[\s—\-–:：]*", "", m.group(1).strip())
                first = re.split(r"[（(。;；\n]", first)[0].strip()
                label = first[:60]
        except Exception:                     # 目录/文件缺失 ⇒ 回退域名
            label = ""
        out[dom] = label or dom
    DOMAIN_LABELS.clear()
    DOMAIN_LABELS.update(out)


def init_domain_tables(tool_domain_map: Mapping[str, str]) -> None:
    """装配/重装域表（正常装配点在 plan/__init__；拔插演练测试可直呼）。

    Args:
        tool_domain_map: 工具名 → 域名（来自 provider._domains，目录名即域）

    ★ 一级域化：直接按 tool_domain_map（provider._domains，目录扫描派生）分组
       —— 不依赖任何词表或工具侧声明；工具全集以注册表真实在册工具为准。

    ⚠ 原地更新（容器对象身份不变）：消费方多在导入期绑定 `DATA_DOMAIN_TOOLS`，
       重建对象会让他们永远读到空表。
    """
    buckets: Dict[str, List[str]] = {}
    for name, domain in (tool_domain_map or {}).items():
        if not domain or domain == "common":
            continue                       # common 走必注入通道，不进按需候选表
        buckets.setdefault(domain, []).append(name)
    tools_map: Dict[str, Tuple[str, ...]] = {
        dom: tuple(sorted(names))
        for dom, names in buckets.items()
    }

    DATA_DOMAIN_TOOLS.clear()
    DATA_DOMAIN_TOOLS.update(tools_map)


def data_domain_tools(domain: str) -> Tuple[str, ...]:
    """按域取候选工具集：卡片段（显式钉死）优先、注册表派生表兜底。

    【域拔插化】卡片 `domain_tools` 是可选的**显式钉死**子集覆盖段（finance 卡
    有意留空——把工具名抄进卡片会复活已根治的硬连接）；未注册/无卡片/段空域
    返回注册表派生集（与现网行为等价），**禁直接 KeyError 炸全链**。

    Args:
        domain: 一级域（tools 子目录名，如 finance/knowledge/sysctl）。

    Returns:
        工具名元组（域内按名字升序）；未知域返回 ()。
    """
    try:
        from ..domain_profiles import load_profile
        card = load_profile(domain).domain_tools or {}
    except KeyError:
        card = {}
    if card:
        out: List[str] = []
        for names in card.values():
            out.extend(names or ())
        return tuple(dict.fromkeys(out))
    return DATA_DOMAIN_TOOLS.get(domain, ())