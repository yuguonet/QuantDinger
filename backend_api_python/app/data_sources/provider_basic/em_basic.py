# -*- coding: utf-8 -*-
"""provider_basic / em_basic —— 基本面族东财数据源（stock_tags：行业/股本）。

【为什么在 data_sources 而不是 basicinfo_db 直连】
  东财 CDN 对 urllib/requests 的 JA3 指纹直接掐连接（RST），裸 requests 拿不到
  任何一页；本层统一走 `em_http.em_get`（curl_cffi edge101 指纹 + 退避重试），
  2026-12-23 实测 CORETHEME / push2 clist 可达。

【两个上游】
  1. datacenter RPT_F10_CORETHEME_BOARDTYPE，三分区（一次全量分页，客户端分区）：
     - BOARD_TYPE="行业" → 申万行业（含 L2/L3，名称带 Ⅱ/Ⅲ；L1 过滤是
       域知识，在落库侧做，不进数据源层）
     - BOARD_TYPE="板块" → 地域板块（"广东板块"）→ province（剥「板块」后缀）
     - BOARD_TYPE=None → 概念标签（噪声过滤在落库侧做）
     ⚠ filter 只接受单值相等（AND/OR/is null 报 9501 实测），概念无过滤
       可用，故走全量拉取后客户端分区）。
  2. 腾讯行情 qt.gtimg.cn（批量报价，push2 出口被封时的替代通道）：
     - parts[3]  = 最新价（元）；parts[44] = 总市值（亿）；parts[45] = 流通市值（亿）
     - total_shares = parts[44]×1e8 / 价格；circ_shares = parts[45]×1e8 / 价格

【概念说明】2026-12-23 探测：akshare 概念实现全不通（push2 封、同花顺
  成分接口 code_map 缺失、富途缺板块名），唯一能实际填概念的是 CORETHEME
  概念分区（datacenter em_get 通道，冒烟实测 5668 只命中）。

【信封】{"rows": [{code, industry, concepts, province, total_shares, circ_shares}]}
"""
from __future__ import annotations

import json
import time
import urllib.parse
from typing import Any, Dict, List

from app.data_sources.em_http import em_get
from app.utils.logger import get_logger

logger = get_logger(__name__)

_DC_API = "https://datacenter-web.eastmoney.com/api/data/v1/get"

_PAGE_SLEEP = 0.3          # 翻页间歇（东财限频：连发触发 RST 突发窗）
_CIRC_RATIO_MIN = 0.02     # 流通/总 比例下限（低于即市值口径异常，丢弃）
_CIRC_RATIO_MAX = 1.0      # 流通/总 比例上限（恒成立，恒校验）


def _num(v) -> float:
    if v is None or v == "" or v == "-":
        return 0.0
    try:
        f = float(v)
        return f if f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def _pages(report: str, columns: str, page_size: int = 500,
           extra_filter: str = "") -> List[Dict[str, Any]]:
    """datacenter 报表分页全量拉取（pageSize=500，页间歇防限频）。

    extra_filter: 追加的 filter 参数（如 &filter=(BOARD_TYPE="行业")），
    须自带 & 前缀；服务端只接受单值相等（AND/OR 报 9501 实测）。

    首页失败抛 RuntimeError；中途失败 → 已取到的页保留（fail-open 语义
    由上层按行数判断完整性掌握）。
    """
    url_tpl = (_DC_API + "?sortColumns=SECURITY_CODE&sortTypes=1"
               "&pageSize={ps}&pageNumber={pn}&reportName={rep}"
               "&columns={cols}" + extra_filter)
    all_items: List[Dict[str, Any]] = []
    page = 1
    while True:
        url = url_tpl.format(ps=page_size, pn=page, rep=report, cols=columns)
        txt = em_get(url, timeout=20, retries=2)
        if not txt:
            if page == 1:
                raise RuntimeError("datacenter 首页失败(%s)" % report)
            logger.warning("[em_basic] %s 第 %d 页失败，保留已取 %d 行",
                           report, page, len(all_items))
            break
        try:
            data = json.loads(txt).get("result") or {}
        except Exception as e:
            logger.warning("[em_basic] %s 第 %d 页解析失败: %s", report, page, e)
            break
        items = data.get("data") or []
        if not items:
            break
        all_items.extend(items)
        total = int(data.get("count") or 0)
        if total and len(all_items) >= total:
            break
        if page % 20 == 0:
            logger.info("[em_basic] %s %d/%d 行...", report, len(all_items), total or -1)
        page += 1
        time.sleep(_PAGE_SLEEP)
    return all_items


def _fetch_boardtype(btype: str) -> Dict[str, List[str]]:
    """CORETHEME（filter=BOARD_TYPE 值）→ {code: [板块名...]}（未过滤原始名）。

    filter 只接受单值相等（AND/OR/is null 报 9501 实测），行业/板块
    两次过滤查询而非全量 111k 行拉取（省 ~6 倍传输）。
    """
    items = _pages("RPT_F10_CORETHEME_BOARDTYPE",
                   "SECURITY_CODE,BOARD_NAME,BOARD_TYPE",
                   extra_filter='&filter=(BOARD_TYPE="%s")' % btype)
    buckets: Dict[str, List[str]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        code = str(item.get("SECURITY_CODE") or "").zfill(6)
        name = str(item.get("BOARD_NAME") or "").strip()
        if code and len(code) == 6 and code.isdigit() and name:
            buckets.setdefault(code, []).append(name)
    logger.info("[em_basic] CORETHEME %s: %d 只", btype, len(buckets))
    return buckets


def _fetch_tags_boards() -> tuple:
    """CORETHEME 行业 + 概念 + 板块（省份）三分区。

    - 行业：申万（含 L2/L3，名称带 Ⅱ/Ⅲ；L1 过滤是域知识，在落库侧做）
    - 概念：BOARD_TYPE=None 的属性/概念标签（噪声过滤在落库侧做）
    - 板块：地域板块（"广东板块"）→ province（剥「板块」后缀）

    ⚠ 概念数据源说明（2026-12-23 探测结论）：akshare 的概念实现全不通
    （东财 push2 被出口封、同花顺成分接口内部 code_map 缺失、富途缺板块
    名），唯一能实际填概念的是 CORETHEME 概念分区（datacenter em_get
    通道，冒烟实测 5668 只命中）。

    Returns: (industry_map, concepts_map, province_map) —— key: code, value: [名...]
    """
    industry = _fetch_boardtype("行业")
    concepts = _fetch_boardtype_notype()
    province: Dict[str, List[str]] = {}
    for code, names in _fetch_boardtype("板块").items():
        province[code] = [n[:-2] if n.endswith("板块") else n for n in names]
    return industry, concepts, province


def _fetch_boardtype_notype() -> Dict[str, List[str]]:
    """CORETHEME 全列 → BOARD_TYPE 未命中行业/板块的记录 = 概念标签。

    filter 语法不支持 is null（9501 实测），拉全列后客户端排除两已知类型。
    全量 ~111k 行中概念占 ~91k，仍比分三次过滤查询省。
    """
    items = _pages("RPT_F10_CORETHEME_BOARDTYPE",
                   "SECURITY_CODE,BOARD_NAME,BOARD_TYPE")
    buckets: Dict[str, List[str]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        btype = item.get("BOARD_TYPE")
        if btype in ("行业", "板块"):
            continue
        code = str(item.get("SECURITY_CODE") or "").zfill(6)
        name = str(item.get("BOARD_NAME") or "").strip()
        if code and len(code) == 6 and code.isdigit() and name:
            buckets.setdefault(code, []).append(name)
    logger.info("[em_basic] CORETHEME 概念: %d 只", len(buckets))
    return buckets


def _fetch_shares(codes: List[str]) -> Dict[str, Dict[str, float]]:
    """腾讯行情批量报价 → {code: {total_shares, circ_shares}}（市值/价格反推）。

    腾讯 qt.gtimg.cn 不做指纹拦截（push2 被封时的替代通道）：
      parts[3]  = 最新价（元）
      parts[44] = 流通市值（亿元）
      parts[45] = 总市值（亿元）  ← 实测恒有 parts[45] ≥ parts[44]
                                   （中石油 23390 ≥ 20693 验证）
      总股本 = parts[45]×1e8 / 价格；流通股本 = parts[44]×1e8 / 价格
    ⚠ URL 需要 sh/sz/bj 小写前缀（裸码无数据），经 normalizer 加前缀。

    自洽校验：流通/总比例须落在 [0.02, 1.0]（真实 A 股流通占比恒在此区间；
    越界即字段语义漂移，该股丢弃，防写坏数据 —— 宁可不同步，不可写坏）。
    """
    import requests
    from app.data_sources.normalizer import add_market_prefix

    out: Dict[str, Dict[str, float]] = {}
    batch_size = 700            # 腾讯单请求 URL 长度上限经验值
    for i in range(0, len(codes), batch_size):
        chunk = codes[i:i + batch_size]
        # 腾讯行情要 sh/sz/bj 前缀；parts[2] 即裸码，直接映射即可
        prefixed = []
        for c in chunk:
            prefixed.append(add_market_prefix(c).lower())   # 腾讯要小写前缀
        url = "https://qt.gtimg.cn/q=" + ",".join(prefixed)
        try:
            r = requests.get(url, timeout=15)
            r.encoding = "gbk"
            text = (r.text or "").strip()
        except Exception as e:
            logger.warning("[em_basic] 腾讯行情第 %d 批失败: %s", i // batch_size + 1, e)
            continue
        for seg in text.split(";"):
            if '="' not in seg:
                continue
            try:
                parts = seg[seg.index('="') + 2:seg.rindex('"')].split("~")
                if len(parts) < 46:
                    continue
                code = str(parts[2] or "").zfill(6)
                if not code or len(code) != 6 or not code.isdigit():
                    continue
                price = _num(parts[3])
                mcap_circ = _num(parts[44]) * 1e8    # 流通市值（亿 → 元）
                mcap_total = _num(parts[45]) * 1e8   # 总市值（亿 → 元）
                if price <= 0 or mcap_total <= 0 or mcap_circ <= 0:
                    continue
                total = mcap_total / price
                circ = mcap_circ / price
                ratio = circ / total
                if not (_CIRC_RATIO_MIN <= ratio <= _CIRC_RATIO_MAX):
                    logger.warning("[em_basic] %s 流通/总 自洽越界(%.3f)，丢弃",
                                   code, ratio)
                    continue
                out[code] = {"total_shares": total, "circ_shares": circ}
            except Exception:
                continue
    logger.info("[em_basic] 腾讯行情股本: %d/%d 只", len(out), len(codes))
    return out


# ── 信封装配 ────────────────────────────────────────────────────

def fetch_stock_tags() -> Dict[str, Any]:
    """全市场个股行业 + 概念 + 省份 + 股本 → {"rows": [{code, industry,
    concepts, province, total_shares, circ_shares}, ...]}。"""
    rows_by_code: Dict[str, Dict[str, Any]] = {}

    def _row(code: str) -> Dict[str, Any]:
        return rows_by_code.setdefault(code, {
            "code": code, "industry": "", "concepts": "", "province": "",
            "total_shares": 0.0, "circ_shares": 0.0,
        })

    try:
        industry, concepts, province = _fetch_tags_boards()
    except Exception as e:
        logger.warning("[em_basic] CORETHEME 行业/概念/板块失败: %s", e)
        industry, concepts, province = {}, {}, {}
    for code, names in industry.items():
        _row(code)["industry"] = ",".join(names)
    for code, names in concepts.items():
        _row(code)["concepts"] = ",".join(names)
    for code, names in province.items():
        _row(code)["province"] = ",".join(names)

    try:
        shares = _fetch_shares(sorted(rows_by_code.keys()))
    except Exception as e:
        logger.warning("[em_basic] 腾讯行情失败(股本缺失): %s", e)
        shares = {}
    for code, sv in shares.items():
        row = _row(code)
        row["total_shares"] = sv["total_shares"]
        row["circ_shares"] = sv["circ_shares"]

    rows = [r for r in rows_by_code.values() if r["code"]]
    if not rows:
        raise RuntimeError("stock_tags 行业/概念/省份全空")
    return {"rows": rows}


from app.data_sources.provider_basic import register  # noqa: E402


@register
class EastmoneyBasicProvider:
    name = "eastmoney"
    priority = 20
    markets = {"CNStock"}
    capabilities = {
        "stock_tags": fetch_stock_tags,
    }

    def fetch(self, kind: str, **params) -> Dict[str, Any]:
        fn = self.capabilities.get(kind)
        if fn is None:
            from app.data_sources.dispatch import NotSupported
            return NotSupported(kind)
        return fn(**params)
