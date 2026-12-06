# -*- coding: utf-8 -*-
"""
verify_zzshare_fields — zzshare 上游字段名核对脚本（一次性验收工具）

用途:
  新增 zzshare 数据源后，部分接口的上游字段名在开发环境未能实测采样
  （境外网络对 api.zizizaizai.com 部分端点持续挂起，详见
  app/data_sources/provider_pool/zzshare.py 文件头）。在部署机（国内网络）跑
  本脚本，核对各接口实际返回的字段名是否被 provider 的 _pick() 别名链覆盖。

用法（项目根目录，venv 激活后）:
  python scripts/verify_zzshare_fields.py              # 跑全部核对接口
  python scripts/verify_zzshare_fields.py uplimit_stocks lhb_list   # 只跑指定接口

输出:
  每个接口打印 3 行样本 + 字段名列表，并自动对照 provider 中 _pick() 引用的
  别名集合，列出「未被任何别名覆盖」的上游字段（需补进映射表）。

注意:
  - 依赖 zzshare（pip install zzshare）；匿名档限频低，脚本自带 5s 间隔
  - 本脚本只读不写，不落库，可随时删除
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

# 允许直接 `python scripts/verify_zzshare_fields.py` 运行：把项目根加入 sys.path
_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

SAMPLE_DATE = "20261130"   # 涨停/榜单类样本日（最近交易日之一，可改）


def _api(timeout: float = 20.0):
    from zzshare.client import DataApi
    return DataApi(timeout=timeout, max_retries=0)


def _dump(tag: str, result) -> set:
    """打印样本并返回实际字段名集合。"""
    if result is None:
        print("  [%s] 返回 None" % tag)
        return set()
    if hasattr(result, "to_dict"):
        recs = result.to_dict("records")
    elif isinstance(result, list):
        recs = [r for r in result if isinstance(r, dict)]
    elif isinstance(result, dict):
        recs = [result]
    else:
        print("  [%s] 无法解析的返回类型: %s" % (tag, type(result)))
        return set()

    fields = set()
    for r in recs[:3]:
        fields.update(r.keys())
        print("   ", json.dumps(r, ensure_ascii=False, default=str)[:500])
    print("  [%s] 样本 %d 条, 字段: %s" % (tag, len(recs), sorted(fields)))
    return fields


def _provider_aliases(filename: str) -> set:
    """从 provider 源码提取 _pick(..., "alias1", "alias2", ...) 引用的别名集合。"""
    path = _ROOT / "app" / "data_sources" / filename
    text = path.read_text(encoding="utf-8")
    aliases = set()
    for m in re.finditer(r"_pick\((?:[^()]*?)(.*?)\)", text, re.S):
        aliases.update(re.findall(r'"([^"]+)"', m.group(1)))
    return aliases


def _report(filename: str, fields: set) -> None:
    if not fields:
        return
    aliases = _provider_aliases(filename)
    uncovered = sorted(fields - aliases)
    print("  >>> %s 别名表覆盖检查: 未覆盖字段 %s" % (filename, uncovered or "无 ✅"))
    if uncovered:
        print("      （如为语义字段请补进该文件对应 _pick() 别名链；无用字段可忽略）")


def main() -> int:
    wanted = set(sys.argv[1:]) or {
        "uplimit_stocks", "lhb_list", "plates_rank", "market_plate_stocks", "ths_hot_top",
        "review_uplimit_reason_open", "uplimit_hot", "market_sentiment",
    }
    api = _api()

    if "ths_hot_top" in wanted:
        print("== ths_hot_top (hot_rank 映射，已实测过，回归复核) ==")
        _report("provider_pool/zzshare.py",
                _dump("ths_hot_top", api.ths_hot_top(date1=SAMPLE_DATE, top_n=5)))
        time.sleep(5)

    if "uplimit_stocks" in wanted:
        print("== uplimit_stocks (limit_up_pool 映射) ==")
        _report("provider_pool/zzshare.py",
                _dump("uplimit_stocks", api.uplimit_stocks(date1=SAMPLE_DATE)))
        time.sleep(5)

    if "lhb_list" in wanted:
        print("== lhb_list (dragon_tiger 映射) ==")
        _report("provider_pool/zzshare.py", _dump("lhb_list", api.lhb_list(date1=SAMPLE_DATE)))
        time.sleep(5)

    if "plates_rank" in wanted:
        print("== plates_rank (sector_list 映射) ==")
        _report("provider_index/zzshare.py",
                _dump("plates_rank", api.plates_rank(plate_type=17, date1=SAMPLE_DATE, limit=5)))
        time.sleep(5)

    if "market_plate_stocks" in wanted:
        print("== market_plate_stocks (sector_stocks 映射) ==")
        _report("provider_index/zzshare.py",
                _dump("market_plate_stocks", api.market_plate_stocks(
                    plate_type=17, plate_code="801660", date1=SAMPLE_DATE, limit=5, is_real=0)))
        time.sleep(5)

    if "review_uplimit_reason_open" in wanted:
        print("== review_uplimit_reason_open (uplimit_reason 映射) ==")
        _report("provider_pool/zzshare.py",
                _dump("review_uplimit_reason_open", api.review_uplimit_reason_open(date1=SAMPLE_DATE)))
        time.sleep(5)

    if "uplimit_hot" in wanted:
        print("== uplimit_hot (uplimit_hot 映射；复合结构，只看 plate_stocks 明细字段) ==")
        data = api.uplimit_hot(date1=SAMPLE_DATE)
        fields = set()
        if isinstance(data, dict):
            for items in (data.get("plate_stocks") or {}).values():
                for s in items or []:
                    if isinstance(s, dict):
                        fields.update(s.keys())
        print("  plate_stocks 字段:", sorted(fields))
        _report("provider_pool/zzshare.py", fields)
        time.sleep(5)

    if "market_sentiment" in wanted:
        print("== market_sentiment (sentiment_kline 映射) ==")
        _report("provider_index/zzshare.py",
                _dump("market_sentiment", api.market_sentiment(date1="20261120", date2=SAMPLE_DATE)))

    print("\n完成。若发现未覆盖字段，改对应 provider 文件的 _pick() 别名链即可，无需改调度层。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
