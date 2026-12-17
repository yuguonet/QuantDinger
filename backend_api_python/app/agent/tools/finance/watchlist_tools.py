# -*- coding: utf-8 -*-
"""Watchlist tools — 用户自选股的增加、删除、读取（写入域固定为 AGENT 分组）。

一个接口三个语义：mode=read 读 / mode=add 增 / mode=remove 删。
全部转调 `app.watchlist.entries`，工具层不重复实现校验与 SQL。
注意（2026-10-29 用户裁定）：`routes/market.py` 的 `/watchlist/add|remove` 已回滚为
原实现，**不再**与这里共用出口。两套实现并存是已知状态，差异见
`app/watchlist/entries.py` 模块 docstring 的「同类写点」小节。
"""
from __future__ import annotations
from typing import Union, Literal
from .._provider import ToolResult

from typing import Any, Dict, List

from ...log import logger


def _entries():
    from app.watchlist import entries
    return entries


def _clean_group(group_name: str):
    g = (group_name or "").strip()
    return g or None


def _merge_labels(rows: List[Dict[str, Any]], group_name, user_id: int) -> List[Dict[str, Any]]:
    from app.watchlist import api as wl_api

    labels = wl_api.get_labels(user_id, group_name=group_name, with_overlay=False) or []
    by_key = {(x.get("market"), x.get("symbol")): x for x in labels}
    out: List[Dict[str, Any]] = []
    for r in rows:
        lab = by_key.get((r.get("market"), r.get("symbol"))) or {}
        merged = {**r, "label": lab or None}
        out.append(merged)
    return out


def _split_symbols(raw: str) -> List[str]:
    """把 "600519,000001" 拆成去重后的代码列表（英文/中文逗号均可，顺序保留）。"""
    entries = _entries()
    out: List[str] = []
    for chunk in (raw or "").replace("，", ",").split(","):
        code = entries.normalize_symbol(chunk)
        if code and code not in out:
            out.append(code)
    return out


# tushare 名: watch_list
def watchlist(mode: Literal["read", "add", "remove"] = "read",
              symbols: str = "", name: str = "",
              group_name: str = "AGENT",
              market: Literal["CNStock", "USStock", "Crypto", "Forex", "Futures"] = "CNStock",
              with_labels: bool = False,
              user_id: int = 1) -> Union[Dict[str, Any], ToolResult]:
    """自选股三合一：mode=read 读取 / mode=add 增加 / mode=remove 删除。

    read 模式返回全部自选（可按分组过滤，可附带系统标签）；
    add / remove 模式支持多只逗号分隔（中文逗号同样识别），重复代码自动去重。

    Args:
        mode: read（默认）| add | remove
        symbols: add/remove 时必填，多只逗号分隔如 "600519,000001"；read 时可空
        name: 股票名称（add 时可选，空则从库内解析）；多只时统一用
        group_name: 分组名，默认 AGENT（agent 独占写入分组）
        market: 市场，默认 CNStock；**仅 add/remove 生效**（read 按 group 过滤、返回全组，
                不按 market 过滤——避免默认 CNStock 把其余市场静默过滤掉）
        with_labels: read 模式 True 时附带每只的系统标签（等级/来源/评分/有效期）
        user_id: 用户 ID（单用户部署，默认 1）
    """
    ents = _entries()

    # ── read ──
    if mode == "read":
        try:
            group = _clean_group(group_name)
            rows = ents.list_entries(user_id, group)
            groups = sorted({r.get("group_name") for r in rows if r.get("group_name")})
            items = _merge_labels(rows, group, user_id) if with_labels and rows else rows
            return {"count": len(items), "groups": groups, "items": items, "source": "qd_watchlist"}
        except Exception as e:
            logger.warning("watchlist read failed: %s", e)
            return ToolResult(success=False, error=str(e))

    # ── add / remove 共享前置 ──
    codes = _split_symbols(symbols)
    if not codes:
        return ToolResult(success=False, error="symbols 不能为空（add/remove 模式必填）",
                          metadata={"retriable": False})

    group = ents.AGENT_GROUP
    if group_name:
        try:
            group = ents.validate_group(group_name)
        except ents.EntryError as ee:
            return ToolResult(success=False, error=ee.message, metadata={"retriable": False})

    # ── add ──
    if mode == "add":
        results: List[Dict[str, Any]] = []
        total_added = 0
        for code in codes:
            try:
                stock_name = name
                if not stock_name and market == "CNStock":
                    try:
                        from app.utils.basicinfo_db import get_stock_basic_db
                        info = get_stock_basic_db().get_stock(code)
                        if info:
                            stock_name = info.get("name") or code
                    except Exception:
                        pass
                stock_name = stock_name or code

                from app.utils.db import get_db_connection
                with get_db_connection() as db:
                    cur = db.cursor()
                    cur.execute(
                        """INSERT INTO qd_watchlist
                           (user_id, market, symbol, name, group_name, created_at, updated_at)
                           VALUES (%s, %s, %s, %s, %s, NOW(), NOW())
                           ON CONFLICT(user_id, market, symbol, group_name) DO UPDATE SET
                               name = excluded.name, updated_at = NOW()""",
                        (user_id, market, code, stock_name, group)
                    )
                    db.commit()
                    cur.close()
                try:
                    from app.watchlist import enqueue_ensure
                    enqueue_ensure([(market, code)])
                except Exception as le:
                    logger.warning("watchlist add label enqueue failed %s: %s", code, le)
                results.append({"ok": True, "symbol": code, "name": stock_name})
                total_added += 1
            except Exception as e:
                logger.warning("watchlist add failed %s: %s", code, e)
                results.append({"ok": False, "symbol": code, "error": str(e)})
        return {"added": total_added, "results": results, "source": "qd_watchlist"}

    # ── remove ──
    if mode == "remove":
        results: List[Dict[str, Any]] = []
        total_removed = 0
        total_cleaned = 0
        for code in codes:
            try:
                res = ents.remove_entry(symbol=code, market=market,
                                        group_name=group, user_id=user_id)
            except ents.EntryError as ee:
                results.append({"ok": False, "symbol": code, "error": ee.message,
                                "code": ee.code})
                continue
            except Exception as e:
                logger.warning("watchlist remove failed %s: %s", code, e)
                results.append({"ok": False, "symbol": code, "error": str(e)})
                continue
            removed = res.get("deleted", 0)
            cleaned = res.get("labels_cleaned", 0)
            total_removed += removed
            total_cleaned += cleaned
            results.append({"ok": True, "symbol": res.get("symbol"),
                            "removed": removed, "labels_cleaned": cleaned})
        return {"removed": total_removed, "labels_cleaned": total_cleaned,
                "results": results, "source": "qd_watchlist"}

    return ToolResult(success=False, error=f"mode 无效: {mode!r}，可选 read|add|remove",
                      metadata={"retriable": False})
