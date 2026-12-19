# -*- coding: utf-8 -*-
"""chain/skill_brewer.py — 技能酿造器（2026-09-18，用户方案）

思路：高频且回测验证效果好的节点树（qd_agent_traces），周期性由 LLM 编译成
SKILL.md（auto- 前缀目录），下次同类问题 planner 优先技能调用——
"用数据库代替 Hermes 的 Skill 固化，回测 = 给编排 Skill 打分"。

与 path_cache/模板短路路线的取舍：本路线复用已接线的 skill 全链
（planner 语义选择 → SKILL.md body 注入 → skill_tools 白名单 →
qd_agent_weights layer='skill' 打分），无需键匹配与短路逻辑。

提示词：prompts/skill_brew.txt（领域无关——技能机制是通用机制，酿造器
不假设轨迹所属领域；签名清单/低权重规避经占位符注入）。

易错点：
  - 生成的 SKILL.md 必须符合 frontmatter 契约
    （name/description + metadata.version/tags/tools），否则 _scan_markdown 解析失败静默丢弃；
  - tools 白名单真实性：LLM 从日志推断工具名可能编造——写盘前与 provider
    注册表求交集剔除（不存在的名字 = 执行期必踩坑）；
  - 幂等：chain 已有 auto- skill 则跳过（避免重复酿造）；人工编辑过的 auto- 技能
    （文件含 "human-edited" 标记）永不覆盖；
  - LLM 输出可能裹 markdown 代码围栏，需剥离后再写盘；
  - QDLLM.generate 只收 ChatMessage 对象（dict 无 to_dict）；事件循环内调用
    asyncio.run 会抛——本模块仅同步上下文使用。
"""
from __future__ import annotations
from ..paths import AGENT_ROOT, backend_root

import functools
import logging
import os
import re
import shutil
from datetime import date
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

from ..skill_state import skill_registry as sr   # 阶段 1：身份/门禁/发布/登记单一真源

_SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"
_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "skill_brew.txt"
_AUTO_PREFIX = "auto-"
_HUMAN_EDITED_MARK = "human-edited"
_BREW_TEMPLATE: Optional[str] = None


# 酿造/修订并发锁 + 版本历史（提智 0.4）
_BREW_LOCK_NAME = "skill_brew_revise"
_BREW_LOCK_TTL = 1800          # 租约秒数：LLM 修订可耗数分钟；崩溃留锁由 TTL 过期自愈
BREW_BAK_KEEP = 5              # .bak 归档保留份数（护栏 3 单版本 → 轮转历史）


def _brew_locked(locked_result):
    """酿造/修订并发锁装饰器：eval worker 与手动入口两进程互斥（同写 SKILL.md/状态行）。"""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            from .store import acquire_run_lock, release_run_lock
            if not acquire_run_lock(_BREW_LOCK_NAME, _BREW_LOCK_TTL):
                logger.warning("[Brewer] %s 正被其他进程持有（eval worker 与手动入口并发？）→ 本次跳过",
                               _BREW_LOCK_NAME)
                return locked_result
            try:
                return fn(*args, **kwargs)
            finally:
                release_run_lock(_BREW_LOCK_NAME)
        return wrapper
    return deco


def _snapshot_bak(skill_path: Path) -> None:
    """护栏 3 升级（2026-09-24）：.bak 从单版本改轮转归档（保留 BREW_BAK_KEEP 份）。

    同时维护 `SKILL.md.bak`（永远=最新一份，兼容旧回滚习惯）。
    """
    import time as _time
    ts = _time.strftime("%Y%m%d-%H%M%S")
    shutil.copyfile(skill_path, skill_path.with_suffix(".md.bak"))
    # 同秒多次修订时循环找唯一名（实现鲁棒性：归档不得互相覆盖）
    archive, _i = skill_path.parent / f"SKILL.md.bak.{ts}", 1
    while archive.exists():
        _i += 1
        archive = skill_path.parent / f"SKILL.md.bak.{ts}.{_i}"
    shutil.copyfile(skill_path, archive)
    olds = sorted(skill_path.parent.glob("SKILL.md.bak.*"))
    for old in olds[:-BREW_BAK_KEEP]:
        try:
            old.unlink()
        except OSError:
            pass


def _compose_skill_doc(header: str, skmd: str) -> str:
    """把溯源注释插到 frontmatter 之后（B3：注释在最前会导致元数据解析全空）。"""
    s = (skmd or "").lstrip("\ufeff \t\r\n")
    if s.startswith("---"):
        parts = s.split("---", 2)
        if len(parts) >= 3:
            return "---" + parts[1] + "---\n" + header + parts[2].lstrip("\n") + "\n"
    return header + (skmd or "") + "\n"


def _load_pre_weight(skill_path: Path):
    """从 SKILL.md 头部读修订前权重（`pre_weight=X.XX`，0.4c 回归自愈判据）。"""
    try:
        text = skill_path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"pre_weight=([\d.]+)", text)
        return float(m.group(1)) if m else None
    except Exception:
        return None


def _restore_latest_bak(skill_path: Path) -> bool:
    """修订回归自愈（0.4c）：还原最新 .bak 归档。成功 True。"""
    archives = sorted(skill_path.parent.glob("SKILL.md.bak.*"))
    latest = archives[-1] if archives else skill_path.with_suffix(".md.bak")
    try:
        shutil.copyfile(latest, skill_path)
        logger.error("[Brewer] 已从 %s 还原 %s", latest.name, skill_path.parent.name)
        return True
    except Exception as e:
        logger.error("[Brewer] .bak 还原失败: %s", e)
        return False


def _load_brew_template() -> str:
    """读取酿造提示词模板（模块级缓存）。缺失时抛错——模板是酿造的必要输入。"""
    global _BREW_TEMPLATE
    if _BREW_TEMPLATE is None:
        _BREW_TEMPLATE = _PROMPT_PATH.read_text(encoding="utf-8")
    return _BREW_TEMPLATE


def _strip_code_fence(text: str) -> str:
    """剥离 LLM 输出可能包裹的 markdown 代码围栏。"""
    m = re.search(r"```(?:markdown|md|yaml)?\s*\n(.*?)\n```\s*$", text.strip(), re.S)
    return m.group(1) if m else text.strip()


def _extract_frontmatter_tools(skmd: str) -> list:
    """从 SKILL.md frontmatter 提取 tools 列表（用于真实性校验）。

    2026-10-19 阶段 1：实现下沉 `skill_registry.extract_frontmatter_tools`（单一真源），
    本名保留为薄包装（既有调用点/测试不变）。
    """
    return sr.extract_frontmatter_tools(skmd)


# 元工具/沙箱内置：始终在场，写进 skill tools 白名单只是噪音（LLM 从日志推断时
# 常把 list_tools/search_tools 混进来——它们是"查工具的工具"，不是数据能力）。
# （·D-11 下沉）原为硬编码集合，违反"阈值/口径走 env 或配置层"红线
# ⇒ 改为 `QD_META_TOOLS`（逗号分隔）可配，默认沿用原 6 个。
# （·阶段 1）实现再下沉 `skill_registry.meta_tools`（单一真源，门禁与
# 酿造共用）；本名保留为薄包装。
_META_TOOLS_DEFAULT = sr._META_TOOLS_DEFAULT


def _meta_tools() -> frozenset:
    """写盘前要剔除的"元工具"名单（QD_META_TOOLS，逗号分隔；空=未配置=回落默认）。

    ⚠ 空 env 回落**默认**而不是空集：空集会让元工具名写进 SKILL.md 的 tools
    白名单（噪音，且诱导 planner 去"调用"查工具的工具）。
    """
    return sr.meta_tools()


def _validate_tools(skmd: str, provider) -> str:
    """tools 白名单真实性校验：剔除编造名 + 元工具，并告警。

    LLM 从 Execution logs 推断工具名可能编造；写死不存在的名字 = 执行期必踩坑。
    写回时**保留原有写法**（legacy `[a, b]` 维持方括号，规范 `a, b` 维持逗号串）。

    2026-10-19 阶段 1：实现下沉 `skill_registry.strip_unknown_tools`（单一真源，
    与发布门禁同一函数——避免"酿造剔一套、门禁认一套"的双口径）。
    """
    if provider is None:
        return skmd
    valid = set(provider.get_tool_names()) - _meta_tools()
    before = _extract_frontmatter_tools(skmd)
    fixed = sr.strip_unknown_tools(skmd, valid)
    after = set(sr.extract_frontmatter_tools(fixed))
    bad = [t for t in before if t not in after]
    if bad:
        logger.warning("[Brewer] 剔除编造的工具名（不在 provider 注册表）: %s", bad)
    return fixed


def _is_human_edited(text: str) -> bool:
    """人工接管判定（2026-09-30 修）：模板自带文案里就含 "human-edited 后请去除…"
    ——直接 `in` 匹配恒真（日志永远报“人工编辑=True”）。只认真正的接管标记。"""
    return bool(re.search(re.escape(_HUMAN_EDITED_MARK) + r"(?!\s*后请去除)", text or ""))


def _skill_dir_exists_for(chain_name: str) -> Optional[str]:
    """幂等检查：溯源注释含 chain=<name> 的技能已存在 → 返回目录名。

    2026-09-30 两处收严：
      - 扫描范围扩到全部技能目录（人工去掉 auto- 前缀接管后不得再触发重酿，
        否则同一链会多出一个 auto- 复制品与人写版并存）；
      - 匹配加词边界（防子串误报：chain=stock+analyze 不得命中 stock+analyze+foo）。
    """
    if not _SKILLS_DIR.exists() or not chain_name:
        return None
    pat = re.compile(r"chain=" + re.escape(chain_name) + r"(?![+a-z0-9_])")
    for d in sorted(_SKILLS_DIR.iterdir()):
        if not d.is_dir() or d.name.startswith("_") or d.name == "__pycache__":
            continue
        md = d / "SKILL.md"
        if not md.exists():
            continue
        text = md.read_text(encoding="utf-8", errors="replace")
        if pat.search(text):
            logger.info("[Brewer] chain=%s 已有 %s（人工编辑=%s），跳过",
                        chain_name, d.name, _is_human_edited(text))
            return d.name
    return None


def _generic_violation(skmd: str, sample_name: str = "") -> list:
    """通用性违规清单（2026-09-30 提智扩展）：实体码 + 标的名称双维度。

    名称级检查：LLM 不写代码却写“贵州茅台”同样绑定单股——样本 root 的
    stock_name 命中产物即违规（名称 ≥2 字才检查，防单字误伤）。

    2026-10-19 阶段 1：实现下沉 `skill_registry.generic_violations`（单一真源）。
    """
    return sr.generic_violations(skmd, sample_name)


# brew 触发  常量（重设计 §2.5，；S6：字面量 → 命名常量）
# 姊妹常量在 chain/store.py 顶部：BREW_MIN_SIGNAL / BREW_WIN_RATE_FLOOR /
# BREW_CONFIDENCE_CAP（信号通道门槛）。批 4 计划统一迁至 chain/constants.py。
BREW_FAIL_COOLDOWN = 3      # 连续失败达到该值 → 冷却跳过（通道 3）
BREW_FALLBACK_DAYS = 7      # 距上次尝试达到该天数 → 兜底重试（通道 2）


@_brew_locked(locked_result=[])
def brew_skills(min_runs: int = 5, limit: int = 3, trigger: str = "auto") -> list:
    """酿造主入口：筛候选 → 逐链 LLM 编译 → 写 skills/auto-*/SKILL.md。

    触发分派（重设计 §2.5，2026-09-19）：
      trigger="auto"   → 混合四通道：信号就绪（query_brew_ready）立即酿；
                         案例聚类信号④（plan_digest 聚类 ≥3 次且 correct 率高，
                         2026-09-24 提智 T1，前置=0.3 状态机四修已完成）；
                         兜底（brew_state 距上次尝试 ≥7 天且 runs 达标）；
                         冷却（连续失败 ≥3 → 静默）
      trigger="manual" → 原 query_brew_candidates 全量门槛（手动入口语义不变）

    Args:
        min_runs: 酿造候选的最小 run 数。
        limit: 单轮最多酿造几个技能。
        trigger: auto=混合信号触发；manual=手动全量门槛。

    Returns:
        酿造结果列表 [{"chain_name", "status", ...}]，失败项带 error。
    """
    from .store import query_brew_candidates, query_brew_ready, get_run_tree_digest, get_tool_weights, get_brew_states, set_brew_state

    _today = date.today()
    states = {s["chain_name"]: s for s in get_brew_states()} if trigger == "auto" else {}

    if trigger == "auto":
        # 通道 1：信号就绪（无视 last_brew_date——信号达标即酿）
        ready = query_brew_ready(limit=limit)
        # 通道 2：兜底（距上次尝试 ≥ BREW_FALLBACK_DAYS）；通道 3：冷却过滤
        fallback = query_brew_candidates(min_runs=min_runs, limit=limit)
        candidates, seen = [], set()
        for c in ready:
            name = c["chain_name"]
            s = states.get(name, {})
            if s.get("fail_streak", 0) >= BREW_FAIL_COOLDOWN:
                logger.info("[Brewer] %s 冷却中（连续失败 %d），跳过", name, s["fail_streak"])
                continue
            if name not in seen:
                c["_channel"] = "signal"
                candidates.append(c)
                seen.add(name)
        for c in fallback:
            name = c["chain_name"]
            if name in seen:
                continue
            s = states.get(name, {})
            if s.get("fail_streak", 0) >= BREW_FAIL_COOLDOWN:
                continue
            last = s.get("last_brew_date")
            if last and (_today - last).days < BREW_FALLBACK_DAYS:
                continue
            c["_channel"] = "fallback"
            candidates.append(c)
            seen.add(name)
        # 通道 3：案例聚类信号④（T1）——案例库攒两周就能看出的高频模式，
        # 不必等技能统计跑起来（用户方案："更早的观察窗口"）。语义对齐通道 1（信号达标
        # 即酿，不看 last_brew_date），但同样受冷却门约束。fail-open：案例库不可用=通道缺席。
        try:
            from ..utils.case_memory import query_brew_case_signals
            for c in query_brew_case_signals(limit=limit):
                name = c.get("chain_name")
                if not name or name in seen:
                    continue
                s = states.get(name, {})
                if s.get("fail_streak", 0) >= BREW_FAIL_COOLDOWN:
                    continue
                c["_channel"] = "case"
                candidates.append(c)
                seen.add(name)
        except Exception as e:
            logger.warning("[Brewer] 案例聚类信号④查询跳过（不影响其他通道）: %s", e)
        candidates = candidates[:limit]
    else:
        candidates = query_brew_candidates(min_runs=min_runs, limit=limit)

    if not candidates:
        logger.info("[Brewer] 无酿造候选（trigger=%s）", trigger)
        return []

    # 原先这里要"优先复用主 agent 的 LLM 实例"，因为旧 create_llm()
    # 的 auto 解析链跟主 agent 不一致（实测 fallback 到不存在的模型 → 400）。
    # 统一出口 `app.agent.llm` 后 provider/model 只有一套解析逻辑，不存在两套
    # 解析链打架的问题，这段也就没有存在理由了 —— LLM 在真正调用处按需取。

    # 工具质量上下文（领域无关：签名清单=全 provider；低权重名单=回测统计）
    provider = None
    signatures = "（不可用）"
    low_tools = "（无数据）"
    try:
        from ..tools._base import ToolProvider
        # ★  修：原来 get_default() 为 None 时自建 provider 且把
        #   package_prefix 硬编码成 "tools"（sys.path 时代写法）——生产模式顶层无 tools
        #   模块 ⇒ 扫描全失败、注册表为空 ⇒ 签名清单"不可用"，且 _validate_tools
        #   会把 LLM 输出的工具名全部当"编造"摘除（酿酒质量静默降级）。
        #   统一走 get_or_build()：前缀从 __module__ 推导，无默认 provider 时
        #   自建并缓存（与主工具面同一份）。
        provider = ToolProvider.get_or_build()
        if provider:
            from ..utils.prescan import prescan_tools
            signatures = prescan_tools(provider, limit=40, query="")
        from .store import get_tool_weights as _gtw
        weights = _gtw()
        # S5：阈值改用模块常量 LOW_WEIGHT_THRESHOLD（单一事实源），
        # 与 task_agent.py plan 提示处同源。「工具差」三源口径不同
        # （熔断=连续失败/权重=回测胜率/此处=低胜率名单）。
        low = sorted(n for n, w in weights.items() if w < LOW_WEIGHT_THRESHOLD)
        low_tools = ", ".join(low[:15]) if low else "（暂无低权重工具）"
    except Exception as e:
        logger.warning("[Brewer] 工具质量上下文获取失败（继续酿造）: %s", e)

    template = _load_brew_template()
    results = []
    for cand in candidates:
        # 链名归一：实体码链（stock+analyze+600929）与同构链合并，
        # skill 命名词根不得携带标的标识——否则每只股票各酿一个技能。
        from ..domain_registry import normalize_chain_name
        chain_name = normalize_chain_name(str(cand.get("chain_name") or ""))
        if not chain_name:
            results.append({"chain_name": cand.get("chain_name"), "status": "bad_chain"})
            continue
        existing = _skill_dir_exists_for(chain_name)
        if existing:
            results.append({"chain_name": chain_name, "status": "exists", "skill_dir": existing})
            continue

        digest = None
        try:
            digest = get_run_tree_digest(cand["sample_root_id"])
        except Exception as e:
            logger.warning("[Brewer] 轨迹摘要失败 chain=%s: %s", chain_name, e)
        if not digest:
            results.append({"chain_name": chain_name, "status": "no_digest"})
            continue

        skill_name = _AUTO_PREFIX + re.sub(r"[^a-z0-9]+", "-", chain_name.lower()).strip("-")
        steps_txt = "\n".join(
            f"  - [{s['status']}] {s['step']}: {s['log']}" for s in digest.get("steps", []))
        prompt = template.format(
            chain_name=chain_name,
            user_query=digest.get("user_query", ""),
            plan=digest.get("plan", "") or "（无）",
            signatures=signatures,
            low_weight_tools=low_tools,
            steps=steps_txt or "（无步骤记录）",
            skill_name=skill_name,
        )
        try:
            # 旧实现用 asyncio.run 包 async generate，因此**不能在
            # 事件循环内**调用（RuntimeError → 记 llm_error 跳过）。统一出口是同步
            # `complete()`，这个限制消失：酿造现在在 eval worker 线程和事件循环里
            # 都能跑，不再因为上下文而静默跳过。
            from ..llm import complete
            resp = complete([
                {"role": "system", "content": _ENGINEER_SYS["brew_system"]},
                {"role": "user", "content": prompt},
            ])
            skmd = _strip_code_fence(resp.content or "")
        except Exception as e:
            logger.warning("[Brewer] LLM 编译失败 chain=%s: %s", chain_name, e)
            results.append({"chain_name": chain_name, "status": "llm_error", "error": str(e)})
            continue

        if "name:" not in skmd or "description:" not in skmd:
            results.append({"chain_name": chain_name, "status": "bad_format"})
            continue

        # 通用性质量门（提智扩展）：产物含六位实体码**或样本标的名称**
        # → 带提醒重酿一次；仍违规则丢弃不落盘（宁可不酿，也不固化绑定单股的技能）。
        _sample_name = str((digest or {}).get("stock_name") or "").strip()
        bad_codes = _generic_violation(skmd, _sample_name)
        if bad_codes:
            logger.warning("[Brewer] chain=%s 编译产物违反泛化（%s），带提醒重酿一次",
                           chain_name, bad_codes[:3])
            try:
                from ..llm import complete
                resp = complete([
                    {"role": "system", "content": _ENGINEER_SYS["brew_system"]},
                    {"role": "user", "content": prompt +
                        "\n\n" + _ENGINEER_SYS["generic_retry_suffix"].strip()},
                ])
                skmd = _strip_code_fence(resp.content or "")
            except Exception as e:
                logger.warning("[Brewer] 重酿失败 chain=%s: %s", chain_name, e)
            bad_codes = _generic_violation(skmd, _sample_name)
            if bad_codes:
                results.append({"chain_name": chain_name, "status": "not_generic",
                                "refs": bad_codes[:5]})
                continue

        # 目录名由代码决定（不信任 LLM 输出的 name——它可能改前缀/连字符风格）；
        # frontmatter 里的 name 仅作展示，_scan_markdown 的 display 映射会兜住。
        final_name = skill_name

        # 容量门（§4.3/§15.1， 阶段 1）
        # 达上限 ⇒ 新候选转待审队列：不覆盖、不删除、不改写存量技能。
        if not sr.capacity_available():
            logger.info("[Brewer] 自动技能容量已满（cap=%d）⇒ chain=%s 转待审，不覆盖存量",
                        sr.auto_skill_cap(), chain_name)
            results.append({"chain_name": chain_name, "status": "capacity_deferred",
                            "cap": sr.auto_skill_cap()})
            continue

        # 生成验证关卡（§7， 阶段 1）
        # 格式 → 契约（工具真实性剔除，既有语义由此接管）→ 通用性 → 近重复；
        # 任一硬失败 ⇒ 不落盘（上方的泛化重试/格式预检保留为"带提醒重酿一次"的
        # 触发判据，本门禁是发布的最终裁决）。
        try:
            from ..skills_adapter import QDSkillAdapter
            active_infos = QDSkillAdapter().list_skills()
        except Exception as e:
            logger.debug("[Brewer] active 技能清单获取失败（跳过去重门，fail-open）: %s", e)
            active_infos = None
        gate = sr.validate_gates(
            skmd, skill_id=final_name,
            provider_tools=(provider.get_tool_names() if provider is not None else None),
            sample_name=_sample_name, active_infos=active_infos)
        if not gate.ok:
            logger.info("[Brewer] chain=%s 门禁未过（%s）: %s",
                        chain_name, gate.status, gate.issues[:3])
            results.append({"chain_name": chain_name, "status": gate.status,
                            "issues": gate.issues[:5]})
            continue
        skmd = gate.skmd

        skill_dir = _SKILLS_DIR / final_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        header = (f"<!-- auto-brewed {date.today().isoformat()} from root_id="
                  f"{cand['sample_root_id']} chain={chain_name} | "
                  f"{_HUMAN_EDITED_MARK} 后请去除 auto- 前缀接管 -->\n")
        # B3：溯源注释放 frontmatter 之后，保证 _parse_skill_md 能读到 name/description/tools
        doc = _compose_skill_doc(header, skmd)
        # 事务性发布（§7.6）：staging + 原子替换，失败不留半发布状态
        sr.publish_skill_doc(skill_dir / "SKILL.md", doc)
        # 版本登记（§4.1：内容摘要版本 ID；fail-soft，DB 不可用不挡发布）
        version = sr.content_digest(doc)
        sr.register_version(
            skill_id=final_name, version=version,
            description=gate.description, facets=gate.facets,
            declared_tools=gate.declared_tools,
            body_uri=str(skill_dir / "SKILL.md"),
            validation_state="validated", validation_report=gate.report,
            source_chain=chain_name, semver=sr.frontmatter_semver(skmd))
        logger.info("[Brewer] 酿成技能: %s (chain=%s, version=%s)",
                    final_name, chain_name, version[:8])
        results.append({"chain_name": chain_name, "status": "brewed",
                        "skill_dir": final_name, "version": version})
        set_brew_state(chain_name, last_brew_date=_today, fail_streak=0)

    # 失败/跳过链也记尝试日期（兜底节奏由 brew_state 驱动；失败连续计数驱动冷却）。
    # capacity_deferred / duplicate 不是酿造失败：不计 fail_streak（冷却是给"修不好"
    # 的链用的），也不记 last_brew_date（容量可能很快释放，压 7 天反而误事）。
    for r in results:
        if r["status"] not in ("brewed", "exists", "capacity_deferred", "duplicate"):
            set_brew_state(r["chain_name"], last_brew_date=_today,
                           fail_streak=(states.get(r["chain_name"], {}).get("fail_streak", 0) + 1))
    return results


#  auto- 技能迭代升级（重设计 §2.6）
#  原则（D6）：全链复用——用户消息 → planner 选 auto_skill → 执行入库 → T+N 回测
#  → 追责打分，整条链不改；本节只做"打分后旁支"：差技能 → 修订而非只降权。

# 修订提示词（外置 prompts/skill_revise.md）：原 prompts/skill_revise.txt
# 长期未接线后一度收进本模块常量，现已与酿造同规外置；Anthropic SKILL 纪律与
# skill_brew 同源，修订侧只多「增量/不推翻结构/version minor+1」三条。
from ..prompts import load_prompt as _load_prompt, load_prompt_doc as _load_prompt_doc
_REVISE_TEMPLATE = _load_prompt("skill_revise")
_ENGINEER_SYS = _load_prompt_doc("skill_engineer")

LOW_WEIGHT_THRESHOLD = 0.7       # 与 planner 低权重告警同阈值（原 B3 硬编码收敛）
REVISE_MAX_STREAK = 2            # 连续修订 N 轮仍差 → 转淘汰（护栏 5）
# 判定最小样本（护栏 5 语义②“带最小样本”）：修订后的新版本至少要攒到
# 15 个已回测样本才作“仍差/回升”判定——evaluator 的 sample_scale 在 n≤15 时把权重
# 拉向 1.0，样本不足时“权重仍低于阈值”根本观测不到，判了就是误杀。
REVISE_JUDGE_MIN_SAMPLES = 15


def _bump_version(version: str) -> str:
    """0.1.0 → 0.2.0（minor 递增；major 留给人工重构）。"""
    try:
        a, b, _c = (int(x) for x in version.split("."))
        return f"{a}.{b + 1}.0"
    except Exception:
        return "0.2.0"


@_brew_locked(locked_result={"status": "locked"})
def revise_skill(chain_name: str, skill_dir: str, pre_weight: float = None) -> dict:
    """修订单个 auto- 技能（§2.6 旁支主体）。

    护栏（§2.6 五条）：
      2. 权重重置：修订完成后 weight=1.0、sample_count=0（新版本重新积累评价）
      3. .bak 单版本回滚：修订前把旧 SKILL.md 复制为 SKILL.md.bak
      4. human-edited（已去 auto- 前缀）技能不在本函数射程（调用方过滤）
    原料（护栏 1）：旧 SKILL.md 全文 + origin root_id 之后的增量轨迹
    （correct=TRUE 教改进，FALSE 供坑）；修订是 LLM 对旧文档的增量更新，
    不是从零重编译。
    """
    from .store import get_delta_digest, get_skill_revision, set_skill_revision, reset_skill_weight

    skill_path = Path(skill_dir) / "SKILL.md"
    if not skill_path.exists():
        return {"chain_name": chain_name, "status": "no_skill"}

    old_doc = skill_path.read_text(encoding="utf-8", errors="replace")

    # origin root_id 从 header 注释解析（`from root_id=NNN`）
    m = re.search(r"from root_id=(\d+)", old_doc)
    since_id = int(m.group(1)) if m else None

    # skill_name（拆行键）——P1-1：提前取，since 基准与修订状态复用同一次读取。
    skill_name = Path(skill_dir).name
    # 护栏 1 真落地（审计 A4）：原料 = 旧文档 + origin root_id **之后**的增量轨迹。
    # P1-1（2026-12-13）：since 基准推进到「上次修订版本」——此前 revision>0 也只用
    # origin root_id，第 2 次起把第 1 次修订已吃过的历史重复喂给修订器（重复强化/漂移）。
    # 已修订技能改用 since_date（上次修订的 last_updated，brew_state 行）——读**上次修订
    # 之后**的增量 delta，不再回 origin。
    rev0 = get_skill_revision(skill_name)
    since_date = rev0.get("revised_at") if (rev0.get("revision") or 0) > 0 else None
    digest = get_delta_digest(chain_name, since_date=since_date,
                            since_root_id=None if since_date else since_id)
    if not digest or (digest["n_correct"] + digest["n_falsified"]) == 0:
        return {"chain_name": chain_name, "status": "no_delta"}

    # 修订状态按 **skill_name** 键（拆行）：与 layer='skill' 权重行同键，
    # 评价层才能按修订时刻截新版本样本（护栏 2 的另一半在 evaluator.update_weights）。
    # P1-1：revision/since 基准在函数顶部已取（rev0），此处复用。
    rev = rev0

    runs_txt = "\n".join(
        f"  - [{r['exec_date']}] {'✓正确' if r['correct'] is True else ('✗错误' if r['correct'] is False else '未验证')}"
        f" 任务:{r['user_query'][:60]} 摘要:{r['summary'][:120]}"
        for r in digest["runs"])
    # 修订提示词 = 模块常量 _REVISE_TEMPLATE：原 prompts/skill_revise.txt
    # 长期未接线且与 skill_brew 契约重复，已移 del/。此处直接 format，无文件 IO。
    try:
        prompt = _REVISE_TEMPLATE.format(
            old_doc=old_doc,
            chain_name=digest["chain_name"],
            n_correct=digest["n_correct"],
            n_falsified=digest["n_falsified"],
            runs_txt=runs_txt or "（无）",
        )
    except (KeyError, IndexError, ValueError) as e:
        logger.warning("[Brewer] 修订模板占位符不匹配 chain=%s: %s", chain_name, e)
        return {"chain_name": chain_name, "status": "bad_template", "error": str(e)}
    try:
        from ..llm import complete
        resp = complete([
            {"role": "system", "content": _ENGINEER_SYS["revise_system"]},
            {"role": "user", "content": prompt},
        ])
        new_doc = _strip_code_fence(resp.content or "")
    except Exception as e:
        logger.warning("[Brewer] 修订 LLM 失败 chain=%s: %s", chain_name, e)
        return {"chain_name": chain_name, "status": "llm_error", "error": str(e)}

    if "name:" not in new_doc or "description:" not in new_doc:
        return {"chain_name": chain_name, "status": "bad_format"}

    # tools 白名单真实性校验（与首酿同规则； 起由发布门禁统一裁决，
    # 这里的直调保留为"修订版工具清洗"的既有行为，门禁会再跑一遍同函数 ⇒ 幂等）
    provider = None
    try:
        from ..tools._base import ToolProvider
        #  修：同首酿——原自建扫描把 package_prefix 硬编码成 "tools"，
        # 生产模式全失败，空注册表会让 _validate_tools 把修订版工具名全部当编造摘除。
        # 统一 get_or_build()（前缀从 __module__ 推导，与主工具面同缓存）。
        provider = ToolProvider.get_or_build()
        new_doc = _validate_tools(new_doc, provider)
    except Exception as e:
        logger.debug("[Brewer] 修订版工具校验跳过: %s", e)

    # 版本递增（优先用 LLM 输出的 version；没给就本地 bump）
    m_old = re.search(r"^[ \t]*version:[ \t]*([\d.]+)", old_doc, re.M)
    new_version = _bump_version(m_old.group(1)) if m_old else "0.2.0"
    new_doc = re.sub(r"^([ \t]*version:[ \t]*)[\d.]+.*$",
                     lambda mm: mm.group(1) + new_version,
                     new_doc, count=1, flags=re.M)

    # 发布门禁（§7， 阶段 1）：格式/契约/通用性（修订不跑近重复门——
    #    与自身 active 版本比必中；重复性由首酿门禁与 maybe_revise 治理负责）
    gate = sr.validate_gates(
        new_doc, skill_id=Path(skill_dir).name,
        provider_tools=(provider.get_tool_names() if provider is not None else None),
        sample_name="", active_infos=None)
    if not gate.ok:
        logger.info("[Brewer] 修订门禁未过 %s（%s）: %s——保留原 active 版本",
                    skill_dir, gate.status, gate.issues[:3])
        return {"chain_name": chain_name, "status": gate.status,
                "issues": gate.issues[:5]}
    new_doc = gate.skmd

    # 护栏 3：.bak 回滚点（升级为轮转归档，保留 BREW_BAK_KEEP 份）
    _snapshot_bak(skill_path)

    # 修订头注释：保留溯源，追加 revision 序号
    m_rev = re.search(r"from root_id=(\d+)", old_doc)
    origin = m_rev.group(1) if m_rev else "?"
    # P1-1（2026-12-13）：写读统一 `from root_id=`——此前写 `origin_root_id=`，
    # 而读侧（本函数上方 m_rev 与 :545/:627）只认 `from root_id=` ⇒ 第 2 次修订
    # since 基准落 None ⇒ 全量历史重喂（增量基准失效）。
    header = (f"<!-- auto-brewed&revised {date.today().isoformat()} "
              f"from root_id={origin} "
              f"chain={chain_name} | revision={rev['revision'] + 1} | "
              f"pre_weight={pre_weight if pre_weight is not None else 'NA'} | "
              f"{_HUMAN_EDITED_MARK} 后请去除 auto- 前缀接管 -->\n")
    # 事务性发布（§7.6）：staging + 原子替换；失败不留半发布状态
    doc = _compose_skill_doc(header, new_doc)
    sr.publish_skill_doc(skill_path, doc)
    # 新版本登记（§4.1：内容摘要版本 ID；fail-soft）
    version = sr.content_digest(doc)
    sr.register_version(
        skill_id=Path(skill_dir).name, version=version,
        description=gate.description, facets=gate.facets,
        declared_tools=gate.declared_tools,
        body_uri=str(skill_path),
        validation_state="validated", validation_report=gate.report,
        source_chain=chain_name, semver=new_version)

    # 护栏 2 真落地（设计 §3.17）：修订完成 → 权重重置 1.0、sample_count 归零
    # （新版本重新积累）。旧实现这里写的是 set_brew_state(fail_streak=0)——**写错了行**，
    # skill 权重从未被重置（“声明了但没接线”）；顺带不再动酿造 fail_streak（与护栏 2 无关）。
    # low_streak **不**清零：护栏 5 语义是“权重回升（带最小样本）才清零”
    # （maybe_revise 判定）——旧实现恒清零导致“修了还是烂”永不淘汰。
    reset_skill_weight(skill_name)
    set_skill_revision(skill_name, revision=rev["revision"] + 1,
                       low_streak=rev["low_streak"])

    logger.info("[Brewer] 技能已修订: %s → v%s (revision=%d, low_streak=%d)",
                skill_dir, new_version, rev["revision"] + 1, rev["low_streak"])
    return {"chain_name": chain_name, "status": "revised",
            "skill_dir": skill_dir, "version": new_version,
            "revision": rev["revision"] + 1}


def maybe_revise(skill_rows: dict, skill_adapter=None) -> list:
    """update_weights 收口调度入口（evaluator 只调本函数，一行）。

    入参：skill 层权重行 {name: {weight, sample_count}}（chain/store.get_skill_weight_rows）。

    2026-09-24（提智 0.3，护栏 5 语义修正）：low_streak 计的是“**修订过之后权重仍低于阈值**”
    的轮数（带最小样本 REVISE_JUDGE_MIN_SAMPLES），不再是“修订尝试失败次数”——旧偏差
    使“修了还是烂”的无限修订永不触发淘汰，而 LLM 抖动却会伪造转淘汰。配套语义：
      · 判定 +1 只在**再次求修**时计，且 `low_streak ≤ revision` 不变量保证一版只判一次
        （修订尝试失败不推进 revision → 不重复计，防基础设施抖动误淘汰）；
      · 权重回升 ≥ 阈值（带最小样本）→ 清零（自救成功，切断“连续”链）；
      · 修订尝试失败（llm_error/bad_format/no_delta）不作数——那是基础设施抖动，不是“修完仍差”。
    护栏 4：human-edited（无 auto- 前缀）不修；护栏 5：low_streak ≥ REVISE_MAX_STREAK → 转淘汰。
    """
    from .store import get_skill_revisions, set_skill_low_streak as _ssl
    results = []
    autos = sorted((n, r) for n, r in skill_rows.items()
                   if n.startswith(_AUTO_PREFIX) and isinstance(r, dict)
                   and r.get("weight") is not None)
    if not autos:
        return results
    revisions = get_skill_revisions()
    for name, row in autos:
        w = row["weight"]
        n = int(row.get("sample_count") or 0)
        rev = revisions.get(name) or {"revision": 0, "low_streak": 0, "revised_at": None}

        # 权重回升清零（护栏 5 语义②：“权重回升至阈值上（带最小样本）才清零”）——
        # 必须扫全部 auto- 技能（不止低权重），否则自救成功后 low_streak 永久滞留，
        # 数月后一次正常回撤就凑满“连续 2 轮”误淘汰。
        if (rev["low_streak"] > 0 and rev["revision"] > 0
                and n >= REVISE_JUDGE_MIN_SAMPLES and w >= LOW_WEIGHT_THRESHOLD):
            _ssl(name, 0)
            logger.info("[Brewer] %s 修订后权重回升（%.2f≥%.2f, n=%d）→ low_streak 清零（自救成功）",
                        name, w, LOW_WEIGHT_THRESHOLD, n)
            continue
        if w >= LOW_WEIGHT_THRESHOLD:
            continue
        # P1-1（2026-12-13）：已 give_up 的技能短路——low_streak 已达 MAX（give_up 时
        # 已写终值）不再进修订循环（淘汰闭环：registry lifecycle=disabled + 预选侧过滤）。
        if (rev.get("low_streak") or 0) >= REVISE_MAX_STREAK:
            continue

        skill_dir = _SKILLS_DIR / name
        if not skill_dir.exists():
            continue
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        m = re.search(r"chain=([^\s|]+)", text)
        real_chain = m.group(1) if m else None
        if not real_chain:
            continue

        if rev["revision"] > 0 and rev["low_streak"] < rev["revision"]:
            # 已修订过又回到低权重 = “上一版修完仍差”的判定点（一版一次）；
            # 带最小样本才作数（防样本不足期误杀）。
            if n < REVISE_JUDGE_MIN_SAMPLES:
                logger.info("[Brewer] %s 修订后样本不足（n=%d < %d）→ 暂缓判定与再修",
                            name, n, REVISE_JUDGE_MIN_SAMPLES)
                continue
            # 修订回归自愈（提智 0.4c）：修后反而更差（w < 修订前 pre_weight）
            # → 自动还原最新 .bak + 告警（护栏 3 自动化；"M 天"窗口由最小样本门等价覆盖）。
            _pw = _load_pre_weight(skill_dir / "SKILL.md")
            if _pw is not None and w < _pw:
                if _restore_latest_bak(skill_dir / "SKILL.md"):
                    logger.error("[Brewer] %s 修订回归（%.2f < 修订前 %.2f）→ 已自动还原 .bak，请人工介入",
                                 name, w, _pw)
                    results.append({"chain_name": real_chain, "status": "restored",
                                    "skill_dir": name, "weight": w, "pre_weight": _pw})
                    continue
            low_streak = rev["low_streak"] + 1
            if low_streak >= REVISE_MAX_STREAK:
                logger.info("[Brewer] %s 连续 %d 轮修订后权重仍低于 %.2f → 转淘汰/人工接管",
                            name, low_streak, LOW_WEIGHT_THRESHOLD)
                # P1-1（2026-12-13）：give_up 落终态——此前只 append 不落库，下轮
                # low_streak（brew_state 停在旧值）重新进修订循环（淘汰闭环断）。
                _ssl(name, REVISE_MAX_STREAK)   # 判定事件写终值
                try:
                    from ..skill_state.skill_registry import normalize_skill_id, set_lifecycle
                    set_lifecycle(normalize_skill_id(name), "disabled")
                except Exception as _e:
                    logger.warning("[Brewer] give_up lifecycle 写入失败（fail-open）: %s", _e)
                results.append({"chain_name": real_chain, "status": "give_up",
                                "skill_dir": name, "weight": w})
                continue
            _ssl(name, low_streak)   # 判定事件：只写 low_streak，不动 revised_at
            rev = {**rev, "low_streak": low_streak}
        # 注：旧版此处 `chain_name = name[...].replace("-", "+")` 是算了不用的死变量（反推
        # chain 反正不可靠，已改由 header 注释读真实 chain），一并删除。
        r = revise_skill(real_chain, str(skill_dir), pre_weight=w)
        results.append(r)
        # 修订尝试失败（llm_error/bad_format/no_delta）不计入 low_streak（见函数头语义）。
    # SKILL.md 被改写（revised 发布 / restored 还原 .bak）⇒ 刷新运行中的适配器。
    # 适配器扫描时把正文读进内存（SkillInfo.body → get_body / _docs），不刷新则
    # 长驻进程里 read_skill 与技能目录一直是旧版，直到重启或某天有新酿才被连带刷新。
    # 与 `maintenance._job_skill_brew`（brewed 才刷新）同口径：真有落盘才刷。
    # （2026-12-07 ZCode 闭环复核补全）
    if any(r.get("status") in ("revised", "restored") for r in results):
        refresh_skill_adapter()
    return results


def refresh_skill_adapter() -> None:
    """酿造后刷新运行中的技能适配器（长驻进程生效；cli 下次启动自然生效）。

    刷新的是**真正被消费的对象**（根因修复）：
      · 模块级单例 `agent.skills`（agent.py:116）——QDAgentService 构造时按此注入；
      · QDAgentService 实例的 `skills` 属性（qd_service.py:968）——每次 chat 时
        prefetch 读 `self.skills`（:1149-1296）、并在 :1469 回挂到会话 agent；
      · `qd_service._EXECUTABLE_SKILLS_CACHE` 进程级白名单缓存——置 None 触发重扫。
    旧实现错引一个**从未被设置/消费**的 `agent.skill_adapter` 属性 ⇒ isinstance
    恒 False ⇒ 整个分支被跳过、连 warning 都不打（静默空操作）。
    """
    try:
        from ..skills_adapter import QDSkillAdapter
        from .. import agent as agent_mod
        fresh = QDSkillAdapter()
        agent_mod.skills = fresh                       # 模块级单例
        if getattr(agent_mod, "agent", None) is not None:
            agent_mod.agent.skills = fresh             # QDAgentService 实例（每次 chat 读）
        from .. import qd_service as _qd_service_mod
        _qd_service_mod._EXECUTABLE_SKILLS_CACHE = None   # 失效执行型白名单缓存，下次重扫
        logger.info("[Brewer] skill_adapter 已刷新: %d 个技能", len(fresh))
    except Exception as e:
        logger.warning("[Brewer] skill_adapter 刷新失败（下次启动生效）: %s", e)


if __name__ == "__main__":
    # 手动酿造入口（同步上下文）：
    #   <python> app/agent/chain/skill_brewer.py [min_runs]
    import sys
    import os
    try:
        from ..paths import backend_root
        _bp = backend_root()
    except Exception:
        _bp = backend_root()
    sys.path.insert(0, str(_bp))   # 只挂 backend_api_python；不挂 app/agent（会造出两份 module）
    from dotenv import load_dotenv
    load_dotenv(_bp / ".env", override=False)   # 否则 DATABASE_URL 缺失 → 候选查询空转
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    _mr = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 5
    _res = brew_skills(min_runs=_mr)
    for _r in _res:
        print(_r)
    refresh_skill_adapter()