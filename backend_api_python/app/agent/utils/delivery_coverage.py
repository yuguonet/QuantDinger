# -*- coding: utf-8 -*-
"""delivery_coverage.py — 交付物逐条覆盖判定（纯函数 · 零 LLM · 零领域词硬编码）。

【出处与迁出】判据源自 qd_agent.py 的结构化闭合核对（2026-12-04 逐条对账版，
修掉旧"全局标识符存在性 + 小数正则常年放行"的结构缺陷：`_ID_TOKEN_RE` 的
点分分支匹配普通小数——"今日上涨 5.5%" 命中 `5.5` ⇒ 全部交付物判覆盖）。
2026-12-04 评审切片 P0-1 收尾时迁出为独立模块（署名：Loomy agent）：迁出
判据**逐字不变**——迁出动机是可单测（qd_agent 顶层 import mimoagent，重依赖
环境下这组纯函数没法直接测）；并新增 `delivery_verdicts`（逐条判定明细，
供 qd_agent.step() 落 `delivery_check` trace，覆盖率可聚合）。

【判据】参与口径先行：deliverable 侧**必须含标识符或数字**才参与检查
（纯中文关键词短语如"资金流向"按纯定性跳过——沿原实现拍板的边界）。
参与后再分两种可判形态：
  A 计数型（"含10只具体代码"/"3个候选工具"）：答案里 distinct 6 位代码数 ≥ N；
  A2 条目型（2026-12-28 P0-3 新增，"3 条要点"）：单位**条** = 条目计数，
    判定 = 答案里的编号/项目符号行数（或中文序数"第一/第二…"）≥ N。
    与 A 分开的理由：清单型交付（"给三条理由"）数的是**条目**，不是标的代码；
    沿用 A 会把"3 条理由"错判成"要 3 只股票"（恒 missing ⇒ 误触发回炉）。
    单位"只/个"保持 A 口径**冻结**（历史 deliverables 里"3 个代码"依赖它）；
  B 关键词型（仅对**自带锚点**的 deliverable 生效，如"近5日资金流向"）：
    deliverable 的中文二元组滑窗任一出现在答案里，且命中处 ±40 字符内有
    数字 ⇒ covered；有词无数字同样 missing（只有数字不算交付——那可能
    引的是别的口径）。

【已知局限】生产中预选产出的交付短语多为纯中文（无数字无标识）⇒ 逐条
核对实际主要拦**计数型承诺**。放宽参与口径属判据语义变更（会把"给出方向
判断"这类定性要求卷进检查、制造假续跑），须另行拍板，本模块不擅自放宽。

【已知保守性】B 判据在**第一个**在答案中出现的二元组处即裁决：若该处无
邻近数字而另一二元组处有，判 missing。宁缺勿滥，续跑闸兜底。

【红线】改判据语义必须同步 tests/test_delivery_coverage.py 的期望值；
qd_agent 只 import 不复制，防止两处漂移。
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

__all__ = ["_deliverable_covered", "_uncovered_deliverables", "delivery_verdicts"]

# 标识符探测（通用、领域无关）：只用于 **deliverable 侧**判定"这条要求是否
# 指向具体对象"（决定是否参与检查）。答案侧不使用本正则——旧全局判据的病根
# 就是拿它扫答案，点分分支匹配普通小数 ⇒ 常年放行（见模块 docstring）。
_ID_TOKEN_RE = re.compile(
    r"\b\d{6}\b"
    r"|\b[A-Za-z][\w-]*\d[\w-]*\b"
    r"|\b[A-Za-z][A-Za-z0-9_]{9,}\b"
    r"|\b[\w-]+\.[\w-]+\b"
)

_CODE_RE_FALLBACK = re.compile(r"(?<!\d)\d{6}(?!\d)")
_CODE_RE_CACHE: dict = {"epoch": -1, "re": None}


def _code_re():
    """标的代码正则：聚合各域卡片 `subject.code_pattern`（按注册表 epoch 缓存）。

    2026-12-28 去领域耦合：原硬编码 6 位数字；卡片未声明时回落旧形态（行为不变）。
    """
    ep = -1
    try:
        from ..domain_profiles import epoch, subject_code_patterns
        ep = epoch()
        if _CODE_RE_CACHE.get("epoch") == ep and _CODE_RE_CACHE.get("re") is not None:
            return _CODE_RE_CACHE["re"]
        pats = subject_code_patterns()
    except Exception:
        pats = ()
    rx = _CODE_RE_FALLBACK
    if pats:
        try:
            rx = re.compile("|".join("(?:%s)" % p for p in pats))
        except re.error:
            rx = _CODE_RE_FALLBACK
    try:
        if ep >= 0:
            _CODE_RE_CACHE.update(epoch=ep, re=rx)
    except Exception:
        pass
    return rx
# 计数单位参与口径：只/个 = 标的代码计数（冻结）；条 = 条目计数（P0-3）
_COUNT_RE = re.compile(r"(\d+)\s*([只个条])")
# 条目计数代理（框架通用、领域无关）：行首编号 / 项目符号 / 中文序数
_ITEM_LINE_RE = re.compile(
    r"(?m)^\s*(?:[-*•·]|\(?\d{1,2}[.、)）]|（\d{1,2}）|[一二三四五六七八九十]{1,3}[、.])")
_ITEM_ORDINAL_RE = re.compile(r"第[一二三四五六七八九十]{1,3}")


def _count_items(text: str) -> int:
    """答案里的**条目数**（编号/项目符号行 与 中文序数 取大者）。

    为什么取 max：模型可能写"1. … 2. …"也可能写"第一…第二…"，两种都是显式清单；
    纯散文（无任何标记）计 0 ⇒ 判 missing，属刻意保守（漏交付比多一次有界续跑更贵）。
    """
    t = str(text or "")
    return max(len(_ITEM_LINE_RE.findall(t)), len(_ITEM_ORDINAL_RE.findall(t)))


def _deliverable_covered(d: str, text: str) -> str:
    """单条 deliverable 的确定性覆盖判定。返回 "covered" / "missing"。

    判据与语义见模块 docstring；本函数保持与 qd_agent 2026-12-04 逐条版
    **逐字等价**（迁出不变式）。
    """
    t = str(text or "")
    d = str(d or "")
    m = _COUNT_RE.search(d)
    if m:
        n = max(1, int(m.group(1)))
        if m.group(2) == "条":
            return "covered" if _count_items(t) >= n else "missing"
        return "covered" if len(set(_code_re().findall(t))) >= n else "missing"
    # 关键词型：deliverable 的中文 2 字组合（二元组滑窗）任一出现在答案里，
    # 且命中处 ±40 字符内有数字 ⇒ covered。中文交付措辞不逐字复现答案
    # （"资金流向" vs 答案写"资金今日净流入"），精确子串过严；二元组+邻近数字
    # 是可判定的结构代理。全部组合缺席 ⇒ missing（有词无数字同样 missing）。
    # 收集**全部**中文段（不止首个）的二元组——避免"针对 600519 这类强势股…"只取到首段
    # "针对"而漏判后面真正有意义的段。改语义须同步 tests/test_delivery_coverage.py。
    bigrams = set()
    for seg in re.finditer(r"[一-鿿]{2,}", d):
        s = seg.group(0)
        bigrams |= {s[i:i + 2] for i in range(len(s) - 1)}
    if bigrams:
        for bg in sorted(bigrams, key=len, reverse=True):
            i = t.find(bg)
            if i >= 0:
                window = t[max(0, i - 40): i + len(bg) + 40]
                return "covered" if re.search(r"\d", window) else "missing"
    return "missing"             # 全部组合缺席 ⇒ 判未覆盖


def delivery_verdicts(text: str, deliverables: list) -> List[Dict]:
    """逐条判定明细（P0-1 收尾新增）：只含**参与检查**的 deliverable。

    参与口径与 `_uncovered_deliverables` 一致：deliverable 侧含标识符或数字
    才检查（纯定性要求不参与）。无中文段的标识型 deliverable（极罕见，预选
    契约要求中文短语）沿用原实现语义判 missing，kind 记 "other"。

    Returns:
        [{"deliverable": str, "kind": "count"|"items"|"keyword"|"other",
          "verdict": "covered"|"missing", "required": Optional[int],
          "found": Optional[int]}]
    """
    t = str(text or "")
    out: List[Dict] = []
    for d in deliverables or []:
        d = str(d or "")
        if not (_ID_TOKEN_RE.search(d) or re.search(r"\d", d)):
            continue                       # 纯定性：不参与检查
        m = _COUNT_RE.search(d)
        if m:
            n = max(1, int(m.group(1)))
            if m.group(2) == "条":     # 条目型（P0-3）：数编号/序数条目，不数代码
                found = _count_items(t)
                out.append({"deliverable": d, "kind": "items",
                            "verdict": "covered" if found >= n else "missing",
                            "required": n, "found": found})
                continue
            found = len(set(_code_re().findall(t)))
            out.append({"deliverable": d, "kind": "count",
                        "verdict": "covered" if found >= n else "missing",
                        "required": n, "found": found})
            continue
        bigrams = set()
        for seg in re.finditer(r"[一-鿿]{2,}", d):
            s = seg.group(0)
            bigrams |= {s[i:i + 2] for i in range(len(s) - 1)}
        if bigrams:
            verdict = "missing"
            for bg in sorted(bigrams, key=len, reverse=True):
                i = t.find(bg)
                if i >= 0:
                    window = t[max(0, i - 40): i + len(bg) + 40]
                    verdict = "covered" if re.search(r"\d", window) else "missing"
                    break
            out.append({"deliverable": d, "kind": "keyword",
                        "verdict": verdict, "required": None, "found": None})
            continue
        out.append({"deliverable": d, "kind": "other",
                    "verdict": "missing", "required": None, "found": None})
    return out


def _uncovered_deliverables(text: str, deliverables: list) -> List[str]:
    """逐条 deliverable → 证据对账（返回真正 missing 的集合）。

    【为什么改成逐条】旧判据是全局二值（任何标识符出现 ⇒ 全部 covered），
    且点分正则匹配普通小数 ⇒ 金融类回答几乎必然带小数 ⇒ 判据常年放行、
    形同虚设。改成逐条判定后，续跑只在**真的有交付物缺失**时触发一次
    （每轮至多一次的闸不变），测得的 uncovered 才是真信号：可用于 trace
    观测与案例记忆。
    """
    return [v["deliverable"] for v in delivery_verdicts(text, deliverables)
            if v["verdict"] == "missing"]
