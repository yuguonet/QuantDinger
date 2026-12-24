# -*- coding: utf-8 -*-
"""外部方法参考（web reference）—— **唯一实现**，三条链路共用。

【三个调用方（检索实现 / 缓存 / 措辞只有这一份）】
  1. 路由降级（`qd_plan.plan_prerun`）：路由 LLM 不可用、落正则/词面兜底 ⇒
     先检索方法参考，再跑 plan（跳过"盲规划"）。
  2. 首轮 plan 判坏（no_pick / lint 作废）⇒ 检索后**带参考重规划**（同一接线处）。
  3. 执行层回炉（`cards/web_ref` 的 on_replan）⇒ 注入 `_replan_hint` 供下一轮规划。

【口径：参考 ≠ 证据】
文本只进**规划输入**（plan task / replan hint），不进 `observation_corpus`，
因此不参与数字溯源；结尾显式禁止引用其中数字——网络数字若被当数据用，
仍会被溯源门拦下（这正是期望行为）。

【开关】`QD_WEB_REF` = off | shadow | active（默认 active，**一处管三路**）
  · off    ：完全关闭（不检索、不注入）
  · shadow ：照常检索并留痕（日志 + 调用方 metric/trace），但**不注入**
              ⇒ 用于对照观测"会注入什么、命中率多少"，不影响线上行为
  · active ：检索 + 注入

【缓存】进程内 TTL（`QD_WEB_REF_TTL`，默认 600s），键=(query,count)。
底层 `web_search` 另有 120s 短缓存；本层加长是为了同一 run 内
「route 降级预检索 + plan 判坏重检索」两次同 query 不重复联网。

【失败】全部 fail-open：搜索异常/无结果 ⇒ text=""，调用方按"无参考"继续。
"""
from __future__ import annotations

import os
import re
import threading
import time
from typing import Dict, Iterable, Optional

from ..log import logger

# 注入型时间戳：`(2026-12-22 14:48:44)` / `（2026-12-22）`。
# 这是主链为「现在/今天」类问题补的机器时间，对搜索只有噪音；「12月15日」这类
# 用户语义日期不在括号里，不会被误删。
_ISO_TS = re.compile(
    r"[（(]\s*\d{4}-\d{1,2}-\d{1,2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\s*[)）]")

# 内部判据代码 → 人话（直接塞进搜索词只会稀释语义）
_REASON_TEXT = {
    "no_pick": "缺少数据工具 需要方法建议",
    "lint_void": "工具选择被判失效",
    "route_degraded": "问题类型不确定",
    "call_error": "规划失败",
    "fallback_error": "规划失败",
}


def humanize_reason(reason: str) -> str:
    """把内部判据代码翻成检索友好的短句；未登记的原样返回。"""
    r = str(reason or "").strip()
    return _REASON_TEXT.get(r, r)

_DEFAULT_COUNT = 3
_DEFAULT_MAX_CHARS = 700
_DEFAULT_TTL = 600.0
_CACHE_MAX = 64

_CACHE: Dict[str, tuple] = {}
_LOCK = threading.Lock()


# ── 开关 ──────────────────────────────────────────────────────────────
def mode() -> str:
    """当前模式：off / shadow / active（未设置/非法值回落 **active**）。

    【为什么默认 active（2026-12-22 用户裁定转正）】shadow 期已观测到三路都能
    正常触发（回炉 2~3 条命中、版本2 no_pick 预检索命中），参考带「非证据」声明
    且不进 observation_corpus，风险可控 ⇒ 默认注入。要回退观测口径：
    `QD_WEB_REF=shadow`（只检索不注入）或 `=off`（全关）。

    注意与 `cards/web_ref/card.yaml` 的 `switch.default` 保持同值——两处不一致会
    出现「卡片 active、服务路径不注入」的错位。
    """
    raw = (os.getenv("QD_WEB_REF") or "").strip().lower()
    return raw if raw in ("off", "shadow", "active") else "active"


def enabled() -> bool:
    return mode() != "off"


def active() -> bool:
    """是否**注入**（shadow 只检索不注入）。"""
    return mode() == "active"


# ── 参数旋钮 ──────────────────────────────────────────────────────────
def _env_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    try:
        return max(1, int(raw)) if raw else default
    except ValueError:
        return default


def count() -> int:
    return _env_int("QD_WEBREF_COUNT", _DEFAULT_COUNT)


def max_chars() -> int:
    return _env_int("QD_WEBREF_MAX_CHARS", _DEFAULT_MAX_CHARS)


def _ttl() -> float:
    raw = (os.getenv("QD_WEB_REF_TTL") or "").strip()
    try:
        return float(raw) if raw else _DEFAULT_TTL
    except ValueError:
        return _DEFAULT_TTL


# ── query 拼装 ────────────────────────────────────────────────────────
def build_query(base: str, reason_bits: Optional[Iterable[str]] = None) -> str:
    """`用户原问 + 方法/步骤 + 失败原因关键词` —— 让搜索落到"怎么做/怎么排查"。

    清洗两处噪音（2026-12-22，实测污染：`…我现在(2026-12-22 14:48:44)该割肉…`、
    `… 方法 步骤 no_pick 适用…`）：
      ① 剥掉注入型括号时间戳；② 内部判据代码翻成人话。
    只做截断与拼接，不改写用户语义；空 base 返回空串（调用方据此跳过检索）。
    """
    b = _ISO_TS.sub("", str(base or "")).strip()
    if not b:
        return ""
    bits = [humanize_reason(x) for x in (reason_bits or ()) if str(x).strip()]
    tail = (" " + " ".join(bits[:3])) if bits else ""
    # 统一预算（2026-12-23）：base 不再单独截 160（会把长句/英文切半），改由
    # **整条 query** 收口 200 字符——调用方传完整文本，长度只在这一个出口决定。
    return (b + " 方法 步骤" + tail).strip()[:200]


# ── 结果格式化（唯一措辞） ────────────────────────────────────────────
def format_text(res: Dict, *, limit: Optional[int] = None,
                n: Optional[int] = None) -> str:
    """把 `web_search` 结果压成可注入参考块；无有效内容返回空串。"""
    if not isinstance(res, dict) or not res.get("success"):
        return ""
    limit = int(limit or max_chars())
    n = int(n or count())
    parts = []
    summ = str(res.get("ai_summary") or "").strip()
    if summ:
        parts.append("摘要：" + summ[:280])
    for r in (res.get("results") or [])[:n]:
        title = str(r.get("title") or "").strip()
        snip = str(r.get("snippet") or "").strip()
        if not (title or snip):
            continue
        parts.append(("- %s：%s" % (title[:60], snip[:180])).rstrip("："))
    if not parts:
        return ""
    body = "\n".join(parts)[:limit]
    return ("【回炉外部参考·非证据】\n" + body +
            "\n（以上来自网络，仅供调整思路与方法；不得把其中任何数字当本轮数据引用。）")


# ── 检索 + 缓存 ───────────────────────────────────────────────────────
def _cache_get(key: str) -> Optional[Dict]:
    with _LOCK:
        item = _CACHE.get(key)
    if not item:
        return None
    ts, data = item
    if time.time() - ts > _ttl():
        with _LOCK:
            _CACHE.pop(key, None)
        return None
    return data


def _cache_set(key: str, data: Dict) -> None:
    with _LOCK:
        if len(_CACHE) >= _CACHE_MAX:
            # 简单淘汰：丢最早插入的一项（本模块只在回炉/降级时用，量小）
            try:
                _CACHE.pop(next(iter(_CACHE)))
            except Exception:
                pass
        _CACHE[key] = (time.time(), data)


def fetch_reference(query: str, *, n: Optional[int] = None,
                    limit: Optional[int] = None) -> Dict:
    """检索并返回 `{ok, text, hits, provider, query}`；任何失败都返回空 text。

    `text` 已含「非证据」声明与数字禁用口径，调用方可直接拼进规划输入。
    """
    q = str(query or "").strip()
    out = {"ok": False, "text": "", "hits": 0, "provider": "", "query": q[:120]}
    if not q:
        return out
    nn = int(n or count())
    key = "%s|%d" % (q, nn)
    cached = _cache_get(key)
    if cached is not None:
        return cached
    try:
        from ..tools.web_search_tools import web_search
        res = web_search(q, count=nn, freshness="")
        text = format_text(res, limit=limit, n=nn)
        out = {
            "ok": bool(text),
            "text": text,
            "hits": len((res or {}).get("results") or []),
            "provider": str((res or {}).get("provider") or ""),
            "query": q[:120],
        }
        logger.info("[web_ref] 检索 %s 条（provider=%s）q=%s",
                    out["hits"], out["provider"] or "-", q[:60])
    except Exception as e:  # noqa: BLE001 —— 提智旁支，绝不阻断主链
        logger.warning("[web_ref] 检索失败(fail-open): %s: %s", type(e).__name__, e)
    _cache_set(key, out)
    return out