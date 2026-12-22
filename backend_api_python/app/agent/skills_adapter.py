# -*- coding: utf-8 -*-
"""
QuantDinger 技能桥接层 — 不依赖 smolagents。

支持两种技能格式：
  1. Python 类技能（skills/*.py，继承 Skill 基类）
  2. SKILL.md 技能（skills/*/SKILL.md，Anthropic 标准）

使用方式：
    from skills_adapter import QDSkillAdapter

    adapter = QDSkillAdapter()
    catalog = adapter.get_catalog_text()   # 注入 system prompt
    body = adapter.get_body("demo-skill")  # Agent 按需加载
    skill = adapter.get_skill("json_extractor")  # 获取 Python 技能实例

【2026-10-13 搬家】本文件原先住在 `llm/qd_skills.py`。P1 统一 LLM 层时旧
`llm/` 包整体退役，但本文件**不是 LLM 轮子**（它不碰任何大模型调用，只做
SKILL.md / Python 技能类的发现与加载），跟着 `llm/` 一起埋掉是误伤，所以
提到 `app/agent/` 根下。技能目录的锚点随之从"上两级"改成"上一级"。

P6（2026-11-28）技能依赖合同化（解耦方案 §7.3）：frontmatter `tools:` 升级为
**唯一依赖事实源**——加载期逐名对工具注册表强校验（缺失 ⇒ 技能标 unavailable
+ 启动期告警，fail-loudly 不再静默）、正文工具引用 lint（`lint_body_tool_refs`）、
Python 技能加载期破损登记（`SKILL_LOAD_FAILURES`，与 tools/_provider.py 的
`_TOOL_MODULE_IMPORT_FAILURES` 同族口径）。校验本身 fail-open（注册表装配失败
只跳过校验，不阻断包导入/技能装载），注册表经**懒 import provider** 获取。
"""
from __future__ import annotations
import importlib
from .modpath import import_module
import inspect
import logging
import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

try:
    import yaml
except ImportError:
    yaml = None


@dataclass
class SkillInfo:
    """技能元数据。"""
    name: str                    # 标识符
    display_name: str            # 显示名
    description: str = ""
    tags: List[str] = field(default_factory=list)
    priority: int = 5
    tools: List[str] = field(default_factory=list)
    body: str = ""               # SKILL.md body（Markdown 技能才有）
    dir_path: str = ""
    skill_type: str = "python"   # "python" 或 "markdown"
    skill_cls: Any = None        # Python 技能的类引用
    # P6依赖合同状态：frontmatter `tools:` 有缺名 ⇒ False + 原因。
    available: bool = True
    unavailable_reason: str = ""
    # P1-4b（2026-12-13）：frontmatter metadata.aliases（逗号分隔）——此前
    # _skill_aliases 恒传 None 硬编码，别名永不生效。
    aliases: List[str] = field(default_factory=list)
    # （拔插化）frontmatter 显式声明的执行入口函数名列表。
    # 不声明则走约定俗成入口(run/main/start)启发式兜底。技能作者可显式声明
    # entry_funcs: [run, settle_picks] 来支持多入口——比维护裸名表更拔插。
    entry_funcs: List[str] = field(default_factory=list)


def _extract_boundary(body: str, description: str = "") -> str:
    """从 SKILL.md 抽「不适用/边界」摘要（≤60 字，找不到返回空串=零痕迹）。

    先取正文「不适用/边界」段；抽不到再回退 description 里的「不含X/不做X/不涉及X」
    短语（如 market-screener 的「不含个股分析」就写在 description，光扫正文会白丢）。
    供 catalog 拼进技能候选行，让 plan 看得出"这技能不做某类任务"。
    """
    import re

    def _clean(x: str) -> str:
        return re.sub(r'^[\-\*\s>]+', '', x).replace('**', '').strip()[:60]

    if body:
        m = re.search(r'不适用[^\n]{0,10}?[:：]\s*([^\n]{1,160})', body)
        if m:
            return _clean(m.group(1))
        m = re.search(r'\*{0,2}边界\*{0,2}\s*[:：]\s*([^\n]{1,160})', body)
        if m:
            return _clean(m.group(1))
    if description:
        m = re.search(r'(不含|不做|不涉及|不涵盖|不支持|不负责)[^，。；;,.!?！？]{1,60}', description)
        if m:
            return _clean(m.group(0))
    return ""


@dataclass
class SkillSection:
    """SKILL.md 中的一个段落（按 ## 标题切分）。"""
    heading: str           # 段落标题（不含 ##）
    level: int             # markdown 标题层级 (2=##, 3=###)
    content: str           # 段落内容（含标题行）
    char_offset: int       # 在原始 body 中的字符偏移


@dataclass
class SkillDocument:
    """完整 skill 文档（缓存加载结果）。"""
    name: str
    body: str                              # SKILL.md 完整正文
    base_path: Path                        # skill 目录路径
    sections: List[SkillSection] = field(default_factory=list)
    _resource_cache: Dict[str, str] = field(default_factory=dict)

    def get_section(self, heading_keyword: str) -> Optional[SkillSection]:
        """按标题关键词模糊匹配段落。"""
        kw = heading_keyword.lower()
        for sec in self.sections:
            if kw in sec.heading.lower():
                return sec
        return None

    def get_section_by_index(self, index: int) -> Optional[SkillSection]:
        """按索引获取段落。"""
        if 0 <= index < len(self.sections):
            return self.sections[index]
        return None


def _strip_leading_comments(content: str) -> str:
    """去掉 BOM/空白与前置 HTML 注释（酿造器溯源注释曾写在 frontmatter 前，B3）。"""
    s = (content or "").lstrip("\ufeff \t\r\n")
    while s.startswith("<!--"):
        end = s.find("-->")
        if end < 0:
            break
        s = s[end + 3:].lstrip(" \t\r\n")
    return s


def _parse_skill_md(content: str) -> tuple:
    """解析 SKILL.md → (metadata_dict, body_str)。

    2026-09-25 B3：兼容前置 HTML 注释/BOM——否则 auto_* 技能 description/tags/tools 全空。
    """
    meta = {}
    body = content
    s = _strip_leading_comments(content)
    if s.startswith("---"):
        parts = s.split("---", 2)
        if len(parts) >= 3:
            if yaml:
                try:
                    meta = yaml.safe_load(parts[1]) or {}
                except Exception:
                    meta = {}
            else:
                for line in parts[1].strip().split("\n"):
                    if ":" in line:
                        k, v = line.split(":", 1)
                        meta[k.strip()] = v.strip()
            body = parts[2].strip()
    return meta, body


# Anthropic Agent Skills 规范：字段读取 + 轻量校验（S3/S4）
# 规范定义 frontmatter 必填 name/description，其余自定义字段一律收进
# `metadata:`（map<string,string>）。历史技能把 version/tags/tools/priority 写在
# 顶层（非标准），故读取时**优先 metadata、回落顶层**，兼容存量文件。
_LEGACY_TOPLEVEL_FIELDS = ("version", "tags", "tools", "priority")
_SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _meta_field(meta: dict, key: str, default: Any) -> Any:
    """优先取 `metadata.<key>`（规范位置），回落顶层同名键（legacy）。"""
    block = meta.get("metadata") if isinstance(meta, dict) else None
    if isinstance(block, dict) and block.get(key) not in (None, ""):
        return block[key]
    if isinstance(meta, dict) and meta.get(key) not in (None, ""):
        return meta[key]
    return default


def _as_str_list(value: Any) -> List[str]:
    """归一化列表字段：规范里 metadata 值是字符串（逗号分隔），legacy 是 YAML 列表。"""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [p.strip() for p in re.split(r"[,，]", str(value)) if p.strip()]


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# P6技能依赖合同化（解耦方案 §7.3 修法 1~3）
# 合同口径（修法 4）："工具名必须逐字来自注册表"，从预选层扩展到技能面。
# frontmatter `tools:` 是技能工具依赖的**唯一事实源**；正文引用必须 ⊆ 声明清单。

# 技能模块加载期破损登记表（修法 3，与 tools/_provider.py 的
# `_TOOL_MODULE_IMPORT_FAILURES` 同族口径）：Python 技能模块 import 失败/加载
# 异常**不得静默吞成 missing**——登记在案 + 启动期告警，供运行时自检/测试读出。
# ★ 模块级可变共享状态：读口 `get_skill_load_failures()` 返回副本，登记只能
#   经 `_register_skill_load_failure`，避免调用方误改/误清真表。
SKILL_LOAD_FAILURES: Dict[str, str] = {}


def get_skill_load_failures() -> Dict[str, str]:
    """技能模块加载期破损表的只读口（副本）。"""
    return dict(SKILL_LOAD_FAILURES)


def _register_skill_load_failure(name: str, err: BaseException) -> None:
    """登记一次技能模块加载失败（同一技能多处失败时串接保留，不覆盖）。"""
    entry = f"{type(err).__name__}: {err}"
    prev = SKILL_LOAD_FAILURES.get(name)
    SKILL_LOAD_FAILURES[name] = f"{prev} | {entry}" if prev else entry
    # fail-loudly：warning 不阻断流程，但必须在启动期可见（工具面同款教训）
    logger.warning("[QDSkills] 技能模块加载失败 %s: %s（已登记 SKILL_LOAD_FAILURES）",
                   name, entry)


def _registry_tool_names(quiet: bool = False) -> Optional[set]:
    """工具注册表在册名集合（合同校验的唯一对照源）。

    【懒 import】provider 在函数内 import（与 plan_cooc._core_names 同款）——
    模块层 import provider 会造成装配时序耦合，包导入被 provider 拖下水。
    【fail-open 边界】注册表装配失败 ⇒ 返回 None（校验整体跳过），
    只对**加载器自身** fail-open，不阻断包导入/技能装载。
    【quiet】C2 重验挂在出口热路径（get_catalog_text 每轮调用）——
    provider 异常态下 quiet=True 不重复告警，避免每轮刷屏；首次校验仍告警。
    """
    try:
        from .tools._provider import ToolProvider
        return set(ToolProvider.get_or_build().get_tool_names())
    except Exception as e:
        if not quiet:
            logger.warning("[QDSkills] P6 合同校验跳过：工具注册表不可用（%s: %s）",
                           type(e).__name__, e)
        return None


# R3：词边界判据统一到 utils/text_match（与 preselect 面同源），
# 消除双实现；保留 `_names_in_text` 局部名，调用点零变化。
from .utils.text_match import names_in_text as _names_in_text  # noqa: E402


def lint_body_tool_refs(body: str, declared: Iterable[str],
                        registry: Iterable[str]) -> List[str]:
    """P6 修法 2：SKILL.md 正文工具引用 lint（只告警不抛错）。

    合同：正文引用 ⊆ frontmatter 声明清单（唯一依赖事实源）。两个方向都登记：
      ① 正文引用了**未声明**的注册工具名（改名后模型照着调幽灵工具白烧轮次）；
      ② 声明了正文没提到的注册工具名（声明与任务书对不上）。
    【不追新造词】只对注册表**在册**的工具名报警——正文里像工具名的生造词
    不可能被调用，追它们只会制造噪声；声明里的幽灵名由修法 1 的合同校验负责
    （更重：标 unavailable）。
    """
    reg = set(registry or ())
    decl = {str(t).strip() for t in (declared or []) if str(t).strip()}
    issues: List[str] = []
    mentioned = set(_names_in_text(body or "", reg))
    undeclared = sorted(mentioned - decl)
    if undeclared:
        issues.append(f"正文引用了未声明的注册工具: {undeclared}")
    unmentioned = sorted({t for t in decl if t in reg} - mentioned)
    if unmentioned:
        issues.append(f"声明了正文未引用的注册工具: {unmentioned}")
    return issues


def _validate_frontmatter(meta: dict, dir_name: str) -> List[str]:
    """SKILL.md frontmatter 的轻量规范校验（S4）。fail-open：返回告警列表，不抛错。

    ⚠ 只告警不阻断——历史技能存在 name≠目录名与目录含下划线
    （auto_*）的已知偏差，收严成"拒装"会让整个适配器罢工。
    """
    issues: List[str] = []
    name = meta.get("name")
    if not name:
        issues.append("缺少 name（规范必填）")
    else:
        name = str(name)
        if len(name) > 64:
            issues.append(f"name 超长 {len(name)}>64")
        if not _SKILL_NAME_RE.match(name):
            issues.append(f"name 含非法字符（规范仅小写字母/数字/连字符）: {name!r}")
        if name != dir_name:
            issues.append(f"name 与目录名不一致: {name!r} != {dir_name!r}")
    desc = meta.get("description")
    if not desc:
        issues.append("缺少 description（规范必填）")
    elif len(str(desc)) > 1024:
        issues.append(f"description 超长 {len(str(desc))}>1024")
    legacy = [k for k in _LEGACY_TOPLEVEL_FIELDS if k in meta]
    if legacy:
        issues.append(f"非标准顶层字段（应移入 metadata）: {legacy}")
    return issues


def _split_sections(body: str) -> List[SkillSection]:
    """按 ## 标题切分 SKILL.md body 为多个段落。"""
    sections: List[SkillSection] = []
    pattern = re.compile(r"^(#{1,4})\s+(.+)$", re.MULTILINE)
    matches = list(pattern.finditer(body))
    if not matches:
        sections.append(SkillSection(
            heading="(全文)", level=1, content=body, char_offset=0,
        ))
        return sections
    h2_matches = [m for m in matches if len(m.group(1)) == 2]
    if not h2_matches:
        h2_matches = matches
    for i, match in enumerate(h2_matches):
        heading = match.group(2).strip()
        start = match.start()
        end = h2_matches[i + 1].start() if i + 1 < len(h2_matches) else len(body)
        sections.append(SkillSection(
            heading=heading,
            level=len(match.group(1)),
            content=body[start:end].strip(),
            char_offset=start,
        ))
    first_heading_start = h2_matches[0].start()
    if first_heading_start > 0:
        preamble = body[:first_heading_start].strip()
        if preamble:
            sections.insert(0, SkillSection(
                heading="(前言)", level=0, content=preamble, char_offset=0,
            ))
    return sections


class QDSkillAdapter:
    """QuantDinger 技能适配器 — 发现和管理技能。"""

    def __init__(self, skills_dirs: List[str] = None):
        self._skills: Dict[str, SkillInfo] = {}
        self._display_to_name: Dict[str, str] = {}
        self._docs: Dict[str, SkillDocument] = {}  # SkillDocument 缓存
        self._skill_issues: Dict[str, List[str]] = {}  # SKILL.md 规范校验告警（S4）
        # 依赖合同告警（修法 1 缺名 / 修法 2 正文引用 lint），供运行时自检读出
        self._contract_issues: Dict[str, List[str]] = {}
        # C2：合同校验时的注册表快照（注册表后段变化 ⇒ 出口幂等重验）
        self._contract_registry_seen: Optional[set] = None
        dirs = skills_dirs or self._default_dirs()
        for d in dirs:
            self._scan_python(d)
        n_py = len(self._skills)
        for d in dirs:
            self._scan_markdown(d)  # SKILL.md 最终覆盖
        # frontmatter `tools:` 合同校验（修法 1+2，加载期 fail-loudly）
        self._enforce_tool_contract()
        # ★ 总数**必须等两阶段都扫完**再打印。
        #   原实现只在 `_scan_python` 末尾打一句"已发现 N 个 Skill"（Python 阶段
        #   的数）⇒ 启动日志显示 1，而 `--list-skills` 显示 6 —— 同一进程两个
        #   数字，排查时会误判成"技能没装载全"。
        logger.info("[QDSkills] 技能装载完成: 共 %d 个（Python 阶段 %d + SKILL.md 阶段 %d）",
                    len(self._skills), n_py, len(self._skills) - n_py)
        # S4：Anthropic Agent Skills 规范的轻量校验——fail-open，仅 WARN 不阻断装载。
        for nm, issues in sorted(self._skill_issues.items()):
            logger.warning("[QDSkills] SKILL.md 规范校验告警 %s: %s", nm, "; ".join(issues))

    @staticmethod
    def _default_dirs() -> List[str]:
        # ⚠ 锚点是 `app/agent/`（本文件的**上一级**）。 从
        # `llm/qd_skills.py` 搬到这里时，层级少了一级 —— 沿用 parent.parent
        # 会指到 `app/`，技能目录直接扫空（表现为"技能数 0"，不报错，很隐蔽）。
        here = Path(__file__).resolve().parent
        dirs = []
        d1 = here / "skills"
        if d1.exists():
            dirs.append(str(d1))
        # 开放标准发现根（MiMo-Code/Anthropic 兼容）
        # 语义对齐 MiMo-Code 发现顺序：**内建根（app/agent/skills）先扫，
        # 外部根后扫；同名技能后扫出者覆盖**（项目级 > 个人级 > 内建级）。
        # 开放标准根：项目根 `.agents/skills/`（Anthropic SKILL 格式——SKILL.md
        # + scripts/ + references/，与本适配器的扫描解析完全兼容）。
        # 技能目录本身不需要做任何事，把目录放进这些根即被发现装载。
        # env `QD_SKILL_ROOTS`（分号分隔绝对/相对路径）可追加自定义根，
        # 相对路径按 backend_api_python 根解析；空段忽略。
        try:
            backend_root = here.parent.parent  # app/agent → backend_api_python
            open_std = backend_root / ".agents" / "skills"
            if open_std.is_dir() and str(open_std) not in dirs:
                dirs.append(str(open_std))
            for extra in (os.getenv("QD_SKILL_ROOTS") or "").split(";"):
                p = Path(extra.strip()) if extra.strip() else None
                if p is None:
                    continue
                if not p.is_absolute():
                    p = backend_root / p
                p = p.resolve()
                if p.is_dir() and str(p) not in dirs:
                    dirs.append(str(p))
        except Exception:
            pass
        return dirs

    def _scan_markdown(self, skills_dir: str):
        """扫描 SKILL.md 技能。"""
        base = Path(skills_dir)
        if not base.exists():
            return
        for skill_dir in sorted(base.iterdir()):
            if not skill_dir.is_dir() or skill_dir.name.startswith("_"):
                continue
            skill_md = skill_dir / "SKILL.md"
            if not skill_md.exists():
                continue
            try:
                content = skill_md.read_text(encoding="utf-8")
                meta, body = _parse_skill_md(content)
            except Exception:
                continue
            display_name = meta.get("name", skill_dir.name)
            info = SkillInfo(
                name=skill_dir.name,
                display_name=display_name,
                description=meta.get("description", ""),
                tags=_as_str_list(_meta_field(meta, "tags", [])),
                priority=_as_int(_meta_field(meta, "priority", 5), 5),
                tools=_as_str_list(_meta_field(meta, "tools", [])),
                entry_funcs=_as_str_list(_meta_field(meta, "entry_funcs", [])),
                body=body,
                dir_path=str(skill_dir),
                skill_type="markdown",
                aliases=_as_str_list(_meta_field(meta, "aliases", [])),
            )
            self._skills[info.name] = info
            self._display_to_name[display_name] = info.name
            issues = _validate_frontmatter(meta, skill_dir.name)
            if issues:
                self._skill_issues[info.name] = issues

    @staticmethod
    def _auto_demoted_reasons(skills) -> Dict[str, str]:
        """同名人工技能存在时，`auto-<name>` 降为「升级提案」（2026-12-21）。

        【为什么】skill_brewer 会从人工执行型技能的高频链再酿出 auto- 复制品
        （实测 `auto-market-screener` vs `market-screener`：前者要求按 7 步逐个
        调 21 个数据工具，后者明令"只调 run_skill、禁止逐工具" ⇒ `QD_SKILL_MAX_
        AUTOLOAD>1` 时两者可能同时注入，形成互斥指令）。

        【口径（用户定调）】自动件应当是**人工技能的升级版**，不是并列竞品：
        人工件是事实源，自动件只作待人工评审合并的提案 —— `available=False`
        使其不进路由/注入面（qd_service 按 available 过滤），但仍可 `read_skill`
        查看（read_skill 不检查 available）。酿造器本身不改。
        """
        manual = {str(n) for n in skills if not str(n).startswith("auto-")}
        out: Dict[str, str] = {}
        for name in skills:
            key = str(name)
            if key.startswith("auto-") and key[len("auto-"):] in manual:
                out[key] = (f"同名人工技能 {key[len('auto-'):]} 存在：本件是同名"
                            f"人工技能的升级提案，需人工评审后合并；不参与路由/注入")
        return out

    def _enforce_tool_contract(self) -> None:
        """P6（2026-11-28）依赖合同校验：frontmatter `tools:` 逐名对注册表。

        【合同口径（2026-11-29 复查定案）】`tools:` = **agent 工具依赖合同**，
        只写注册表工具名；脚本内部函数 / market_cn hub 函数 / 外部能力函数**不写**
        （它们不是本技能对 agent 工具面的依赖）。实测教训：auto-agent 把
        daily_live / get_dividend 两个脚本内部函数写进 tools: ⇒ 整技能被误伤
        unavailable（主力分析链路受累），已按 B 方案修声明。

        修法 1：声明缺名 ⇒ 技能标 `available=False` + 原因 + 启动期告警
        （fail-loudly——工具改名后声明腐烂必须在加载期可见，不再静默过滤）；
        修法 2：正文引用 lint（`lint_body_tool_refs`，只告警）。
        【fail-open 边界】注册表拿不到 ⇒ 整体跳过（只对加载器自身 fail-open，
        不阻断包导入/技能装载）；技能级合同违规一律 fail-loudly。
        【幂等】本方法**先复位**再重算（C2，2026-11-29）：注册表在启动后段才
        可能变化，出口处重跑时必须从干净态重算，否则旧 verdict 粘连。
        """
        registry = _registry_tool_names()
        if registry is None:
            return
        # 注册表**不完整**时不得据此降级（2026-12-22）：扫描是"一次构建 + 缓存"，
        # 个别模块导入失败会被跳过；用残缺名单判"声明工具不存在"会把好技能标
        # unavailable，进而被路由/注入面过滤（表现为"有时候不会调用技能"）。
        # 只告警并保留上一轮的 verdict，等注册表完整后由出口重验（C2）纠正。
        try:
            from .tools._provider import registry_health
            _ok, _why = registry_health(registry)
        except Exception as e:  # noqa: BLE001 —— 健康检查不可用 ⇒ 不放宽也不降级
            logger.debug("[QDSkills] P6 健康检查不可用: %s", e)
            _ok, _why = True, ""
        if not _ok:
            logger.warning("[QDSkills] P6 合同校验跳过（注册表不完整：%s）——不降级任何技能",
                           _why)
            return
        self._contract_registry_seen = registry
        # 先算后写（F3）：复位-重算两步改“先算完再一次性落状态”，
        # 消灭多线程下“幽灵技能短暂可用”的瞬态窗口（GIL 下单属性写原子，
        # 但逐个 reset 再逐个 apply 的窗口仍可被读到中间态）。
        verdicts: Dict[str, tuple] = {}
        issues_map: Dict[str, List[str]] = {}
        demoted = self._auto_demoted_reasons(self._skills)
        for name, info in sorted(self._skills.items()):
            issues: List[str] = []
            missing = sorted({t for t in (info.tools or []) if t not in registry})
            available = True
            reason = ""
            if missing:
                available = False
                reason = f"声明工具未在注册表: {missing}"
                issues.append(reason)
            elif name in demoted:
                # 升级提案（同名人工技能存在）：不进注入面；提案不服务，
                # body lint 的"未声明工具"对它是噪音，故跳过。
                available = False
                reason = demoted[name]
            if info.body and name not in demoted:
                issues.extend(lint_body_tool_refs(info.body, info.tools, registry))
            verdicts[name] = (available, reason)
            if issues:
                issues_map[name] = issues
        # 落状态（短窗口，逐技能原子）
        for name, (available, reason) in verdicts.items():
            info = self._skills[name]
            info.available = available
            info.unavailable_reason = reason
        self._contract_issues.clear()
        self._contract_issues.update(issues_map)
        for name, issues in issues_map.items():
            if not self._skills[name].available:
                logger.error("[QDSkills] P6 依赖合同违规 %s: %s（技能标 unavailable）",
                             name, "; ".join(issues))
            else:
                logger.warning("[QDSkills] P6 依赖合同告警 %s: %s",
                               name, "; ".join(issues))
        # 升级提案降级是**有意行为**，用 info 记录（不混进违规/告警噪音）。
        for _name in demoted:
            logger.info("[QDSkills] %s 降为升级提案（人工同名技能优先，可用 read_skill 查看）",
                        _name)

    def get_contract_issues(self) -> Dict[str, List[str]]:
        """P6 依赖合同告警的只读口（副本）：{技能名: [告警…]}。"""
        return {k: list(v) for k, v in self._contract_issues.items()}

    def _refresh_contract_if_registry_changed(self) -> None:
        """C2（2026-11-29）：注册表变了就幂等重验依赖合同。

        【为什么需要】provider 注册表在启动后段仍可能变化（装配/DI），而本适配器在
        服务装配期就建好了——技能若声明后注册的工具，首次校验会误判幽灵名。
        凡目录/清单**出口**（get_catalog_text /
        list_skills）都先看一眼注册表指纹，变了才重跑（成本一次 set 比较）。
        """
        try:
            reg = _registry_tool_names(quiet=True)   # 热路径，不刷屏（见该函数）
            if reg is not None and reg != self._contract_registry_seen:
                self._enforce_tool_contract()
        except Exception:   # noqa: BLE001 —— 重验失败不影响出口（fail-open）
            pass

    def _build_executable_skills_map(self) -> dict:
        """
        基于已发现的 SKILL.md 技能，自动生成 EXECUTABLE_SKILLS 映射。
        
        约定（Anthropic SKILL 标准·2026-12-03 迁移）：可执行代码住技能目录的
        `scripts/` 子目录（技能根只放 SKILL.md + references/ + assets/），
        凡有 scripts/run.py 且导出公开函数的，视为可执行技能。
        返回格式：{name: (mod_path, allowed_functions_tuple, default_fn)}
        其中 mod_path 为裸名 `skills.{name}.scripts.run`（契约测试要求），
        default_fn 优先取模块属性 SKILL_DEFAULT_ENTRY（须在 exported 内），
        回落 "run"∈exported，再回落 exported[0]。
        """
        executable = {}

        # （拔插化(用户 )）旧 KNOWN_ENTRY_FUNCS 裸名表是信任白名单——
        # 新技能导出函数名不在表里就静默不进可执行注册表(技能歧义消失且无告警)。
        # 改为三段发现:
        #   ① frontmatter entry_funcs 声明(技能作者显式声明入口,最权威);
        #   ② SKILL_DEFAULT_ENTRY 模块属性(技能作者标记单一入口);
        #   ③ 启发式兜底:只认公共约定俗成的入口名 "run"/"main"/"start"(不维护裸名表);
        # 找不到入口时 warn 而非静默丢弃——技能加载失败可见。

        # 约定俗成入口名(只取极少数公共约定,不维护"具体技能函数名"裸名表)
        _CONVENTIONAL_ENTRIES = ("run", "main", "start")

        for name, info in self._skills.items():
            if info.skill_type != "markdown":
                continue
            # 入口 run.py 两种落点都认：scripts/run.py（新规范）优先，
            # 回落技能根级 run.py（market-screener / stock-analyzer 旧布局）。
            # 只认 scripts/ 会让根级 run.py 的技能静默不进执行层注册表——
            # agent 拿到 list_resources 可见却调不动的技能，空转烧预算。
            run_py = Path(info.dir_path) / "scripts" / "run.py"
            mod_pkg = f"app.agent.skills.{name}.scripts.run"
            if not run_py.exists():
                run_py = Path(info.dir_path) / "run.py"
                if not run_py.exists():
                    continue
                mod_pkg = f"app.agent.skills.{name}.run"
            try:
                # 导入模块检查导出函数（包路径按实际落点）
                mod = import_module(mod_pkg)

                # ① frontmatter 显式声明(优先于一切)
                declared = getattr(info, "entry_funcs", None) or []
                if isinstance(declared, str):
                    declared = [declared]
                declared = [str(x).strip() for x in (declared or []) if str(x).strip()]

                # ② 模块属性 SKILL_DEFAULT_ENTRY(单入口声明)
                default_attr = getattr(mod, "SKILL_DEFAULT_ENTRY", None)

                # 收集候选入口(去重保序):frontmatter + SKILL_DEFAULT_ENTRY + 约定俗成
                candidates: list = list(declared)
                if default_attr:
                    _d = str(default_attr)
                    candidates.append(_d)
                # 约定俗成入口若模块导出则纳入
                for conv in _CONVENTIONAL_ENTRIES:
                    if hasattr(mod, conv) and callable(getattr(mod, conv, None)):
                        candidates.append(conv)

                # 导出函数全集(不预过滤,后面按需挑选)
                all_exported = [
                    n for n in dir(mod)
                    if not n.startswith("_")
                    and callable(getattr(mod, n))
                ]

                # 选定 exported:优先 declared/SKILL_DEFAULT_ENTRY 命中的导出函数;
                # 若都没命中,再退到约定俗成入口"run"
                exported = [
                    n for n in all_exported
                    if n in candidates
                ]
                if not exported:
                    # 兜底:约定俗成入口"run"是否导出
                    exported = [n for n in all_exported if n in _CONVENTIONAL_ENTRIES]

                if exported:
                    # default_fn: 优先 SKILL_DEFAULT_ENTRY,回落 "run",再回落首个
                    default_fn = default_attr if default_attr in exported \
                        else ("run" if "run" in exported else exported[0])
                    executable[name] = (
                        mod_pkg.removeprefix("app.agent."),  # 裸名：契约测试要求
                        tuple(sorted(exported)),
                        default_fn
                    )
                else:
                    # （fail-loud(用户 )）技能有 scripts/run.py 但找不到入口
                    # 函数——显式 warn(避免静默丢失可被忽略的新技能),但不阻断主链。
                    logger.warning(
                        "[skill-adap] 技能 %s 的 scripts/run.py 无可识别入口函数"
                        "(声明 entry_funcs 列表或导出 run/main/start),不入可执行注册表",
                        name)
            except Exception as e:
                # debug→登记+告警——技能模块加载期失败不得
                # 静默吞成 missing（修法 3，与 _scan_python 同族口径）
                _register_skill_load_failure(name, e)
        return executable

    def _scan_python(self, skills_dir: str):
        """扫描 Python 类技能（继承 Skill 基类）。"""
        base = Path(skills_dir)
        if not base.exists():
            return

        # 确保 Skill 基类可用
        try:
            from .skills.base import Skill as SkillBase
        except ImportError:
            return

        for py_file in sorted(base.glob("*.py")):
            module_name = py_file.stem
            if module_name.startswith("_") or module_name in ("base", "registry", "call_skill_tool"):
                continue

            try:
                # 用完整包路径导入
                mod = import_module(f"skills.{module_name}")
            except Exception as e:
                # 不再静默吞掉——登记 + 告警（修法 3）
                _register_skill_load_failure(module_name, e)
                continue

            for attr_name in dir(mod):
                obj = getattr(mod, attr_name)
                if not (inspect.isclass(obj) and issubclass(obj, SkillBase) and obj is not SkillBase):
                    continue
                # 跳过抽象类
                if getattr(obj, "run", None) and inspect.isabstract(obj):
                    continue

                name = getattr(obj, "name", "") or attr_name
                description = getattr(obj, "description", "") or obj.__doc__ or ""
                description = description.strip().split("\n")[0][:200]

                info = SkillInfo(
                    name=name,
                    display_name=name,
                    description=description,
                    skill_type="python",
                    skill_cls=obj,
                )
                self._skills[info.name] = info
                self._display_to_name[name] = info.name

        # 也扫描子目录； Anthropic 迁移：
        # 可执行代码住 scripts/ 子目录，根级不再放 run.py。
        for sub_dir in sorted(base.iterdir()):
            if not sub_dir.is_dir() or sub_dir.name.startswith("_"):
                continue
            run_py = sub_dir / "scripts" / "run.py"
            if not run_py.exists():
                continue
            try:
                mod = import_module(f"skills.{sub_dir.name}.scripts.run")
            except Exception as e:
                # 同上，加载期失败登记（修法 3）
                _register_skill_load_failure(sub_dir.name, e)
                continue

            # 检查是否有 run() 函数或 Skill 类
            if hasattr(mod, "run") and callable(mod.run):
                name = sub_dir.name
                doc = inspect.getdoc(mod.run) or ""
                description = doc.split("\n")[0][:200] if doc else name
                info = SkillInfo(
                    name=name,
                    display_name=name,
                    description=description,
                    skill_type="python",
                )
                self._skills[info.name] = info
                self._display_to_name[name] = info.name
            else:
                for attr_name in dir(mod):
                    obj = getattr(mod, attr_name)
                    if inspect.isclass(obj) and hasattr(obj, "run"):
                        name = getattr(obj, "name", "") or attr_name
                        description = getattr(obj, "description", "") or ""
                        info = SkillInfo(
                            name=name,
                            display_name=name,
                            description=description,
                            skill_type="python",
                            skill_cls=obj,
                        )
                        self._skills[info.name] = info
                        self._display_to_name[name] = info.name

        # ★ 这是**阶段数**（Python 阶段），不是最终总数 ——
        #   打印成"已发现 N 个 Skill"会让启动日志与 `--list-skills` 对不上
        #   （实测 1 vs 6）。降为 debug，总数由 `__init__` 末尾那条 INFO 负责。
        logger.debug("[QDSkills] Python 阶段扫到 %d 个（SKILL.md 阶段还会覆盖/补充）",
                     len(self._skills))

    def get(self, name: str) -> Optional[SkillInfo]:
        info = self._skills.get(name)
        if info:
            return info
        real_name = self._display_to_name.get(name)
        return self._skills.get(real_name) if real_name else None

    def get_skill(self, name: str) -> Optional[Any]:
        """获取 Python 技能实例（需要 LLM 时传入）。"""
        info = self.get(name)
        if info and info.skill_cls:
            return info.skill_cls()
        return None

    def get_body(self, name: str) -> Optional[str]:
        """返回 SKILL.md body。"""
        info = self.get(name)
        return info.body if info else None

    def get_catalog_text(self) -> str:
        self._refresh_contract_if_registry_changed()
        """生成技能目录 XML，注入 system prompt。"""
        if not self._skills:
            return ""
        lines = ["<available_skills>"]
        for info in sorted(self._skills.values(), key=lambda x: x.priority, reverse=True):
            # 合同不可用的技能不再进模型目录——任务书残废还
            # 广而告之，等于教模型走死路；加载期已 fail-loudly 告警过。
            if not info.available:
                continue
            stype = f" [{info.skill_type}]" if info.skill_type == "python" else ""
            lines.append(f'  <skill name="{info.display_name}">')
            lines.append(f'    <description>{info.description}{stype}</description>')
            if info.body:
                lines.append(f'    <location>{info.dir_path}/SKILL.md</location>')
            lines.append(f'  </skill>')
        lines.append("</available_skills>")
        return "\n".join(lines)

    def list_skills(self) -> List[Dict[str, Any]]:
        self._refresh_contract_if_registry_changed()
        """技能清单（按 priority 降序）。

        ★ `tools`（2026-10-17 补暴露）：frontmatter 声明的工具**早已加载进
        `SkillInfo.tools`** 却被本函数吃掉 ⇒ 全仓零消费方（第二个
        shrink_catalog 式白写元数据）。预选器（preselect.build_skill_catalog）
        因此盲于技能需求 —— run8 实证：auto-agent 步骤 1 要 `get_kline`，
        预选没给它 ⇒ 该步骤被静默跳过。这里补出来，供
        ① 预选目录（技能候选 + 已声明工具）② 声明工具补位 消费。
        【兼容性】已有消费方（服务侧技能打分 / CLI / flask API / skill_tools /
        evaluator）只读 name/description/tags/type ⇒ 加键无回归。
        """
        return [
            {
                "name": info.display_name,
                "description": info.description[:200],
                "tags": info.tags,
                "type": info.skill_type,
                "tools": list(info.tools or []),
                # 不适用/边界（正文抽取）：让预选技能目录能看到"不做X"，避免相邻技能误选。
                "boundary": _extract_boundary(getattr(info, "body", "") or "",
                                                 getattr(info, "description", "") or ""),
                # 依赖合同状态透出（加键不删键，消费方零回归）。
                # 不在此处过滤 unavailable——过滤会让预选/酿造/评估各处悄然丢技能，
                # 违背 fail-loudly；要不要淘汰由消费方读键决定。
                "available": info.available,
                "unavailable_reason": info.unavailable_reason,
            }
            for info in sorted(self._skills.values(), key=lambda x: x.priority, reverse=True)
        ]

    def __len__(self):
        return len(self._skills)

    # Level 2: SKILL.md body（按需加载）

    def load_body(self, skill_name: str) -> Optional[str]:
        """加载 SKILL.md 完整正文（缓存）。"""
        doc = self._load_doc(skill_name)
        return doc.body if doc else None

    def load_sections(self, skill_name: str) -> List[SkillSection]:
        """返回 SKILL.md 按 ## 标题切分的所有段落。"""
        doc = self._load_doc(skill_name)
        return doc.sections if doc else []

    def load_section(self, skill_name: str, heading_keyword: str) -> Optional[str]:
        """按标题关键词加载单个段落。"""
        doc = self._load_doc(skill_name)
        if not doc:
            return None
        section = doc.get_section(heading_keyword)
        return section.content if section else None

    def load_section_by_index(self, skill_name: str, index: int) -> Optional[str]:
        """按索引加载段落。"""
        doc = self._load_doc(skill_name)
        if not doc:
            return None
        section = doc.get_section_by_index(index)
        return section.content if section else None

    def get_section_headings(self, skill_name: str) -> List[str]:
        """返回 skill 的所有段落标题。"""
        doc = self._load_doc(skill_name)
        if not doc:
            return []
        return [s.heading for s in doc.sections]

    # Level 3: 引用文件（按需加载）

    def load_resource(self, skill_name: str, resource_path: str) -> Optional[str]:
        """按需加载 skill 目录下的引用文件。"""
        doc = self._load_doc(skill_name)
        if not doc:
            return None
        cache_key = f"{skill_name}:{resource_path}"
        if cache_key in doc._resource_cache:
            return doc._resource_cache[cache_key]
        # B4：拒绝绝对路径与 .. 穿越；目标必须落在 skill 的 references|scripts|assets 内
        try:
            rp = str(resource_path or "").replace("\\", "/")
            if (not rp) or rp.startswith("/") or (len(rp) > 1 and rp[1] == ":") or ".." in rp.split("/"):
                logger.warning("[QDSkills] Level 3 拒绝非法路径: %s", resource_path)
                return None
            full_path = (doc.base_path / rp).resolve()
            base = Path(doc.base_path).resolve()
            allowed = [base] + [base / d for d in ("references", "scripts", "assets")]
            if not any(full_path == a or full_path.is_relative_to(a) for a in allowed):
                logger.warning("[QDSkills] Level 3 路径越界: %s", resource_path)
                return None
        except Exception as e:
            logger.warning("[QDSkills] Level 3 路径校验失败: %s (%s)", resource_path, e)
            return None
        if not full_path.exists():
            logger.warning("[QDSkills] Level 3 资源不存在: %s", full_path)
            return None
        try:
            content = full_path.read_text(encoding="utf-8")
            doc._resource_cache[cache_key] = content
            return content
        except Exception as e:
            logger.warning("[QDSkills] Level 3 读取失败: %s, error=%s", full_path, e)
            return None

    def list_resources(self, skill_name: str) -> List[str]:
        """列出 skill 目录下的资源文件。"""
        doc = self._load_doc(skill_name)
        if not doc:
            return []
        resource_dirs = {"references", "scripts", "assets"}
        skip_ext = {".pyc", ".pyo", ".pyd"}
        resources = []
        for d in resource_dirs:
            dir_path = doc.base_path / d
            if not dir_path.exists():
                continue
            for p in sorted(dir_path.rglob("*")):
                if p.is_file() and p.suffix not in skip_ext:
                    resources.append(str(p.relative_to(doc.base_path)))
        return resources

    # 内部实现

    def _load_doc(self, skill_name: str) -> Optional[SkillDocument]:
        """加载并缓存 SkillDocument。"""
        if skill_name in self._docs:
            return self._docs[skill_name]
        info = self._skills.get(skill_name) or self._skills.get(self._display_to_name.get(skill_name))
        if not info:
            logger.warning("[QDSkills] skill 不存在: %s", skill_name)
            return None
        # Python 类型 skill 尝试找同目录下的 SKILL.md
        if info.skill_type == "python" and not info.body:
            skill_dir = Path(info.dir_path) if info.dir_path else None
            if skill_dir:
                skill_md = skill_dir / "SKILL.md"
                if skill_md.exists():
                    try:
                        content = skill_md.read_text(encoding="utf-8")
                        _, body = _parse_skill_md(content)
                        info.body = body
                    except Exception:
                        pass
        if not info.body:
            logger.warning("[QDSkills] skill %s 无 body 内容", skill_name)
            return None
        base_path = Path(info.dir_path) if info.dir_path else Path(".")
        sections = _split_sections(info.body)
        doc = SkillDocument(
            name=skill_name, body=info.body,
            base_path=base_path, sections=sections,
        )
        self._docs[skill_name] = doc
        return doc

    # 技能检索：精确名 + 别名 + BM25（语义对齐 MiMo-Code）
    def match_skills(self, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
        """按查询检索技能：精确名/别名高置信，BM25 相关性排序。

        语义对齐 MiMo-Code builtin-skills 检索（"by exact name, localized
        alias, and BM25 relevance; high-confidence matches loaded
        automatically; uncertain matches ranked"）：

          ① 精确名/别名命中 → score=1.0（高置信）；
          ② 否则 BM25(name+description+tags 语料)：归一化 [0,1]，
             ≥0.24 auto（自动加载）、≥0.12 rank（排序给 agent 评估）、
             其余弃。阈值经验据（2026-12-03 工具根五技能语料实测校准）：
             正例（各技能典型触发问法）首名分 0.2486~0.7565，负例（编码/
             闲聊/非金融）全部 <0.15 零命中——0.24/0.12 落在分隔带内。
             env 旋钮：QD_SKILL_BM25_AUTO / QD_SKILL_BM25_RANK 可调，技能
             语料扩容后建议重跑校准（scripts 侧临时脚本即可）。

        纯确定性（无 embedding、无 LLM）、语料小（数十技能）全量扫，
        毫秒级。tier 字段供注入层分流（auto / rank / drop）。
        别名来源：name 的连字符切词（market-prediction → market/prediction）
        与 frontmatter metadata.aliases（逗号分隔，如有声明）。
        """
        try:
            return match_skills_bm25(
                self._skills, self._display_to_name, query, top_k=top_k)
        except Exception as e:
            logger.debug("[QDSkills] match_skills 失败（fail-open 空表）: %s", e)
            return []


#  技能检索引擎：BM25 + 置信分级（模块级单一实现）
#  消费方：QDSkillAdapter.match_skills（实例门面）/ qd_service 预取技能块
# 【为什么】旧 `_skill_score` 是"query 关键词在 description 里的计数"——
# 语义弱（"大盘怎么走" 命不中"大盘择时预测"的分词交集只剩 1 个二元组）、
# 无 TF-IDF 权重（常见词"股票/行情"与判别词"择时"同权）、无置信概念
# （一个阈值一刀切）。BM25（k1=1.2, b=0.75 经典参数）给判别词更高权重、
# 常见词自动降权；归一化 + 三段置信让"自动加载/排序评估/丢弃"有据可依。
# 中英混合：连同字符二元组一起进词袋（中文无空格分词的务实解）。

_SKILL_TOK_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]")
_BM25_K1 = 1.2
_BM25_B = 0.75


def _bm25_env_float(key: str, default: float) -> float:
    """BM25 阈值 env 旋钮（非法值回落缺省）。"""
    try:
        v = float((os.getenv(key) or "").strip())
        return v if 0 < v < 1 else default
    except (TypeError, ValueError):
        return default


# 置信阈值（实测校准值，见 match_skills docstring；env 可调）
_BM25_AUTO_FLOOR = _bm25_env_float("QD_SKILL_BM25_AUTO", 0.24)
_BM25_RANK_FLOOR = _bm25_env_float("QD_SKILL_BM25_RANK", 0.12)


def _skill_tokens(text: str) -> List[str]:
    """技能语料切词：英文/数字整词 + 中文单字 + 中文二元组。"""
    text = (text or "").lower()
    words = _SKILL_TOK_RE.findall(text)
    cjk = [w for w in words if len(w) == 1 and "\u4e00" <= w <= "\u9fff"]
    grams = [cjk[i] + cjk[i + 1] for i in range(max(0, len(cjk) - 1))]
    return words + grams


def _skill_aliases(name: str, meta_aliases: Any) -> List[str]:
    """别名表：name 切词 + frontmatter aliases 声明。"""
    out = []
    for a in _as_str_list(meta_aliases):
        if a and a not in out:
            out.append(a)
    for part in re.split(r"[-_]", name or ""):
        p = part.strip().lower()
        if len(p) >= 3 and p not in out:  # 过短切词（auto/agent）不做别名
            out.append(p)
    return out


def match_skills_bm25(skills: Dict[str, "SkillInfo"],
                      display_to_name: Dict[str, str],
                      query: str, top_k: int = 3) -> List[Dict[str, Any]]:
    """BM25 技能检索（模块级实现，可独立单测）。

    返回 [{"name", "score", "tier", "matched_by"}]，按 score 降序；
    空查询/空技能表 → []。score: 精确/别名=1.0；BM25 域 [0,1]：
    sum(命中词 IDF 权重) / sum(query 全部 token 的 IDF 权重)。
    """
    q = (query or "").strip()
    if not q or not skills:
        return []
    # 语料：每个技能 = name + description + tags（可用性过滤在外层做）
    docs: Dict[str, List[str]] = {}
    for name, info in skills.items():
        corpus = " ".join([name or "", info.display_name or "",
                           info.description or "", " ".join(info.tags or [])])
        docs[name] = _skill_tokens(corpus)
    q_tokens = _skill_tokens(q)
    if not q_tokens:
        return []
    n_docs = len(docs)
    # DF/IDF
    df: Dict[str, int] = {}
    for toks in docs.values():
        for t in set(toks):
            df[t] = df.get(t, 0) + 1
    idf = {t: (math.log((n_docs - d + 0.5) / (d + 0.5) + 1.0))
           for t, d in df.items()}
    # BM25 打分
    avg_len = sum(len(t) for t in docs.values()) / max(1, n_docs)
    scored: List[Dict[str, Any]] = []
    q_lower = q.lower()
    for name, toks in docs.items():
        info = skills[name]
        # ① 精确名/别名（高置信通道）
        matched_by = ""
        aliases = _skill_aliases(name or "", info.aliases)
        if info.display_name and info.display_name.lower() == q_lower:
            matched_by = "exact"
        elif any(a == q_lower for a in aliases):
            matched_by = "alias"
        if matched_by:
            scored.append({"name": name, "score": 1.0,
                           "tier": "auto", "matched_by": matched_by})
            continue
        # ② BM25 通道
        tf: Dict[str, int] = {}
        for t in toks:
            tf[t] = tf.get(t, 0) + 1
        num, denom_base = 0.0, 0.0
        for t in q_tokens:
            t_idf = idf.get(t)
            if t_idf is None:
                denom_base += math.log(n_docs + 1.0)  # 语料未见词：最大 IDF 惩罚
                continue
            denom_base += t_idf
            f = tf.get(t, 0)
            if f <= 0:
                continue
            norm = 1 - _BM25_B + _BM25_B * (len(toks) / max(1e-6, avg_len))
            num += t_idf * (f * (_BM25_K1 + 1)) / (f + _BM25_K1 * norm)
        if denom_base <= 0 or num <= 0:
            continue
        bscore = num / (denom_base * (1 + _BM25_K1))  # 归一化 [0,1)
        tier = ("auto" if bscore >= _BM25_AUTO_FLOOR
                else ("rank" if bscore >= _BM25_RANK_FLOOR else "drop"))
        if tier != "drop":
            scored.append({"name": name, "score": round(bscore, 4),
                           "tier": tier, "matched_by": "bm25"})
    scored.sort(key=lambda x: (-x["score"], x["name"]))
    return scored[:max(1, top_k)]
