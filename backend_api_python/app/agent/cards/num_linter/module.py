# -*- coding: utf-8 -*-
"""num_linter：散文数字 vs Markdown 表格数字的确定性交叉检查。

Phase A 只做保守规则：表格第一列当标签，散文行出现「标签+数字」时，
若与表格同标签数值明显不一致则记一条 issue。只返回 issue，不自动改稿
（shadow；active 时宿主可据此 annotate/重写）。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from ..runtime import Effect

_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])[+-]?\d[\d,]*(?:\.\d+)?%?")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}")


def _f(s: str):
    try:
        return float(str(s).replace(",", "").rstrip("%"))
    except Exception:
        return None


def _close(a: float, b: float) -> bool:
    if a == b:
        return True
    base = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / base <= 0.005 or abs(a - b) <= 0.01


# 名次列（rank=1/2/…/20）不是实体标签：把 "11"/"12" 当标签会让散文里的日期
# （"2026-12-30" → 标签 "12" + 散文 "-30"）被误判成「散文≠表格」（2026-12-31 实测）。
_RANK_LABEL_RE = re.compile(r"^\d{1,3}$")
# 散文匹配前先剥掉日期 token（YYYY-MM-DD / MM-DD），防日期片段被当「标签+数值」
_DATE_TOKEN_RE = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}-\d{1,2}")


def _table_labels(text: str) -> Dict[str, List[float]]:
    labels: Dict[str, List[float]] = {}
    for line in (text or "").splitlines():
        if "|" not in line or _TABLE_SEP.search(line):
            continue
        cells = [c.strip().strip("*") for c in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        label = re.sub(r"[*_`]", "", cells[0]).strip()
        if not label or len(label) < 2 or _RANK_LABEL_RE.match(label):
            continue
        vals = []
        for c in cells[1:]:
            for m in _NUM_RE.findall(c):
                f = _f(m)
                if f is not None:
                    vals.append(f)
        if vals:
            labels.setdefault(label, []).extend(vals)
    return labels


_DATE_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")
# 预测语境（2026-12-28 E2E 实测）：预测型交付会合法写出「明日（YYYY-MM-DD）」
# 「T+1 走势判断」这类**未来交易日标签**（不是数据幻象）。仅当行内有预测语境
# 且日期落在近 20 个交易日内时才豁免；数据陈述式未来日期（如「2026-12-29 收盘…」
# 无预测措辞）仍拦截。
_FORECAST_CTX_RE = re.compile(
    r"明日|明天|次日|后市|下周|本周|预测|展望|走势|判断|预计|目标|T\s*\+\s*\d|届时")
_MAX_FUTURE_TRADING_DAYS = 20


def _forecast_future_days(today) -> set:
    """从 today 起往后 20 个交易日（字符串集合）；日历不可用 ⇒ 空集（不豁免）。"""
    try:
        from app.utils.trading_calendar import next_trading_day
        out, cur = set(), today.isoformat()
        for _ in range(_MAX_FUTURE_TRADING_DAYS):
            nxt = next_trading_day(cur, n=1)
            if not nxt or nxt <= cur:
                break
            out.add(nxt)
            cur = nxt
        return out
    except Exception:
        return set()
# 期间标记：行内出现任一即视为"分位带期间"（近5日 / 20日 / 区间 / T+3 …）
_PERIOD_MARKERS = ("近", "期间", "区间", "日", "周", "月", "T+", "分钟")
# 「分位」不是统计分位的语境（2026-12-26 误报修复）：
#   · 布林带 %B 是「带内位置」（实测：「布林带：价格处于带内 40.66% 分位，带宽 16.36%」），
#     本来就不需要「近N日」期间；
#   · 「全市场分位前 X%」是数据日横截面口径（SKILL 认可写法），也不需要期间。
_PERCENTILE_EXEMPT_CTX = ("布林", "带内", "带宽", "全市场")


def lint_future_dates(text: str, today=None, corpus: str = "") -> List[Dict[str, Any]]:
    """答案里出现**晚于 today** 的 ISO 日期 ⇒ issue（金融"数据幻象"最重项之一）。

    只认 `20xx-xx-xx`；today 缺省取本机日期，解析失败的日期直接跳过（fail-open）。
    证据豁免（2026-12-26，口径同 `qd_agent` 日期编造检测的语料豁免）：
    `corpus`（本轮工具输出语料）里出现过的日期不算编造——`screen_candidates` 的
    `next_trade_day` / `valid_to`（T+1/T+3/T+5 持有截止日）是交易日历标签、恒晚于
    数据日；不豁免会把合规交付按「疑似超前/编造日期」误拦截（实测 2026-12-26：
    2026-12-25 收盘参考里的「下一交易日 2026-12-28」被拦）。
    corpus 取不到（空串）⇒ 不豁免（保守）。
    预测语境豁免（2026-12-28 E2E）：行内有预测措辞（明日/T+1/走势/判断…）且日期
    是近 20 个交易日内的交易日 ⇒ 属 horizon 标签，不拦（实测「明日（2026-12-29）
    1日走势判断」被误拦成编造日期）。
    返回 [{kind, date, line}]。
    """
    from datetime import date as _date
    today = today or _date.today()
    corpus = str(corpus or "")
    allowed = _forecast_future_days(today)
    out: List[Dict[str, Any]] = []
    for i, line in enumerate(str(text or "").splitlines(), 1):
        for m in _DATE_RE.finditer(line):
            try:
                d = _date.fromisoformat(m.group(1))
            except ValueError:
                continue
            if d > today and m.group(1) not in corpus:
                # 预测语境里的近端未来交易日（明日/T+1…）是 horizon 标签，不算编造
                if m.group(1) in allowed and _FORECAST_CTX_RE.search(line):
                    continue
                out.append({"kind": "future_date", "date": m.group(1), "line": i})
    return out


def _corpus_from_ctx(ctx: dict) -> str:
    """本轮工具输出语料（未来日期证据豁免用）；取不到 ⇒ 空串（保守不豁免）。"""
    agent = (ctx or {}).get("agent")
    if agent is None:
        return ""
    try:
        fn = getattr(agent, "observation_corpus", None)
        if callable(fn):
            return str(fn() or "")
    except Exception:
        pass
    try:
        return str(agent._grounding._observation_corpus() or "")
    except Exception:
        return ""


def lint_percentile_without_period(text: str) -> List[Dict[str, Any]]:
    """分位/名次没带期间 ⇒ issue（「近5日 p75」≠「近30日 p75」，跨期间拼分位=口径违规）。

    只扫非表格行（表格有列头承载期间）；行内含任一期间标记即放行；
    命中 `_PERCENTILE_EXEMPT_CTX`（布林带带内位置 / 全市场横截面分位）的行不判违规。
    返回 [{kind, line}]。
    """
    out: List[Dict[str, Any]] = []
    for i, line in enumerate(str(text or "").splitlines(), 1):
        if "|" in line:
            continue
        if any(w in line for w in _PERCENTILE_EXEMPT_CTX):
            continue
        if not re.search(r"(?<![A-Za-z])p\d{1,2}(?![\d%])|分位", line):
            continue
        if any(w in line for w in _PERIOD_MARKERS):
            continue
        out.append({"kind": "percentile_no_period", "line": i})
    return out


def lint_consistency(text: str) -> List[Dict[str, Any]]:
    """返回 [{label, prose, table, line}]；空/无表格返回 []。"""
    text = str(text or "")
    labels = _table_labels(text)
    if not labels:
        return []
    issues = []
    in_table = False
    for i, line in enumerate(text.splitlines(), 1):
        if "|" in line:
            in_table = True
            continue
        if in_table and not line.strip():
            in_table = False
        if "|" in line or (in_table and _TABLE_SEP.search(line)):
            continue
        probe = _DATE_TOKEN_RE.sub(" ", line)
        for label, vals in labels.items():
            if label not in probe:
                continue
            m = re.search(r"(?<![\d.])" + re.escape(label)
                          + r"(?![\d.])\s*(?:为|是|[:：=])?\s*([+-]?\d[\d,]*(?:\.\d+)?%?)",
                          probe)
            if not m:
                continue
            pf = _f(m.group(1))
            if pf is None:
                continue
            if not any(_close(pf, tv) for tv in vals):
                issues.append({"label": label, "prose": pf, "table": vals[:4], "line": i})
                break
    return issues


def _on_pre_deliver(ctx: dict) -> List[Effect]:
    text = str((ctx or {}).get("message") or "")
    # 复验轮（2026-12-26）：定向修复后重跑本卡只回答「还命中吗」——
    # 不重复落指标/annotate（避免一轮两样本污染 num_linter 指标）。
    _revalidate = bool((ctx or {}).get("revalidate"))
    issues = lint_consistency(text)
    # A 类规则下沉（2026-12-26）：原常驻在域纪律散文里的两条**可机判**规则，
    # 改为确定性 lint（散文删掉、规则留在这里）：
    #   · 日期晚于当前数据日 = 编造（「数据幻象」最重事故之一）；
    #   · 分位/名次不带期间 = 口径违规（「近5日 p75」≠「近30日 p75」）。
    # 未来日期：先扫一遍；有命中才去取语料做证据豁免（无命中不白拼语料）。
    _future = lint_future_dates(text)
    if _future:
        _future = lint_future_dates(text, corpus=_corpus_from_ctx(ctx))
    rule_hits = _future + lint_percentile_without_period(text)
    effs: List[Effect] = []
    if not _revalidate:
        effs.extend([
            Effect("metric", {"metric": "num_linter_mismatch_rate",
                              "value": 1.0 if issues else 0.0,
                              "window": "run", "card_id": "num_linter",
                              "card_version": 3}),
            Effect("metric", {"metric": "num_linter_rule_hit_rate",
                              "value": 1.0 if rule_hits else 0.0,
                              "window": "run", "card_id": "num_linter",
                              "card_version": 3})])
        if issues:
            effs.append(Effect("annotate", {"issues": issues[:6]}))
        if rule_hits:
            effs.append(Effect("annotate", {"issues": rule_hits[:6]}))
    # active 拦截（2026-12-26）：命中即 block；payload 带 `repair: True` 供宿主
    # 先做「定向修复 1 轮 → 复验」（qd_agent._deliver_lint_repair），修好就不贴横幅；
    # 修不好才沿用下方横幅。沿用 grounding hold 的"标注不隐藏"教训（2026-12-18）⇒
    # 不吞答案、不改原文。
    if issues or rule_hits:
        lines: List[str] = []
        for it in issues[:3]:
            lines.append(f"- 第{it.get('line')}行「{it.get('label')}」："
                         f"散文 {it.get('prose')} ≠ 表格 {it.get('table')}")
        for it in rule_hits[:3]:
            if it.get("kind") == "future_date":
                lines.append(f"- 第{it.get('line')}行日期 {it.get('date')} 晚于当前数据日"
                             "（疑似超前/编造日期）")
            else:
                lines.append(f"- 第{it.get('line')}行分位/名次未标期间"
                             "（近N日口径不明，跨期间不可比）")
        effs.append(Effect("block", {
            "message": "【交付前校验·拦截】\n" + "\n".join(lines)
                       + "\n以上条目与原文不一致或口径不明，不得直接采信；原文保留供核对。",
            "repair": True,
        }, terminal=True))
    return effs


def register(rt, card) -> None:
    rt.register(card, "pre_deliver", _on_pre_deliver, priority=40)