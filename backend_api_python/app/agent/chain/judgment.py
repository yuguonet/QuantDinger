# -*- coding: utf-8 -*-
"""判定登记 —— 唯一的「可回测判定」落库入口（技能与主链路共用）。

## 为什么必须在核心里

EvalWorker 的回评条件只有三条：**根节点 + `stock_code` 非空 + `timeframe` 能算出
成熟日**。一条判定 = 每只标的 × 每个视界一行。此前这套 SQL 只写在
`skills/market-screener/scripts/run.py` 里，于是"有没有命中率样本"等价于
"有没有装那个技能"——判定是内核概念（任何来源的结论都该能被回测），
不该由某个技能的存亡决定，故上移到这里。

## 两个来源（互斥）

· **技能批量**：`record_judgments(items, ..., source="market-screener")`
· **对话批量**：`EvalWorker → chain/judgment.extract_pending` 把未被技能逐票行
  覆盖的根节点回答抽成标准 JSON 判定（一次 LLM 可合并多条，不增主链延迟）。
  （旧单条入口 `extract_from_answer` 已无调用方，M9 2026-12-26 删除。）

## 红线

· **幂等**：按 (name, exec_date, stock_code, timeframe) 去重，同日重跑不叠加样本；
· **fail-soft**：写库失败只回 error，绝不抛——调用方常处于"交付已定稿"之后；
· **不认技能名**：`source` 由调用方给，只用于溯源与分账；
· **判定口径统一**：对错由 `factors.expect`（up/down/either）决定，
  见 `chain/evaluator.evaluate_pending`；缺省走旧的方向三态。
"""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..log import logger

HORIZONS: Tuple[str, ...] = ("T+1", "T+3", "T+5")

_EXPECTS = ("up", "down", "either")

# 2026-12-28 去领域耦合（约束第 2 条）：代码形态 / 方向词 / 抽取提示住域卡片
# `policy.judgment`；框架只做跨卡聚合（按注册表 epoch 缓存）。无卡片声明 ⇒
# 抽取关闭（looks_like_holds 恒 False / _sanitize_picks 全丢），不猜形态。
_J_CFG_CACHE: dict = {"epoch": -1, "cfg": None}
_J_CFG_EMPTY = {"py": (), "sql": (), "hint": "",
                "up": "up", "down": "down", "neutral": "neutral", "actions": {}}


def _judgment_cfg() -> Dict[str, Any]:
    try:
        from ..domain_profiles import epoch, load_profile, registered_domains
        ep = epoch()
    except Exception:
        return _J_CFG_EMPTY
    if _J_CFG_CACHE.get("epoch") == ep and _J_CFG_CACHE.get("cfg") is not None:
        return _J_CFG_CACHE["cfg"]
    py_res, sql_pats, hints = [], [], []
    up = down = neutral = ""
    actions: Dict[str, str] = {}
    for dom in registered_domains():
        try:
            prof = load_profile(dom)
        except Exception:
            continue
        pol = getattr(prof, "policy", None) or {}
        cfg = pol.get("judgment") or {}
        if not hasattr(cfg, "get"):
            continue
        raw_py = str(cfg.get("code_python") or "").strip()
        if raw_py:
            try:
                rx = re.compile(raw_py)
                if all(rx.pattern != r.pattern for r in py_res):
                    py_res.append(rx)
            except re.error:
                pass
        raw_sql = str(cfg.get("code_sql") or "").strip()
        if raw_sql and raw_sql not in sql_pats:
            sql_pats.append(raw_sql)
        h = str(cfg.get("prompt_code_hint") or "").strip()
        if h and h not in hints:
            hints.append(h)
        up = up or str(cfg.get("direction_up") or "").strip()
        down = down or str(cfg.get("direction_down") or "").strip()
        neutral = neutral or str(cfg.get("direction_neutral") or "").strip()
        act = cfg.get("direction_actions") or {}
        if hasattr(act, "items"):
            for k, v in act.items():
                actions.setdefault(str(k), str(v))
    cfg_out = {
        "py": tuple(py_res),
        "sql": tuple(sql_pats),
        "hint": " ".join(hints),
        "up": up or _J_CFG_EMPTY["up"],
        "down": down or _J_CFG_EMPTY["down"],
        "neutral": neutral or _J_CFG_EMPTY["neutral"],
        "actions": actions,
    }
    _J_CFG_CACHE.update(epoch=ep, cfg=cfg_out)
    return cfg_out


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def looks_like_holds(text: str) -> bool:
    """回答里是否出现可能的标的代码（预筛：没命中就不必花一次 LLM）。"""
    return any(rx.search(text or "") for rx in _judgment_cfg().get("py") or ())


def record_judgments(items: Sequence[dict], exec_date: str = "", name: str = "agent",
                     source: str = "agent", ctx: Optional[dict] = None,
                     skip: bool = False) -> Dict[str, Any]:
    """把若干判定写进 `qd_agent_traces`（每只 × T+1/T+3/T+5），进入 T+N 复盘。

    Args:
        items: [{"code","name","expect","verdict","direction","score",
                 "confidence","analysis","factors"}]（只有 code 必需）
        exec_date: 判定所属交易日（YYYY-MM-DD）
        name: 记账名（技能/档位分账名，如 `market-screener@strict`）
        source: 来源标识（`market-screener` / `agent` / ...），写入 data_source
        ctx: 条件分格键（regime / vol_bucket），会并入 factors
        skip: True 时直接跳过（盘中未定稿等），返回 skipped 原因

    Returns:
        {"written": n, "dedup": m} 或 {"written": 0, "skipped"/"error": ...}
    """
    if skip:
        return {"written": 0, "skipped": "调用方要求跳过"}
    if str(os.getenv("QD_JUDGMENT_RECORD", "1")).lower() in ("0", "false", "off"):
        return {"written": 0, "skipped": "QD_JUDGMENT_RECORD 已关闭"}
    if not items:
        return {"written": 0, "skipped": "无判定"}
    try:
        from app.utils.db import get_db_connection
    except Exception as e:
        return {"written": 0, "error": f"db import: {type(e).__name__}: {e}"}

    if not exec_date:
        # 缺省用自然日：非交易日由 evaluator 的交易日历自然跳过，不在这里判断
        from datetime import date
        exec_date = date.today().isoformat()
    base = dict(ctx or {})
    written = 0
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT stock_code, timeframe FROM qd_agent_traces
                WHERE parent_id IS NULL AND name = %s AND exec_date = %s
            """, (name, exec_date))
            seen = set()
            for r in cur.fetchall():
                code = (r.get("stock_code") if isinstance(r, dict) else r[0]) or ""
                tf = (r.get("timeframe") if isinstance(r, dict) else r[1]) or ""
                seen.add((str(code), str(tf)))
            for it in items:
                code = str((it or {}).get("code") or "").strip()
                if not code:
                    continue
                factors = dict(it.get("factors") or {})
                factors.setdefault("expect",
                                   str(it.get("expect") or "either").lower())
                if it.get("verdict"):
                    factors.setdefault("verdict", str(it["verdict"]))
                factors.update({k: v for k, v in base.items() if v})
                direction = str(it.get("direction") or _judgment_cfg()["neutral"])
                for tf in HORIZONS:
                    if (code, tf) in seen:
                        continue
                    # 原文只落**首视界**：evaluator 回评不读 analysis（它只按
                    # timeframe 算成熟日、回填 pnl/correct），3 个视界各存一份
                    # 纯属重复 —— 同一段回答在库里存 3 遍是明确浪费。
                    text = str(it.get("analysis") or "") if tf == HORIZONS[0] else ""
                    cur.execute("""
                        INSERT INTO qd_agent_traces
                          (layer, exec_date, stock_code, stock_name, name, score,
                           direction, action, signal, confidence, timeframe,
                           analysis, factors, status, data_source)
                        VALUES ('chain', %s, %s, %s, %s, %s,
                                %s, %s, %s, %s, %s, %s, %s::jsonb, 'ok', %s)
                    """, (exec_date, code, str(it.get("name") or ""), name,
                          _num(it.get("score")),
                          direction,
                          _judgment_cfg()["actions"].get(direction, "skip"),
                          text[:500], _num(it.get("confidence")), tf,
                          text[:2000],
                          json.dumps(factors, ensure_ascii=False), source))
                    seen.add((code, tf))
                    written += 1
            conn.commit()
    except Exception as e:
        logger.warning("[judgment] 落库失败 source=%s: %s: %s", source,
                       type(e).__name__, e)
        return {"written": written, "error": f"{type(e).__name__}: {e}"}
    return {"written": written, "dedup": len(items) * len(HORIZONS) - written}


# ── 主链路：最终回答 → 标准 JSON（一次 LLM）──────────────────────────────
def _sys_text() -> str:
    """单条抽取 system prompt（代码形态提示来自域卡片 `policy.judgment`）。"""
    hint = _judgment_cfg().get("hint") or "只抽原文明确给出的标的代码；原文没给代码就不要猜；"
    return (
        "你是结构化抽取器。从给定的回答中抽取**明确的标的判断结论**，"
        "输出一个 JSON 对象，不要任何解释。格式：\n"
        '{"picks": [{"code": "600519", "name": "示例名称", "expect": "up",'
        ' "verdict": "机会区", "reason": "一句话依据"}]}\n'
        "规则：\n"
        "· expect 只能是 up（看好/建议买入）、down（回避/风险/看跌）、either（中性）；\n"
        f"· {hint}\n"
        "· verdict 用原文的分档词（如 机会区/观察区/回避/风险），没有就留空；\n"
        "· 最多 10 条，按重要性排序；没有可抽的就返回 {\"picks\": []}。"
    )


def _sanitize_picks(raw: Any) -> List[dict]:
    """LLM 输出 → 合法判定列表。任一条不合规就丢该条（不整体失败）。"""
    picks = raw.get("picks") if isinstance(raw, dict) else raw
    if not isinstance(picks, list):
        return []
    cfg = _judgment_cfg()
    py_res = cfg.get("py") or ()
    if not py_res:
        return []
    out, seen = [], set()
    for p in picks[:10]:
        if not isinstance(p, dict):
            continue
        code = str(p.get("code") or "").strip()
        if not any(rx.fullmatch(code) for rx in py_res) or code in seen:
            continue
        exp = str(p.get("expect") or "either").strip().lower()
        if exp not in _EXPECTS:
            exp = "either"
        seen.add(code)
        out.append({"code": code,
                    "name": str(p.get("name") or "")[:32],
                    "expect": exp,
                    "verdict": str(p.get("verdict") or "")[:16],
                    "direction": {"up": cfg["up"], "down": cfg["down"]}.get(
                        exp, cfg["neutral"]),
                    "analysis": str(p.get("reason") or "")[:200]})
    return out


# ── 盘后批量解析（EvalWorker 调用；多条对话合并成一次 LLM）────────────────
def _sys_batch_text() -> str:
    hint = _judgment_cfg().get("hint") or "只抽原文明确给出的标的代码；原文没给代码就不要猜；"
    return (
        "你是结构化抽取器。下面给出若干条「对话最终回答」，逐条抽取**明确的标的判断结论**。"
        "只输出一个 JSON 对象，不要解释。格式：\n"
        '{"results": [{"id": 123, "picks": [{"code": "600519",'
        ' "name": "示例名称", "expect": "up", "verdict": "机会区", "reason": "一句话"}]}]}\n'
        "规则：\n"
        "· id 必须原样回传（用来对号入座）；\n"
        "· expect 只能是 up（看好/建议买入）、down（回避/风险/看跌）、either（中性）；\n"
        f"· {hint}\n"
        "· verdict 用原文分档词（机会区/观察区/回避/风险…），没有就留空；\n"
        "· 每条最多 10 个 pick；该条没有可抽的就返回 \"picks\": [] —— **每条都要出现**，"
        "漏掉的条会被当成未解析而重复处理。"
    )


def _sanitize_batch(raw: Any, wanted: Sequence[int]) -> Dict[int, List[dict]]:
    """批量输出 → {id: picks}。未返回的 id 不在结果里（调用方自行标记）。"""
    res = raw.get("results") if isinstance(raw, dict) else raw
    out: Dict[int, List[dict]] = {}
    if not isinstance(res, list):
        return out
    want = set(int(x) for x in wanted)
    for r in res:
        if not isinstance(r, dict):
            continue
        try:
            rid = int(r.get("id"))
        except (TypeError, ValueError):
            continue
        if rid not in want:
            continue
        out[rid] = _sanitize_picks(r.get("picks") or [])
    return out


def _env_num(name: str, default, cast=float):
    """env 数值读取（脏值回落默认，不抛）。"""
    raw = os.getenv(name, "")
    if raw in ("", None):
        return default
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return default


def extract_pending(lookback_days: Optional[int] = None,
                    batch: Optional[int] = None,
                    limit: Optional[int] = None,
                    budget_s: Optional[float] = None) -> Dict[str, Any]:
    """盘后：扫「未解析的对话根节点」→ 合并成批 → 一次 LLM 抽判定 → 落库。

    为什么在盘后做（2026-12-21 用户裁定）：
      EvalWorker 本就盘后运行、对实时性无要求。把解析挂在这里，主链路**零额外
      LLM 调用**、用户零感知延迟；多轮对话还能合并进同一次调用，总调用数最少。

    解析对象：`parent_id IS NULL AND stock_code 为空 AND analysis 非空` 的根节点
      —— 这些正是"主链路自己得出结论"的轮次（走技能的轮次已有逐票行）。
    幂等：解析过的根节点会留下 `factors.extracted_from = <root_id>` 的记号行
      （有票则该行是真实判定；无票则是一条 stock_code 为空的标记行），
      故用 `NOT EXISTS` 即可跳过，重复运行不会重复解析。

    Returns:
        {"scanned": n, "batches": k, "written": m, "marked": j,
         "skipped": "..."/"error": "..."}
    """
    # 参数解析：窗口/批量/扫描上限/时间预算全部走 env（不硬编码）
    # 窗口默认 1 天 = 「今日事今日毕」（2026-12-21 用户裁定）：T+1 就是今天统计
    # 昨天，拖到明天再解析会让样本与当时情境脱节。单次处理不完的**按设计丢弃**
    # （样本少一点不影响统计，噪声远大于这个偏差），不做跨日兜底。
    lookback_days = int(lookback_days if lookback_days is not None
                        else _env_num("QD_JUDGMENT_EXTRACT_DAYS", 1, int))
    batch = int(batch if batch is not None
                else _env_num("QD_JUDGMENT_EXTRACT_BATCH", 5, int))
    limit = int(limit if limit is not None
                else _env_num("QD_JUDGMENT_EXTRACT_SCAN", 1000, int))
    budget_s = float(budget_s if budget_s is not None
                     else _env_num("QD_JUDGMENT_EXTRACT_BUDGET_S", 240.0, float))

    if str(os.getenv("QD_JUDGMENT_EXTRACT", "1")).lower() in ("0", "false", "off"):
        return {"scanned": 0, "skipped": "QD_JUDGMENT_EXTRACT 已关闭"}
    _cfg = _judgment_cfg()
    _sql_pats = list(_cfg.get("sql") or ())
    if not (_cfg.get("py") or _sql_pats):
        return {"scanned": 0, "skipped": "no_judgment_code_pattern"}
    _code_cond = ""
    _params_prefix: List[str] = []
    if _sql_pats:
        _code_cond = "AND (" + " OR ".join("t.analysis ~ %s" for _ in _sql_pats) + ")"
        _params_prefix = list(_sql_pats)
    try:
        from app.utils.db import get_db_connection
    except Exception as e:
        return {"scanned": 0, "error": f"db import: {type(e).__name__}: {e}"}

    rows: List[dict] = []
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute(f"""
                SELECT t.id, t.exec_date, t.analysis, t.user_query, t.name,
                        t.factors->'cards_injected' AS cards_injected
                  FROM qd_agent_traces t
                 WHERE t.parent_id IS NULL
                   AND COALESCE(t.stock_code, '') = ''
                   AND COALESCE(t.analysis, '') <> ''
                   -- 预筛：回答里必须出现域卡片声明的代码形状，否则不必花一次 LLM。
                   -- 与 `looks_like_holds` 同口径（SQL 层，避免把大量无关对话读进内存）。
                   {_code_cond}
                   AND t.exec_date >= (CURRENT_DATE - %s::int)
                   AND NOT EXISTS (
                       SELECT 1 FROM qd_agent_traces c
                        WHERE c.factors->>'extracted_from' = t.id::text)
                 ORDER BY t.id
                 LIMIT %s
            """, (*_params_prefix, int(lookback_days), int(limit)))
            for r in cur.fetchall():
                rows.append(dict(r) if isinstance(r, dict)
                            else {"id": r[0], "exec_date": r[1],
                                  "analysis": r[2], "user_query": r[3],
                                  "name": r[4], "cards_injected": r[5]})
            cur.close()
    except Exception as e:
        return {"scanned": 0, "error": f"{type(e).__name__}: {e}"}

    if not rows:
        return {"scanned": 0, "batches": 0, "written": 0, "marked": 0}

    written = marked = batches = truncated = 0
    # 时间预算：允许中途退出，处理不完的直接丢弃（当日事当日毕）。
    # 不跨日重试——隔天再解析的样本与当时情境脱节，留着反而是脏数据。
    deadline = time.time() + budget_s
    step = max(1, int(batch))
    for i in range(0, len(rows), step):
        if time.time() > deadline:
            truncated = len(rows) - i
            logger.info("[judgment] 时间预算（%.0fs）用尽，丢弃剩余 %d 条（当日事当日毕）",
                        budget_s, truncated)
            break
        chunk = rows[i:i + step]
        batches += 1
        parts = []
        for r in chunk:
            parts.append(f"[#{r['id']}] 用户问题：{str(r.get('user_query') or '')[:200]}\n"
                         f"回答正文：\n{str(r.get('analysis') or '')[:6000]}")
        try:
            from ..llm import complete
            resp = complete([
                {"role": "system", "content": _sys_batch_text()},
                {"role": "user", "content": "\n\n---\n\n".join(parts)},
            ])
            text = (resp.content or "").strip()
            text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
            text = re.sub(r"\s*```$", "", text).strip()
            got = _sanitize_batch(json.loads(text), [r["id"] for r in chunk])
        except Exception as e:
            # 单批失败不放弃其他批（下一轮 job 会重试这批：仍未留记号）
            logger.warning("[judgment] 批量解析失败（%d 条，待下轮重试）: %s: %s",
                           len(chunk), type(e).__name__, e)
            continue
        for r in chunk:
            picks = got.get(r["id"]) or []
            day = str(r.get("exec_date") or "")
            name = str(r.get("name") or "agent")
            if picks:
                res = record_judgments(picks, day, name, "agent",
                                       ctx={"extracted_from": r["id"],
                                            # 把原对话生效的卡带到逐票行上，
                                            # 卡片裁判才能按"有无注入"分组对比
                                            "cards_injected": r.get("cards_injected")})
                written += int(res.get("written") or 0)
            else:
                # 无票也要留记号，否则会被反复解析（空话也是结论）
                _mark_only(r["id"], day, name)
            marked += 1
    return {"scanned": len(rows), "batches": batches,
            "written": written, "marked": marked, "truncated": truncated}


def _mark_only(root_id: int, exec_date: str, name: str) -> None:
    """为「解析了但没抽到标的」的根节点写一条标记行（stock_code 为空，不参与回评）。"""
    try:
        from app.utils.db import get_db_connection
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_agent_traces
                  (layer, exec_date, stock_code, name, factors, status, data_source)
                VALUES ('chain', %s, '', %s, %s::jsonb, 'ok', 'agent')
            """, (exec_date, name,
                  json.dumps({"extracted_from": root_id,
                              "extracted_empty": True}, ensure_ascii=False)))
            conn.commit()
    except Exception as e:
        logger.debug("[judgment] 标记行写入失败 root=%s: %s: %s",
                     root_id, type(e).__name__, e)