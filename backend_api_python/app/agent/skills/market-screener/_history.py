# -*- coding: utf-8 -*-
"""Phase 1 历史池：skill 目录内自包含的按日分片存储（JSON / Parquet）。

设计与口径：
  · 粒度 = 日 × 股 × 板块（同一票多板块各自一行），与 _leader.classify 产出一致；
  · 按日一个文件 history_YYYY-MM-DD.{parquet|json}，重跑当日原子覆盖，幂等；
  · 格式走 QD_SCR_HISTORY_FORMAT（parquet 默认 / json），目录走 QD_SCR_HISTORY_DIR，
    缺省落在 skill 目录 data/history/；
  · 近 N 日回溯按自然日窗口枚举文件，缺日跳过并在 missing 标注，不伪造当日无票；
  · 格式不支持 / pyarrow 缺失 / 日期非法一律 fail-fast，不静默降级到另一格式。

本模块是历史池唯一读写口：_leader.persist 写、_pools.load_history 读，
不再依赖 PG 表、迁移 SQL 或 data_sources 层写库句柄。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from app.utils.logger import get_logger

logger = get_logger(__name__)

_FIELDS = (
    "trade_date", "stock_code", "stock_name", "board_name", "board_type",
    "pool_flags", "pool_count", "role", "leader_rank", "follower_count",
    "continuous_zt_days", "zt_time", "seal_amount", "open_count",
    "turnover_rate", "ma10", "ma20", "is_selected",
)

_STR_FIELDS = frozenset(("trade_date", "stock_code", "stock_name", "board_name",
                         "board_type", "pool_flags", "role", "zt_time"))
_INT_FIELDS = frozenset(("pool_count", "leader_rank", "follower_count",
                         "continuous_zt_days", "open_count"))
_FLOAT_FIELDS = frozenset(("seal_amount", "turnover_rate", "ma10", "ma20"))

_DEFAULT_DIR = Path(__file__).resolve().parent / "data" / "history"


def _format() -> str:
    fmt = (os.getenv("QD_SCR_HISTORY_FORMAT", "parquet") or "").strip().lower()
    if fmt not in ("parquet", "json"):
        raise ValueError(f"QD_SCR_HISTORY_FORMAT 仅支持 parquet/json，收到 {fmt!r}")
    return fmt


def _dir() -> Path:
    raw = (os.getenv("QD_SCR_HISTORY_DIR", "") or "").strip()
    return Path(raw) if raw else _DEFAULT_DIR


def _check_day(day: Any) -> str:
    s = str(day or "")[:10]
    try:
        datetime.strptime(s, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"历史池日期须 YYYY-MM-DD，收到 {day!r}") from None
    return s


def _path(day: Any) -> Path:
    return _dir() / f"history_{_check_day(day)}.{'parquet' if _format() == 'parquet' else 'json'}"


def _normalize(row: Dict[str, Any]) -> Dict[str, Any]:
    """统一字段类型：Parquet schema 跨批次稳定，避免 str/float 混列。"""
    out: Dict[str, Any] = {}
    for f in _FIELDS:
        v = row.get(f)
        if f in _STR_FIELDS:
            out[f] = "" if v is None else str(v)
        elif f in _INT_FIELDS:
            try:
                out[f] = int(v or 0)
            except (TypeError, ValueError):
                out[f] = 0
        elif f in _FLOAT_FIELDS:
            try:
                out[f] = float(v or 0)
            except (TypeError, ValueError):
                out[f] = 0.0
        else:
            out[f] = bool(v)
    return out


def _read_file(path: Path, fmt: str) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    if fmt == "json":
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        return [_normalize(r) for r in data]
    try:
        import pyarrow.parquet as pq
    except ImportError as e:
        raise RuntimeError("QD_SCR_HISTORY_FORMAT=parquet 但 pyarrow 不可用") from e
    return [_normalize(r) for r in pq.read_table(path).to_pylist()]


def _write_file(path: Path, rows: List[Dict[str, Any]], fmt: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if fmt == "json":
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False)
    else:
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as e:
            raise RuntimeError("QD_SCR_HISTORY_FORMAT=parquet 但 pyarrow 不可用") from e
        pq.write_table(pa.Table.from_pylist(rows), tmp)
    os.replace(tmp, path)


def save(rows: List[Dict[str, Any]], day: Any, *, replace: bool = True) -> int:
    """写入某日历史池，返回当日最终行数。

    replace=True 直接覆盖该日；replace=False 按 (stock_code, board_type, board_name)
    合并——同键新行覆盖旧行，其余保留。board_type 入键，避免行业/概念同名板块互覆盖。
    """
    d = _check_day(day)
    if not rows:
        return 0
    fmt = _format()
    path = _path(d)
    new = [_normalize(dict(r, trade_date=d)) for r in rows]
    if not replace:
        old = _read_file(path, fmt)
        merged: Dict[tuple, Dict[str, Any]] = {
            (r["stock_code"], r["board_type"], r["board_name"]): r for r in old
        }
        for r in new:
            merged[(r["stock_code"], r["board_type"], r["board_name"])] = r
        new = [merged[k] for k in sorted(merged)]
    new.sort(key=lambda r: (r["stock_code"], r["board_type"], r["board_name"]))
    _write_file(path, new, fmt)
    return len(new)


def read(days: int = 5, end_day: Optional[str] = None,
         codes: Optional[Iterable[str]] = None,
         selected_only: bool = False,
         trade_days: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """近 N 个交易日历史池快照，**不含 end_day 当天**（历史池定义即「不含当天的历史」）。

    trade_days: 调用方用交易日历生成的显式日期列表；提供时按此枚举，
                否则退化为自然日窗口（兼容旧调用方，但跨周末会少读交易日）。

    Returns: {rows, caliber, as_of, missing}；缺日仅记 missing，不抛错。
    """
    end = _check_day(end_day) if end_day else datetime.now().strftime("%Y-%m-%d")
    e = datetime.strptime(end, "%Y-%m-%d")
    if trade_days is not None:
        dates = [_check_day(d) for d in trade_days]
    else:
        start = (e - timedelta(days=int(days))).strftime("%Y-%m-%d")
        dates = [(e - timedelta(days=i)).strftime("%Y-%m-%d")
                 for i in range(1, int(days) + 1) if
                 (e - timedelta(days=i)).strftime("%Y-%m-%d") >= start]
    fmt = _format()
    wanted: Optional[Set[str]] = None
    if codes is not None:
        wanted = {str(c).strip().split(".")[0] for c in codes if str(c).strip()}
        if not wanted:
            return {"rows": [], "caliber": f"local:{fmt}", "as_of": end, "missing": []}

    rows: List[Dict[str, Any]] = []
    missing: List[Dict[str, str]] = []
    for d in dates:
        path = _path(d)
        if not path.exists():
            missing.append({"code": d, "reason": "无历史池文件"})
            continue
        try:
            part = _read_file(path, fmt)
        except Exception as exc:
            missing.append({"code": d, "reason": f"{type(exc).__name__}: {exc}"})
            continue
        for r in part:
            if wanted is not None and r["stock_code"] not in wanted:
                continue
            if selected_only and not r["is_selected"]:
                continue
            rows.append(r)
    return {"rows": rows, "caliber": f"local:{fmt}", "as_of": end, "missing": missing}


def recent_codes(days: int = 5, end_day: Optional[str] = None,
                 trade_days: Optional[Iterable[str]] = None) -> List[str]:
    """近 N 个交易日历史池入选代码（去重排序），供 f 池使用。"""
    out = read(days=days, end_day=end_day, selected_only=True, trade_days=trade_days)
    return sorted({r["stock_code"] for r in out["rows"] if r["stock_code"]})
