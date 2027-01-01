# -*- coding: utf-8 -*-
"""chain/skill_brewer.py — 技能酿造器【2027-01-01 退役】

⚠ 退役说明（2027-01-01，用户裁定为设计 bug）：
  本模块的酿造/修订行为——`brew_skills` 用 LLM 把 trace 编译成新 auto-* 技能、
  `maybe_revise`/`revise_skill` 用 LLM 重写已有技能——会带歪结果：产物质量不可控
  却被 planner 优先选择直接进决策链，并基于回测权重形成「差技能→LLM 改写→权重清零
  →再积累」的反馈循环反复带偏。现已退役：三个行为函数恒返回空（no-op），不再触发
  LLM、不再写盘。保留模块与接口签名是为了**不断链**——调用方（maintenance daily
  job / evaluator 权重更新）按原签名拿到空返回即正常走通；常量
  `LOW_WEIGHT_THRESHOLD` / `REVISE_*` 仍由 weight_hints / p_final_feed 消费，保留
  不动；`refresh_skill_adapter` 属在线技能适配器刷新（harness 侧），非酿造，保留。
  下方原设计文档留存供审计追溯，不再生效。

—— 原设计 ——
技能酿造器（2026-09-18，用户方案）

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
    """【2027-01-01 退役】原酿造主入口已停用，恒返回空列表。

    不再筛候选、不再调 LLM 编译、不再写 skills/auto-*/SKILL.md。
    保留签名供 maintenance daily job 调用不断链；返回 [] 使调用方
    `hit=[]` 不刷新 adapter，逻辑正常。
    """
    logger.info("[Brewer][退役] brew_skills 已退役，跳过 trigger=%s", trigger)
    return []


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
    """【2027-01-01 退役】原技能修订已停用，恒返回 retired。

    不再调 LLM 重写 SKILL.md。maybe_revise 已 no-op 不会调到本函数，
    此为外部直调的双保险（保留签名防崩）。
    """
    return {"chain_name": chain_name, "status": "retired"}


def maybe_revise(skill_rows: dict, skill_adapter=None) -> list:
    """【2027-01-01 退役】原修订调度入口已停用，恒返回空列表。

    不再按低权重阈值调度 LLM 修订/淘汰 auto- 技能。保留签名供 evaluator
    调用不断链；返回 [] 使 `any(status=="revised")` 为 False，不刷新 adapter。
    """
    logger.info("[Brewer][退役] maybe_revise 已退役，跳过 %d 行", len(skill_rows or []))
    return []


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