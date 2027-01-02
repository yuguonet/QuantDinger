# -*- coding: utf-8 -*-
"""finance 域上下文注入块（pack 层，方案 P2-8 落地，2026-12-15）。

**平移契约**：由 `qd_service.py` 五个注入块原地迁来——实现一字不改（触发条件/
文案/block_dict 口径全冻结），服务层只留编排（prefetch 消费点不变，签名同名 wrapper
转发）。注入块：
  · `_pup_inject_block`       冻结基线当日 P(T+1涨) 标定概率（C3P p_base_of）
  · `_market_today_facts_block` 今日市场事实（涨停池/炸板率触发）
  · `_market_rules_block`     制度宪法层（静态 market_rules.md + 可选今日事实）
  · `_finance_discipline_block` 域纪律层（finance_discipline.md）
  · `_analysis_method_block`  分析方法层（analysis_method.md，正面推理脚手架）
  · `_prob_contract_block`    概率契约文本（T+N 三档）
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Tuple

from ...log import logger

_PACK_DIR = Path(__file__).resolve().parent


def _prompts_path(name: str) -> Path:
    """域提示词路径——第 3 步落地：md 已迁本 pack prompts/，默认直接读 pack；
    env `QD_PROMPTS_BASE_DIR` 覆盖语义不变（绝对路径优先）。
    与 qd_service 原 `_prompts_path` 同款 env 语义（平移）。"""
    base = os.getenv("QD_PROMPTS_BASE_DIR", "").strip()
    if base:
        return Path(base) / name
    return _PACK_DIR / "prompts" / name


def _load_market_rules_text() -> str:
    """拔插化宪法层:读 prompts/market_rules.md,缺失/失败 fail-open 回空串并 warn。"""
    try:
        here = _prompts_path("market_rules.md")
        txt = here.read_text(encoding="utf-8").strip()
        if not txt:
            logger.warning("[market_rules] prompts/market_rules.md 为空,宪法层未注入")
            return ""
        return txt
    except Exception as e:
        logger.warning("[market_rules] 宪法层加载失败(fail-open): %s", e)
        return ""


_MARKET_RULES_TEXT = _load_market_rules_text()


def _pup_inject_block(entity_code: str) -> str:
    """冻结基线 P(T+N涨) 三档注入块（T+1/T+3/T+5）；env 关或取不到均返回空串。

    概率源固定 `app.watchlist.predict`（C3P `p_base_of(code, horizon)`）——当前
    pred_weights.json 无 horizon_N 键 ⇒ **全部用冻结 T+1 标定系数**（horizon≠1 重标
    实测过拟合：训练 0.65/验证 0.44；冻结系数跨 horizon 泛化可信：T+3 验证 AUC 0.68，
    同窗对比实测）。若未来重标写入 horizon_N 键，predict_next_day 会按其覆盖（持锁 +
    try/finally 还原）——但那已不是当前验证口径。
    只认单标的（多标的会触发抽取器的 P() 全文唯一约束）。
    """
    if (os.getenv("QD_INJECT_P_UP") or "").strip() not in ("1", "true", "True"):
        return ""
    code = str(entity_code or "").strip()
    if not re.fullmatch(r"\d{6}", code):
        return ""
    try:
        # pack 出站端口（P1-7 依赖面铁律）：不直接反向 import chain。
        from ..host import probability_base as p_base_of, probability_caliber
        src = probability_caliber("calibrated(冻结T+1系数)")
        _blocks = []
        for _hz, _label in ((1, "T+1"), (3, "T+3"), (5, "T+5")):
            try:
                _p = p_base_of(code, horizon=_hz)
            except Exception:
                _p = None
            if _p is None or not (0.0 <= float(_p) <= 1.0):
                continue
            _pt = "%.3f" % float(_p)
            _blocks.append(
                "- %s 的冻结基线标定 P(%s涨)=%s（口径=%s，基准=决策当日；"
                "horizon 语义：T+1=次日，T+3/T+5=持有期兑现）" % (code, _label, _pt, src))
        if not _blocks:
            return ""
        # P1-6 A档（同条件历史兑现率——该标的 T+1 direction claim 的 hit/miss 统计）
        _hit_rate = ""
        try:
            from app.utils.db import get_db_connection
            with get_db_connection() as _conn:
                _cur = _conn.cursor()
                _cur.execute("""
                    SELECT count(*) FILTER (WHERE o.verdict = 'hit') AS hits,
                           count(*) FILTER (WHERE o.verdict IN ('miss','partial')) AS misses
                      FROM qd_agent_claims c
                      JOIN qd_agent_evaluation_outcomes o ON o.claim_id = c.id
                     WHERE c.subject = %s AND c.claim_type = 'direction'
                """, (code,))
                _r = _cur.fetchone()
                _h = int((_r or {}).get("hits") or 0)
                _m = int((_r or {}).get("misses") or 0)
                if _h + _m >= 3:
                    _hit_rate = ("同条件历史兑现率（T+1 看多结论）：命中 %d/%d（%.0f%%）——"
                                 "历史兑现参考，与标定概率同口径。"
                                 % (_h, _h + _m, 100.0 * _h / (_h + _m)))
        except Exception:
            pass
        _base = ("[标定概率参考]\n" + "\n".join(_blocks) +
                  ("\n" + _hit_rate if _hit_rate else "") + "\n" + (
                    "- 结论给出方向判断时，T+1/T+3/T+5 任一层可引用对应档概率；"
                    "看空/中性不写概率值（p_up 是涨概率，不等价于看空把握）。"
                ))
        return _base
    except Exception as e:
        logger.debug("[p_up注入] 冻结基线取数失败(fail-open): %s", type(e).__name__)
        return ""


def _market_today_facts_block() -> str:
    """R4 完整版:今日市场事实段(制度必背宪法层的"今日层")。

    调用 trading_calendar 拿日期/星期 + market_flow 区的 stock_rank(view="limit") 拿涨停池/炸板池计数,
    触发条件(涨停 > 50 或炸板率 > 0.3)追加"事实段"——失败 fail-open 返回空串,
    不影响静态层。炸板率分母口径定死为 zt + broken(避免除以零)。
    """
    try:
        from app.utils.trading_calendar import current_data_day, is_trading_day
        # 2026-12-14（约束 #4 修正）：走注册表标准执行面（与 Agent/技能同管线），
        # 不再 from-import 绑模块路径——后者绕注册表，工具原地改名/下架时炸此处。
        # 2026-12-19（P1-7）：执行入口收口到 pack 出站端口 `host.run_registered_tool`
        # （端口层持有 ToolProvider/FnToolAdapter，pack 不再碰 tools 私有模块）。
        from ..host import run_registered_tool

        date_eff = current_data_day()
        if not is_trading_day(date_eff):
            return ""
        out = run_registered_tool("stock_rank", {"view": "limit", "date": date_eff},
                                  domain="finance")
        pool = out.get("output") if isinstance(out, dict) else out
        if not isinstance(pool, dict):
            pool = {}
        zt = int((pool.get("zt") or {}).get("count") or 0)
        broken = int((pool.get("broken") or {}).get("count") or 0)
        if zt + broken == 0:
            return ""
        broken_rate = round(broken / (zt + broken), 4) if (zt + broken) else None
        # 触发门控:涨停 > 50 或炸板率 > 0.3 才追加事实段(不触发即保持纯静态)
        if zt <= 50 and (broken_rate is None or broken_rate <= 0.3):
            return ""
        weekday_zh = "一二三四五六日"[__import__("datetime").datetime.strptime(date_eff, "%Y-%m-%d").weekday()]
        return (
            "\n[今日市场事实]\n"
            f"- 交易日 {date_eff}(周{weekday_zh});涨停 {zt} 家、炸板 {broken} 家、"
            f"炸板率 {broken_rate}。"
            "- 该段为原生数据,非推算;结论引用时按数字纪律标注来源。"
        )
    except Exception as e:
        logger.debug("[market_rules.facts] 今日事实层失败(fail-open): %s", type(e).__name__)
        return ""


def _market_rules_block(domain: str = "", date: str = "") -> str:
    """R4: A股硬约束板块注入块(制度必背宪法层)。

    与 _pup_inject_block 完全同构:Python 算指标→若触发注一段文本,
    fail-open 任何异常返回空串。

    env 语义(P2-11 升级为"层选择"):
      - 缺省/ static : 仅静态制度层(默认)
      - full         : 静态 + 今日事实(涨停池/炸板率触发)
      - off / 0/false: 整块关(热回滚)

    触发:domain=="finance"。date 入参保留(向后兼容)但实际以 current_data_day 为准。
    """
    _flag = (os.getenv("QD_MARKET_RULES_INJECT") or "").strip().lower()
    if _flag in ("0", "false", "off"):
        return ""
    dom = str(domain or "").strip().lower()
    if dom != "finance":
        return ""
    try:
        out = [_MARKET_RULES_TEXT]
        if _flag in ("full", "facts", "1", "true"):
            _facts = _market_today_facts_block()
            if _facts:
                out.append(_facts)
        return "\n".join(out)
    except Exception as e:
        logger.debug("[market_rules] 注入失败(fail-open): %s", type(e).__name__)
        return ""


# 四类概率不可混用规则（2027-01-01）。
# ★ pack 不得反向 import 消费层 chain（pack_lint deps 规则），故此处内联一份文本；
#   真源在 chain/probability_semantics.NON_MIXING_RULES，一致性由
#   tests/test_factors_expect_20270101.py 守卫（改了那边忘了这边会红）。
_NON_MIXING_RULES = (
    "工具概率 > LLM 研判：同段落同时出现时以工具概率为准，LLM 把握度仅作参考",
    "尾部概率 ≠ 上涨概率：tail_event 不可当成 direction 用",
    "条件概率必须带条件：CONDITIONAL 引用必须说明「在 X 条件下」，不得裸用数值",
    "仅 CALIBRATED 进 Brier：tail_event 暂无评估回路（不进方向 Brier、也不参与胜负判定），"
    "heuristic_confidence 不计分",
)

_PROB_CONTRACT_TEXT = (
    "[预测概率契约]\n"
    "- 个股/指数的涨跌判断按 T+1 / T+3 / T+5 三档分别给方向，写成"
    "「T+1看多(把握65%)」：周期在前、方向词居中、把握度括注在后；\n"
    "- 某档无方向写中性/证据不足/未知，不附把握度。\n"
    "- 把握度是你对该档结论的概率估计（0~100 整数），不是行情数字。\n"
    "- 工具返回过 T+1 上涨概率时，在结论段原样写一次「P(T+1涨)=0.62」；"
    "- 没给就不写，禁止自拟标定分。\n"
    + "".join("- 概率不可混用：%s\n" % r for r in _NON_MIXING_RULES)
)


def _load_finance_discipline_text() -> str:
    """拔插化金融域纪律:读 prompts/finance_discipline.md,失败 fail-open 回空串并 warn。
    P2-9：路径走 _prompts_path（pack 搬迁就绪）。"""
    try:
        here = _prompts_path("finance_discipline.md")
        txt = here.read_text(encoding="utf-8").strip()
        if not txt:
            logger.warning("[finance_discipline] prompts/finance_discipline.md 为空,域纪律层未注入")
            return ""
        return txt
    except Exception as e:
        logger.warning("[finance_discipline] 域纪律层加载失败(fail-open): %s", e)
        return ""


_FINANCE_DISCIPLINE_TEXT = _load_finance_discipline_text()


def _finance_discipline_block(domain: str = "") -> str:
    """金融域纪律注入块(域纪律层,纯文本无依赖)。

    与 _market_rules_block 完全同构:domain 门控 + fail-open 空串返回。
    承接 qd_system.txt 迁出的金融纪律(交易确认/排序势/资金定性/数据口径/数值验证/
    数据幻象)，qd_system 只留跨域通用骨架(2026-12-20 拆分)。
    """
    _flag = (os.getenv("QD_FINANCE_DISCIPLINE_INJECT") or "").strip().lower()
    if _flag in ("0", "false", "off"):
        return ""
    dom = str(domain or "").strip().lower()
    if dom != "finance":
        return ""
    return _FINANCE_DISCIPLINE_TEXT


def _load_analysis_method_text() -> str:
    """拔插化金融域分析方法:读 prompts/analysis_method.md,失败 fail-open 回空串并 warn。
    与 _load_finance_discipline_text 同构（pack prompts/ 读取）。"""
    try:
        here = _prompts_path("analysis_method.md")
        txt = here.read_text(encoding="utf-8").strip()
        if not txt:
            logger.warning("[analysis_method] prompts/analysis_method.md 为空,分析方法层未注入")
            return ""
        return txt
    except Exception as e:
        logger.warning("[analysis_method] 分析方法层加载失败(fail-open): %s", e)
        return ""


_ANALYSIS_METHOD_TEXT = _load_analysis_method_text()


def _analysis_method_block(domain: str = "") -> str:
    """金融域分析方法注入块（正面推理脚手架，T1 提智·2027-01-01）。

    与 _finance_discipline_block 完全同构：domain 门控 + env 可关 + fail-open 空串返回。
    职责分工：纪律层（finance_discipline.md）管"不许做什么"（禁令/取证契约/数值口径），
    本层管"该怎么想"（假设驱动/多空对照/基率/口径先行）——正面引导，与禁令互补。
    仅 finance 域注入；code 等域不接收——域专属推理脚手架不得污染全局 system prompt
    （约束 2/15：域内容只在拔插点；2027-01-01 自 qd_system.txt 迁回，纠正放全局的错误）。
    """
    _flag = (os.getenv("QD_ANALYSIS_METHOD_INJECT") or "").strip().lower()
    if _flag in ("0", "false", "off"):
        return ""
    dom = str(domain or "").strip().lower()
    if dom != "finance":
        return ""
    return _ANALYSIS_METHOD_TEXT


def _prob_contract_block() -> Tuple[str, dict]:
    """概率契约块(纯文本,无依赖)。

    与 _market_rules_block / _pup_inject_block 完全同构:
    单入单出 + block_dict + fail-open 空串返回。
    """
    try:
        return _PROB_CONTRACT_TEXT, {
            "kind": "prob_contract", "injected": True,
            "chars": len(_PROB_CONTRACT_TEXT),
            "reason": "概率契约文本",
        }
    except Exception as e:
        logger.debug("[prob_contract] 注入失败(fail-open): %s", type(e).__name__)
        return "", {}
