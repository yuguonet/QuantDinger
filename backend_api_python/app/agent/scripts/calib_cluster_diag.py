# -*- coding: utf-8 -*-
"""app/agent/scripts/calib_cluster_diag.py —— 条件化校准的独立簇现状诊断（2026-12-31 openclaw 助手新增）。

【为什么写它而不是直接调门槛】修改文档 F-2 指出：

  `chain/calibration.py::min_clusters()` 默认 30，条件空间 12 格 ⇒ 需 **360 个独立簇**
  才能让所有格出系数；而项目自记「T+3 口径**年**独立簇 361」⇒ 一年才攒够一轮
  ⇒ 大多数格长期样本不足 ⇒ `coefs_for(ck)` 返回 None ⇒ Δlogit=0 ⇒ p_final==p_base
  ⇒ **整套条件化校准长时间等价于不生效**。

  但项目自己的注释（`calibration.py:88`）明确警告「独立簇不足 ⇒ 只出先验」，
  且「给一个基于 8 个样本拟合的 β₀ = 拿噪声当信号」。所以**绝不能凭感觉降门槛**。
  本脚本只做一件事：**量化「每格离可用还有多远」**。有了这个数字，才能决定该调哪一维
  （降条件空间维度 / 降门槛加置信区间 / 让部分格有系数）。

【口径】全部复用现成函数，不另算一套：
  · `calib_feed.load_samples()`  → 样本 [{claim_id, condition_key, as_of, p_base, y, subject}]
  · `calib_feed.build_cells()`   → {condition_key: {n_clusters, win_rate, mean_p_base, ...}}
      ★ n_clusters 是**折算后的独立簇数**，不是名义样本数（同日相关已处理）
  · `calibration.min_clusters()` → 门槛（env QD_CALIB_MIN_CLUSTERS，默认 30）
  · `calibration.fit_with_pooling()` → 带层级池化的拟合（用于看「池化后是否够用」）

用法（需 DB，在你的 venv 里跑）：
    python scripts/calib_cluster_diag.py
    python scripts/calib_cluster_diag.py --horizon 3 --min-clusters 30
"""
from __future__ import annotations

import argparse
import pathlib
import sys
from collections import Counter

# 路径：本文件在 app/agent/scripts/ 下，上溯三层 = backend_api_python（可 import app.*）。
# 与同目录 `calibration_report.py` 的 `sys.path.insert(0, str(AGENT.parent.parent))` 同口径。
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

try:
    from dotenv import load_dotenv
    load_dotenv()          # DATABASE_URL 等凭据（子进程 env 隔离）
except ImportError:
    # python-dotenv 缺失不阻断：env 可能已由 shell/容器注入（Docker 部署即如此）。
    pass


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="条件化校准：每格独立簇现状诊断")
    ap.add_argument("--horizon", type=int, default=0,
                    help="只统计该 horizon 的样本；0=全部（load_samples 无 horizon 参数，"
                         "本脚本按样本自身的 horizon 字段过滤，取不到则不过滤）")
    ap.add_argument("--min-clusters", type=int, default=None,
                    help="覆盖门槛（默认取 env QD_CALIB_MIN_CLUSTERS 或内置 30）")
    args = ap.parse_args(argv)

    from app.agent.chain import calib_feed, calibration as cal

    thr = int(args.min_clusters) if args.min_clusters else cal.min_clusters()
    print("══ 条件化校准独立簇诊断 ══")
    print(f"  门槛 min_clusters = {thr}"
          + ("（命令行覆盖）" if args.min_clusters else "（env/内置）"))
    print()

    try:
        samples = calib_feed.load_samples()
    except Exception as e:                                   # noqa: BLE001
        print(f"  ✗ 取样本失败：{type(e).__name__}: {e}")
        print("    （需要 DB 连通；请在你的 venv 里跑，且 DATABASE_URL 已配置）")
        return 2

    if args.horizon:
        before = len(samples)
        samples = [s for s in samples
                   if str(s.get("horizon") or "").strip().upper() in (f"T+{args.horizon}", str(args.horizon))]
        print(f"  horizon 过滤 T+{args.horizon}：{before} → {len(samples)} 条"
              + ("（样本无 horizon 字段则本过滤会清空结果，属预期）" if before and not samples else ""))
    if not samples:
        print("  ✗ 无样本。可能原因：claim 未回填真值 / horizon 过滤过严 / 表为空。")
        return 1

    print(f"  样本总数（行） = {len(samples)}")
    days = Counter(str(s.get("as_of") or "")[:10] for s in samples)
    print(f"  覆盖交易日数   = {len([d for d in days if d])}")
    print()

    cells = calib_feed.build_cells(samples) or {}
    if not cells:
        print("  ✗ build_cells 返回空 —— 样本可能全缺 condition_key。")
        print("    检查 pair 侧写入时是否带了 condition_key（如 \"down|low\"）。")
        return 1

    tot_clusters = sum(int((c or {}).get("n_clusters") or 0) for c in cells.values())
    print(f"  条件格数 = {len(cells)}   独立簇合计 = {tot_clusters}")
    print()
    print("  %-18s %8s %10s %10s %s" % ("condition_key", "样本行", "独立簇", "缺口", "判定"))
    ready = 0
    for ck in sorted(cells):
        c = cells.get(ck) or {}
        n = int(c.get("n_clusters") or 0)
        gap = thr - n
        verdict = "✅ 可出系数" if n >= thr else f"⚠️ 差 {gap} 簇"
        if n >= thr:
            ready += 1
        print("  %-18s %8s %10d %10s %s" % (
            str(ck), c.get("n_samples", "—"), n,
            ("—" if gap <= 0 else str(gap)), verdict))
    print()
    print(f"  可出系数的格：{ready} / {len(cells)}")
    print()

    # 层级池化后是否够用（真实生产口径是 fit_with_pooling，不是单格 fit_cell）
    print("── 层级池化后（生产实际口径 fit_with_pooling）──")
    pooled_ok = 0
    for ck in sorted(cells):
        try:
            r = cal.fit_with_pooling(ck, cells)
        except Exception as e:                               # noqa: BLE001
            print(f"  {ck}: 拟合异常 {type(e).__name__}: {e}")
            continue
        usable = cal.coef_usable(r) if hasattr(cal, "coef_usable") else bool(r.get("usable"))
        if usable:
            pooled_ok += 1
        print("  %-18s 可用=%-5s n_clusters=%s pooled_n=%s reason=%s"
              % (str(ck), usable, r.get("n_clusters"),
                 r.get("pooled_n_clusters"), r.get("reason") or "—"))
    print(f"  池化后可出系数：{pooled_ok} / {len(cells)}")
    print()

    print("── 结论口径 ──")
    if pooled_ok == len(cells) and cells:
        print("  ✅ 所有格经层级池化后均可用 —— 校准链已可全量生效，无需调门槛。")
    elif pooled_ok == 0:
        print(f"  ⚠️ 无一格可用（门槛 {thr}）。此时 coefs_for(ck) 恒返回 None ⇒ Δlogit=0")
        print("     ⇒ p_final == p_base ⇒ **条件化校准等价于不生效**。")
        print("     可选方向（**先有本数字再决定**，勿凭感觉降门槛 —— calibration.py:88")
        print("     已警告「给一个基于 8 个样本拟合的 β₀ = 拿噪声当信号」）：")
        print("       ① 降条件空间维度：现有 %d 格 → 3~4 粗格，每格独立簇立刻 ×%.1f；"
              % (len(cells), max(len(cells) / 4.0, 1.0)))
        print("       ② 降门槛但同时输出置信区间，让下游知道系数可靠度；")
        print("       ③ 让达标格先出系数、未达标格向父层收缩（层级池化已有雏形），")
        print("          而非「全有或全无」。")
    else:
        print(f"  ⚠️ 部分格可用（{pooled_ok}/{len(cells)}）—— 建议走方向 ③：")
        print("     让达标格先出系数、未达标格向父层收缩。")
    print()
    print("  注：n_clusters 是**折算后的独立簇数**（同日相关已处理），不是名义样本数；")
    print("      名义数会严重高估功效（见 calibration.py 头注的实测对照）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
