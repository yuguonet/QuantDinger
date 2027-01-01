# -*- coding: utf-8 -*-
"""tail_retrain_job —— 盘后自动重训闭环：重训 → 对拍 → 不劣则切换（2027-01-01）。

【定位】finance pack 的盘后维护 job。被 `chain/maintenance` 经组合根
`domain_packs.wiring.post_market_jobs()` 发现并触发 —— 框架不直连本模块、
不写 "finance" 域名（约束#2）。新增同类域 job 只需在该域 PACK_BINDINGS 声明。

【两阶段】
  1. 触发（maintenance 线程，同步、快）：`trigger_if_due()` 做门控（开关 / 星期 /
     去重 / 非 running），通过则 `Popen` 异步拉起本子进程，立即返回不等待。
  2. 执行（独立子进程，~14min）：`run_pipeline()` 重训候选 → 对拍 → 判定 → 切换。
     全程写状态文件，fail-soft，绝不阻断主链。

【为什么异步】重训 ~14min，同步会拖慢 maintenance 健康落盘与停摆自愈判定
（evaluator 的 last_success_at 依赖整轮完成）。子进程 detach，状态文件是唯一
同步媒介。

【状态文件】`traces/tail_retrain_state.json`（anchored，跨重启幂等去重，对齐
经验 1885541「任务名→最后完成日期」持久化口径）。

【env 旋钮】（无硬编码）
  QD_TAIL_RETRAIN_AUTO            默认 "1"   总开关
  QD_TAIL_RETRAIN_WEEKDAYS        默认 "4"   触发星期（0=周一..6=周日，逗号分隔）
  QD_TAIL_RETRAIN_TRAIN_YEARS     默认 "3"
  QD_TAIL_RETRAIN_VALID_MONTHS    默认 "6"
  QD_TAIL_RETRAIN_SWITCH_TOLERANCE 默认 "0.97"  候选 recall/lift ≥ live×tol 才切换
  QD_TAIL_RETRAIN_STATE_FILE / _LOG_FILE  覆盖默认锚定路径

【对拍公平性声明】评估期 = live.data_last 次日 ~ 候选 as_of 前一交易日。
  · live：完全没见过该段 → 公平测 live
  · 候选：该段是其训练/早停验证段 → 候选有轻微前视优势。配合 tolerance 容差
    （0.97）防止微小波动拒绝更新；候选真训坏时 recall 会暴跌，<tol 即拒绝切换。
  目的是让模型定期跟上最新市场漂移，而非严格证明候选更优。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from app.agent.log import logger
from app.agent.paths import anchored_path

from .alpha158 import ALPHA158_COLS
from .tail_model import load_model
from .tail_train import MODELS_DIR, load_training_panel, run as _train_run, tail_label_binary

CANDIDATE_TAG = "live_next"
DEFAULT_TOLERANCE = 0.97
DEFAULT_WEEKDAYS = "4"   # 周五（Python weekday(): 周一=0 .. 周日=6）


# ---------------------------------------------------------------------------
# 状态文件（跨重启幂等去重）
# ---------------------------------------------------------------------------
def _state_path() -> Path:
    return anchored_path("QD_TAIL_RETRAIN_STATE_FILE", "traces/tail_retrain_state.json")


def _log_path() -> Path:
    return anchored_path("QD_TAIL_RETRAIN_LOG_FILE", "traces/tail_retrain.log")


def _repo_root() -> Path:
    """项目根 D:\\QuantDinger（del/ 备份目录所在）。"""
    return Path(__file__).resolve().parents[5]


def _load_state() -> Dict[str, Any]:
    """读状态；文件缺失/损坏返回空状态（容错半写）。"""
    try:
        p = _state_path()
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_state(state: Dict[str, Any]) -> None:
    """原子写状态（先写临时再 rename，避免半写）。失败只记日志不抛。"""
    try:
        p = _state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        state = dict(state)
        state["updated_at"] = datetime.now().isoformat(timespec="seconds")
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)
    except Exception as e:   # noqa: BLE001
        logger.warning("[tail_retrain] 状态写失败(不影响主流程): %s: %s", type(e).__name__, e)


# ---------------------------------------------------------------------------
# 触发阶段（maintenance 调用）
# ---------------------------------------------------------------------------
def _env_flag(name: str, default: str) -> str:
    return (os.getenv(name, default) or default).strip()


def trigger_if_due() -> Dict[str, Any]:
    """maintenance 入口：门控通过则异步启动子进程，立即返回（不等待）。

    返回 {triggered, pid, date} 或 {skipped: reason}。永不抛（外层还有 maintenance 兜底）。
    """
    try:
        today = date.today()
        # 1) 总开关
        if _env_flag("QD_TAIL_RETRAIN_AUTO", "1") != "1":
            return {"skipped": "QD_TAIL_RETRAIN_AUTO != 1"}
        # 2) 星期门控
        try:
            allowed = {int(x) for x in _env_flag("QD_TAIL_RETRAIN_WEEKDAYS", DEFAULT_WEEKDAYS).split(",")
                       if x.strip().lstrip("-").isdigit()}
        except ValueError:
            allowed = {int(DEFAULT_WEEKDAYS)}
        if today.weekday() not in allowed:
            return {"skipped": f"weekday {today.weekday()} not in {sorted(allowed)}"}
        # 2.5) 交易日门控：节假日（如元旦）即使是周五也无当日快照，跳过避免崩溃
        try:
            from app.utils.trading_calendar import is_trading_day_today
            if not is_trading_day_today():
                return {"skipped": f"{today.isoformat()} not a trading day"}
        except Exception as e:   # noqa: BLE001 —— 日历检查失败不阻断（降级为不检查）
            logger.warning("[tail_retrain] is_trading_day 检查失败(降级跳过): %s: %s",
                           type(e).__name__, e)
        # 3) 去重 + running 卡死恢复（防子进程被强杀后状态永久卡在 running）
        st = _load_state()
        if st.get("status") == "running":
            ts = st.get("last_trigger_ts")
            stuck = True
            if ts:
                try:
                    age = (datetime.now() - datetime.fromisoformat(ts)).total_seconds()
                    stuck = age > 2 * 3600   # 重训最长 ~30min，2h 未完成 = 卡死
                except Exception:
                    stuck = True
            if not stuck:
                return {"skipped": "previous run still in progress (status=running)"}
            _save_state({**st, "status": "failed",
                         "last_error": f"previous run stuck in running since {ts}; reset to retry"})
            st = _load_state()
        if st.get("last_trigger_date") == today.isoformat():
            return {"skipped": f"already triggered today ({today.isoformat()})"}
        # 4) 标记触发 + 启动子进程（先写状态再 spawn，避免极端竞态重复触发）
        _save_state({**st,
                     "status": "running",
                     "last_trigger_date": today.isoformat(),
                     "last_trigger_ts": datetime.now().isoformat(timespec="seconds"),
                     "last_error": None})
        proc = _spawn_subprocess(today.isoformat())
        logger.info("[tail_retrain] 触发子进程 pid=%s date=%s", proc.pid, today.isoformat())
        return {"triggered": True, "pid": proc.pid, "date": today.isoformat()}
    except Exception as e:   # noqa: BLE001
        logger.warning("[tail_retrain] trigger_if_due 失败(已隔离): %s: %s", type(e).__name__, e)
        return {"error": f"{type(e).__name__}: {e}"}


def _spawn_subprocess(as_of: str) -> subprocess.Popen:
    """拉起独立子进程跑 run_pipeline；stdout/stderr 进日志文件，detach 不阻塞。"""
    cwd = str(Path(__file__).resolve().parents[4])   # backend_api_python
    log_f = open(_log_path(), "a", encoding="utf-8")
    creationflags = 0
    if sys.platform == "win32":
        # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW：脱离控制台、不弹黑框
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000
    return subprocess.Popen(
        [sys.executable, "-m", "app.agent.domain_packs.finance.tail_retrain_job",
         "--as-of", as_of],
        cwd=cwd, stdout=log_f, stderr=subprocess.STDOUT,
        creationflags=creationflags,
    )


# ---------------------------------------------------------------------------
# 执行阶段（子进程）
# ---------------------------------------------------------------------------
def _resolve_as_of(as_of: str) -> str:
    """把 as_of 规范化为最近有市场快照的交易日。

    节假日（如元旦）或盘后数据延迟时，as_of 当天无快照 → _universe_codes 会崩。
    从 as_of 起逐日向前探测 snapshot_latest，取第一个有数据的日子（最多回退 20 天）。
    找不到则抛错（状态记 failed，等下个周期重试）。
    """
    from app.data_sources.screen_query import snapshot_latest
    d = pd.Timestamp(as_of)
    for _ in range(20):
        day = d.strftime("%Y-%m-%d")
        try:
            res = snapshot_latest(end_day=day)
            if (res or {}).get("rows"):
                if day != as_of:
                    logger.info("[tail_retrain] as_of %s 无快照, 回退到最近快照日 %s", as_of, day)
                return day
        except Exception as e:   # noqa: BLE001
            logger.debug("[tail_retrain] snapshot probe %s 失败: %s: %s", day, type(e).__name__, e)
        d -= pd.Timedelta(days=1)
    raise RuntimeError(f"no market snapshot within 20 days before {as_of}")


def _retrain_candidate(as_of: str) -> None:
    """在子进程内直接调 tail_train.run 产出候选 tail_cls_live_next（不再起孙进程）。"""
    try:
        train_years = int(_env_flag("QD_TAIL_RETRAIN_TRAIN_YEARS", "3"))
    except ValueError:
        train_years = 3
    try:
        valid_months = int(_env_flag("QD_TAIL_RETRAIN_VALID_MONTHS", "6"))
    except ValueError:
        valid_months = 6
    args = argparse.Namespace(
        tag=CANDIDATE_TAG, model_dir="", since="2021-01-01", as_of=as_of,
        train_years=train_years, valid_months=valid_months,
        train_start="", train_end="", valid_start="", valid_end="",
        num_boost_round=2000, n_jobs=8, codes="", st_file="",
    )
    _train_run(args)


def _daily_metrics(day_df: pd.DataFrame, score_col: str, k_list: List[int]) -> Optional[Dict[str, float]]:
    """单日横截面 recall@K / top-decile lift（真值 y=尾部二分类标签）。"""
    df = day_df.dropna(subset=[score_col, "y"]).sort_values(score_col, ascending=False)
    n = len(df)
    if n == 0:
        return None
    n_tail = int(df["y"].sum())
    base = n_tail / n
    res: Dict[str, float] = {"n": n, "n_tail": n_tail, "base_rate": base}
    for k in k_list:
        kk = min(k, n)
        hit = int(df.head(kk)["y"].sum())
        res[f"recall@{k}"] = hit / n_tail if n_tail else float("nan")
        res[f"precision@{k}"] = hit / kk
    top_decile = max(1, n // 10)
    decile_hit = int(df.head(top_decile)["y"].sum())
    res["top_decile_lift"] = (decile_hit / top_decile) / base if base > 0 else float("nan")
    return res


def compare_models(candidate_path: Path, live_path: Path, as_of: str) -> Dict[str, Any]:
    """对拍候选 vs live（同因子 / 同标签 / 同评估期，只换 booster）。

    评估期 = live.data_last 次日 ~ as_of 前一交易日（取 panel 里 y 非 NaN 的实际交易日）。
    """
    _, live_meta = load_model(str(live_path))
    eval_start = pd.Timestamp(live_meta["data_last"]) + pd.Timedelta(days=1)
    # 因子预热：评估起点往前 120 自然日（>=60 交易日）
    since = (eval_start - pd.Timedelta(days=120)).strftime("%Y-%m-%d")
    panel = load_training_panel(since, as_of=as_of)
    panel["datetime"] = pd.to_datetime(panel["datetime"])
    panel["y"] = tail_label_binary(panel).to_numpy()

    days = sorted(d for d in panel["datetime"].unique()
                  if eval_start <= d < pd.Timestamp(as_of))
    eval_days = [d for d in days if panel.loc[panel["datetime"] == d, "y"].notna().any()]

    k_list = [50, 100, 200]
    out: Dict[str, Any] = {
        "eval_start": str(eval_start.date()),
        "as_of": as_of,
        "n_days": len(eval_days),
        "days": [str(d.date()) for d in eval_days],
    }
    for name, path in (("live", live_path), ("candidate", candidate_path)):
        booster, meta = load_model(str(path))
        best_iter = int(meta["best_iteration"])
        daily: List[Dict[str, float]] = []
        for d in eval_days:
            sec = panel[panel["datetime"] == d]
            X = sec[list(ALPHA158_COLS)].to_numpy()
            score = booster.predict(X, num_iteration=best_iter)
            m = _daily_metrics(pd.DataFrame({"y": sec["y"].to_numpy(), "score": score}),
                               "score", k_list)
            if m is not None:
                daily.append(m)
        agg: Dict[str, float] = {}
        for col in (f"recall@{k}" for k in k_list):
            arr = np.array([r[col] for r in daily if np.isfinite(r[col])])
            agg[col] = float(arr.mean()) if len(arr) else float("nan")
        arr = np.array([r["top_decile_lift"] for r in daily if np.isfinite(r["top_decile_lift"])])
        agg["top_decile_lift"] = float(arr.mean()) if len(arr) else float("nan")
        agg["n_days"] = len(daily)
        agg["best_iteration"] = best_iter
        agg["data_last"] = str(meta.get("data_last"))
        out[name] = agg
    return out


def _should_switch(cmp: Dict[str, Any], tol: float) -> Tuple[bool, str]:
    """候选 recall@200 与 top_decile_lift 均 ≥ live×tol 才切换（防训坏上线）。

    判断顺序：先看评估窗口是否充足（窗口为 0 / 不足直接拒，避免落到 nan 分支
    让日志误报"指标坏了"），再比较指标。窗口不足通常是 live 刚更新、data_last
    已追平 as_of，需等 1~2 周攒够 live 未见过的样本——属预期的保守拒绝，非故障。
    """
    n_days = cmp.get("n_days", 0)
    if n_days == 0:
        live_dl = (cmp.get("live") or {}).get("data_last")
        return False, (f"eval window empty: as_of={cmp.get('as_of')} "
                       f"live.data_last={live_dl} → 无 live 未见过的评估样本"
                       f"（live 刚更新，需等 1~2 周攒窗口）")
    if n_days < 5:
        return False, f"eval days too few ({n_days} < 5)"
    live = cmp.get("live") or {}
    cand = cmp.get("candidate") or {}
    for key in ("recall@200", "top_decile_lift"):
        lv, cv = live.get(key), cand.get(key)
        if not (isinstance(lv, (int, float)) and isinstance(cv, (int, float))
                and np.isfinite(lv) and np.isfinite(cv)):
            return False, f"{key} not finite (live={lv} candidate={cv})"
        if cv < lv * tol:
            return False, f"candidate {key}={cv:.4f} < live {lv:.4f} × tol={tol}"
    return True, "candidate not worse than live within tolerance"


def _switch_live(candidate_path: Path, live_path: Path) -> Dict[str, Any]:
    """备份当前 live → del/models_backup_<日期>/，候选**原子替换** live。

    原子性（本函数在无人值守的盘后子进程里调用，失败时无人现场介入）：
      旧实现用 shutil.move 把 live 移走再写候选 —— 两步之间失败（子进程被 kill、磁盘满、
      候选损坏）会**丢失 live 模型**，而注释却声称「任一环节失败保留现场不破坏 live」。
      现改为两步保安全：
        ① 备份用 copy2 —— **不移除 live**，备份失败也不影响 live；
        ② 候选先写到同目录临时名，再 os.replace —— 同分区内 rename 是原子的。
      任一环节失败，live 要么是旧版完整、要么是新版完整，不存在「两个都没有」的中间态。
      与 accuracy_baseline._atomic_write_json / _save_state 同思路。
    """
    import os
    import shutil
    date_tag = datetime.now().strftime("%Y%m%d")
    backup_dir = _repo_root() / "del" / f"models_backup_{date_tag}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backed: List[str] = []
    replaced: List[str] = []

    def _pairs() -> List[tuple]:
        return [(".txt", candidate_path, live_path),
                (".meta.json",
                 candidate_path.with_name(candidate_path.stem + ".meta.json"),
                 live_path.with_name(live_path.stem + ".meta.json"))]

    # ① 备份 live（txt + meta）：copy2，**不移除 live**
    for _ext, _c, src in _pairs():
        if src.exists():
            try:
                dst = backup_dir / src.name
                shutil.copy2(str(src), str(dst))
                backed.append(str(dst))
            except Exception as e:  # noqa: BLE001 —— 备份失败不阻断，但必须留痕
                logger.warning("[tail_retrain] 备份 %s 失败（live 未受影响）: %s", src.name, e)

    # ② 候选原子替换 live：写同目录临时名 → os.replace（同分区 rename 原子）
    for _ext, cand, tgt in _pairs():
        if not cand.exists():
            continue
        tmp = tgt.with_name(tgt.name + ".new")
        try:
            shutil.copy2(str(cand), str(tmp))
            os.replace(str(tmp), str(tgt))
            replaced.append(str(tgt))
        except Exception as e:  # noqa: BLE001
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:  # noqa: BLE001
                pass
            # live 未被破坏：要么完全没动，要么已被原子替换为完整新版
            logger.error("[tail_retrain] 替换 %s 失败: %s（live 仍存在=%s）",
                         tgt.name, e, tgt.exists())
            return {"ok": False, "backup_dir": str(backup_dir), "backed_up": backed,
                    "replaced": replaced, "error": f"{tgt.name}: {e}",
                    "live_intact": tgt.exists()}
    return {"ok": True, "backup_dir": str(backup_dir),
            "backed_up": backed, "replaced": replaced, "live_intact": live_path.exists()}


def run_pipeline(as_of: str) -> Dict[str, Any]:
    """子进程主流程：重训 → 对拍 → 判定 → 切换。状态文件全程记录。"""
    st = _load_state()
    try:
        # 手动 __main__ 调用不经 trigger_if_due，补标 running 让中途可观测；
        # trigger 路径已写 running，重复写同值无害。last_trigger_* 保留 trigger 写的
        # （用于 2h 卡死恢复），不在这里刷新。
        _save_state({**st, "status": "running", "last_error": None})
        logger.info("[tail_retrain] === run_pipeline start as_of=%s ===", as_of)
        as_of = _resolve_as_of(as_of)   # 节假日/数据延迟 → 回退最近有快照的交易日
        _retrain_candidate(as_of)
        candidate = MODELS_DIR / f"tail_cls_{CANDIDATE_TAG}.txt"
        if not candidate.exists():
            raise RuntimeError(f"candidate not produced: {candidate}")
        live = MODELS_DIR / "tail_cls_live.txt"
        cmp = compare_models(candidate, live, as_of)
        try:
            tol = float(_env_flag("QD_TAIL_RETRAIN_SWITCH_TOLERANCE", str(DEFAULT_TOLERANCE)))
        except ValueError:
            tol = DEFAULT_TOLERANCE
        ok, reason = _should_switch(cmp, tol)
        result: Dict[str, Any] = {
            "candidate_tag": CANDIDATE_TAG, "as_of": as_of,
            "tolerance": tol, "compare": cmp,
            "should_switch": ok, "reason": reason,
        }
        if ok:
            result["switch"] = _switch_live(candidate, live)
            # 状态必须与事实一致：切换可能失败（原子替换报错），此时不得报“切换成功”
            sw_ok = bool((result["switch"] or {}).get("ok"))
            result["switched"] = sw_ok
            if sw_ok:
                logger.info("[tail_retrain] 切换成功: %s", result["switch"])
            else:
                result["last_error"] = str((result["switch"] or {}).get("error") or "切换失败")
                logger.error("[tail_retrain] 切换失败（live 完好=%s）：%s",
                             (result["switch"] or {}).get("live_intact"), result["switch"])
        else:
            result["switched"] = False
            logger.warning("[tail_retrain] 拒绝切换: %s", reason)
        _save_state({**st, "status": "done", "last_result": result, "last_error": None})
        return result
    except Exception as e:   # noqa: BLE001
        logger.exception("[tail_retrain] run_pipeline 失败: %s", e)
        _save_state({**st, "status": "failed",
                     "last_error": f"{type(e).__name__}: {e}"})
        raise


def main() -> None:
    import logging
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    # 子进程不经过 run.py，自行加载 .env（DB/LLM 等配置）
    try:
        from dotenv import load_dotenv
        load_dotenv(Path(__file__).resolve().parents[4] / ".env")
    except Exception:
        pass
    p = argparse.ArgumentParser(description="tail retrain pipeline (subprocess)")
    p.add_argument("--as-of", default=date.today().isoformat())
    args = p.parse_args()
    run_pipeline(args.as_of)


if __name__ == "__main__":
    main()
