# -*- coding: utf-8 -*-
"""eltdx → mootdx 遗留接口适配层（财务 / F10 / 除权除息 / 指数 1m）。

定位：只服务 `market_cn/finance.py`、`market_cn/tape.py`、
`data_sources/cn_stock_ext.py` 三处历史直连调用，把 eltdx 的返回形状还原成
mootdx(tdxpy) 的字段名与字段单位，上层契约零变化。

关键设计点:
  1. 财务字段按 TDX 0x0010 的 136 字节协议布局解 eltdx `finance_info_raw`，
     字段顺序与 `tdxpy.parser.std.get_finance_info` 完全一致（35 字段全覆盖，
     不依赖 eltdx 自己的字段命名，避免漏字段 ⇒ 禁止降智）。
  2. 单位规则照搬 tdxpy：股本/资产/利润类 ×10000（原始万股→股），
     province/industry/updated_date/ipo_date/gudongrenshu/职工股/保留字段原样。
     这是**既有口径**，finance.py 文档与 tape.py 换手率虽有不一致，本层不改。
  3. 除权除息按 `pytdx.parser.get_xdxr_info` 的 category 分支映射 c1..c4：
     category=1 → fenhong/peigujia/songzhuangu/peigu；11/12 → suogu；
     13/14 → xingquanjia/fenshu；其余 → panqian/qianzong/panhou/houzong。
     eltdx 的 `c*_value` 已按类别解码且数量类为股，直接映射不再二次换算。
  4. 指数 1m 的 volume 沿用 TDX 原值 `volume_wire_value`（该字段对指数是
     成交额/100 的错位值，与指数 5m 同病）。旧 mootdx `index_bars(frequency=7)`
     返回的就是此值，本层照搬，不在迁移中改口径。
  5. 连接复用 `app.utils.eltdx_common.new_client()` 短连接，无单例、无保活线程。

易错点:
  - 个股代码用 `stock_code()` 补 sh/sz；指数用 `index_code()`，裸 000001 会落深市。
  - `company_info.content` 返回的是**已解码 str**（mootdx 返回 gbk bytes），
    finance.py 已有双形态兼容，本层原样透传 str。
  - `finance_batch` 的单码入参传 list，返回 `records`；缺失代码按 on_missing='raise'
    抛错，由调用方信封捕获。
"""
from __future__ import annotations

import struct
from typing import Any, Dict, List, Optional

from app.utils.eltdx_common import index_code, new_client, stock_code

_FINANCE_STRUCT = struct.Struct("<fHHIIffffffffffffffffffffffffffffff")
_FINANCE_FIELDS = (
    "liutongguben", "province", "industry", "updated_date", "ipo_date",
    "zongguben", "guojiagu", "faqirenfarengu", "farengu", "bgu", "hgu",
    "zhigonggu", "zongzichan", "liudongzichan", "gudingzichan",
    "wuxingzichan", "gudongrenshu", "liudongfuzhai", "changqifuzhai",
    "zibengongjijin", "jingzichan", "zhuyingshouru", "zhuyinglirun",
    "yingshouzhangkuan", "yingyelirun", "touzishouyu", "jingyingxianjinliu",
    "zongxianjinliu", "cunhuo", "lirunzonghe", "shuihoulirun", "jinglirun",
    "weifenpeilirun", "meigujingzichan", "baoliu2",
)
_FINANCE_PASSTHROUGH = {
    "province", "industry", "updated_date", "ipo_date", "gudongrenshu",
    "zhigonggu", "meigujingzichan", "baoliu2",
}
_SHARES_SCALE = 10000


def _decode_finance(raw_hex: str) -> Dict[str, Any]:
    """按 tdxpy 布局解 136 字节财务报文 → mootdx 同名字段同单位 dict。"""
    raw = bytes.fromhex(str(raw_hex or ""))
    if len(raw) < _FINANCE_STRUCT.size:
        return {}
    vals = _FINANCE_STRUCT.unpack_from(raw, 0)
    out: Dict[str, Any] = {}
    for name, val in zip(_FINANCE_FIELDS, vals):
        out[name] = val if name in _FINANCE_PASSTHROUGH else val * _SHARES_SCALE
    return out


def finance_like(code: str) -> Dict[str, Any]:
    """等价于 mootdx `client.get_finance_info(market, code)` 的 dict。"""
    from eltdx import to_jsonable

    full, symbol = stock_code(code)
    with new_client() as cli:
        page = to_jsonable(cli.corporate.finance_batch(
            [full], include_raw=True, on_missing="skip"))
    records = (page or {}).get("records") or []
    if not records:
        return {}
    rec = records[0]
    out = _decode_finance(rec.get("finance_info_raw", ""))
    if not out:
        return {}
    out["market"] = 1 if full.startswith("sh") else 0
    out["code"] = symbol
    return out


def company_categories_like(code: str) -> List[Dict[str, Any]]:
    """等价于 mootdx `client.get_company_info_category(market, code)`。"""
    from eltdx import to_jsonable

    full, symbol = stock_code(code)
    with new_client() as cli:
        rows = to_jsonable(cli.company_info.category(symbol, full[:2]))
    out = []
    for r in rows or []:
        out.append({
            "name": str(r.get("name") or ""),
            "filename": str(r.get("filename") or ""),
            "start": int(r.get("start") or 0),
            "length": int(r.get("length") or 0),
        })
    return out


def company_content_like(code: str, filename: str, start: int,
                         length: int) -> Any:
    """等价于 mootdx `client.get_company_info_content(...)`；eltdx 返回已解码 str。"""
    from eltdx import to_jsonable

    full, symbol = stock_code(code)
    with new_client() as cli:
        return to_jsonable(cli.company_info.content(
            symbol, full[:2], filename, int(start), int(length)))


def _xdxr_row(rec: Dict[str, Any]) -> Dict[str, Any]:
    category = int(rec.get("category_raw") or 0)
    c1 = rec.get("c1_value")
    c2 = rec.get("c2_value")
    c3 = rec.get("c3_value")
    c4 = rec.get("c4_value")
    row: Dict[str, Any] = {
        "category": category,
        "name": str(rec.get("category_name") or category),
        "fenhong": None, "peigujia": None, "songzhuangu": None,
        "peigu": None, "suogu": None,
        "xingquanjia": None, "fenshu": None,
        "panqianliutong": None, "panhouliutong": None,
        "qianzongguben": None, "houzongguben": None,
    }
    date = str(rec.get("date") or "")
    parts = date.split("-")
    if len(parts) == 3:
        try:
            row["year"], row["month"], row["day"] = (int(x) for x in parts)
        except ValueError:
            pass
    row["date"] = date
    if category == 1:
        row["fenhong"], row["peigujia"] = c1, c2
        row["songzhuangu"], row["peigu"] = c3, c4
    elif category in (11, 12):
        row["suogu"] = rec.get("c3_float")
    elif category in (13, 14):
        row["xingquanjia"] = rec.get("c1_float")
        row["fenshu"] = rec.get("c3_float")
    else:
        row["panqianliutong"] = c1
        row["qianzongguben"] = c2
        row["panhouliutong"] = c3
        row["houzongguben"] = c4
    return row


def xdxr_like(code: str) -> List[Dict[str, Any]]:
    """等价于 mootdx `client.get_xdxr_info(market, code)` 的 list。"""
    from eltdx import to_jsonable

    full, _ = stock_code(code)
    with new_client() as cli:
        page = to_jsonable(cli.corporate.capital_changes(full, include_raw=True))
    records = (page or {}).get("records") or []
    return [_xdxr_row(r) for r in records]


def index_minute_bars(code: str, limit: int) -> List[Dict[str, Any]]:
    """等价于 mootdx `index_bars(symbol, frequency=7, start=0, offset=limit)`。"""
    from eltdx import to_jsonable

    full = index_code(code)
    with new_client() as cli:
        page = to_jsonable(cli.bars.get(
            full, period="1m", count=max(1, int(limit)), bar_time="start"))
    out = []
    for b in (page or {}).get("bars") or []:
        t = str(b.get("time") or "")[:19].replace("T", " ")
        if not t:
            continue
        out.append({
            "time": t,
            "open": float(b.get("open") or 0),
            "high": float(b.get("high") or 0),
            "low": float(b.get("low") or 0),
            "close": float(b.get("close") or 0),
            "volume": float(b.get("volume_wire_value") or 0),
        })
    return out
