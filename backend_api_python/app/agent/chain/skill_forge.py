# -*- coding: utf-8 -*-
"""skill_forge.py — 模式 F（锻造轮）技能发布器（块3 最小子块 2026-12-08）。

【职责】把「锻造出的 SKILL.md 文本」安全发布为一条可被发现的技能：
    validate_gates(格式/契约/通用性/近重复) → publish_skill_doc(原子写盘)
    → register_version(registry 登记) → refresh_skill_adapter(失效可见性三缓存)。
    全程 fail-soft：任一步失败返回 ok=False，不抛、不留半发布
    （写盘 staging+atomic replace；registry 失败不回滚已发布文件）。

【边界】只做「给定成品文本 → 发布」，不负责内容生成（那是 agent 锻造轮 LLM 的事）。

【坑】
  · skill_id 必须是合法目录名（小写/数字/连字符）；非法名会被门禁 format 关拦截。
  · 技能根默认 = app/agent/skills（skills_adapter 同级 skills/）；测试可注入 tmp skills_root。
  · register 需要 DB，refresh 依赖全局适配器；二者均可 fail-soft，测试可 register=False/refresh=False。
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


def _skills_root_default() -> Path:
    """默认技能根：app/agent/skills（skills_adapter.py 同级）。仅 skills_root 缺省时调用。"""
    from .. import skills_adapter as _sa
    return Path(_sa.__file__).resolve().parent / "skills"


def publish_forged_skill(
    *,
    skill_id: str,
    skmd: str,
    provider_tools: Optional[Sequence[str]] = None,
    sample_name: str = "",
    active_infos: Optional[Sequence[dict]] = None,
    skills_root: Optional[str] = None,
    register: bool = True,
    refresh: bool = True,
) -> Dict[str, Any]:
    """门禁 → 写盘 → 登记 → 刷新。返回 {ok,status,issues,path,registered}（不抛）。"""
    import os as _os
    _sb = _os.getenv("QD_FORGE_SANDBOX_DIR")
    if _sb:                      # 沙箱：独立进程经 env 把锻造写到指定目录并关 DB 登记（默认关，生产零影响）
        skills_root = _sb
        register = False
    from ..skill_state.skill_registry import (
        validate_gates, publish_skill_doc, register_version, frontmatter_semver,
    )
    sid = str(skill_id or "").strip()
    out: Dict[str, Any] = {"ok": False, "status": "", "issues": [],
                           "path": "", "registered": False}
    if not sid:
        out["status"] = "bad_skill_id"
        out["issues"] = ["skill_id 为空"]
        return out
    try:
        gate = validate_gates(
            skmd or "", skill_id=sid, provider_tools=provider_tools,
            sample_name=sample_name, active_infos=active_infos)
    except Exception as e:
        out["status"] = "gate_error"
        out["issues"] = [f"{type(e).__name__}: {e}"]
        return out
    if not getattr(gate, "ok", False):
        out["status"] = getattr(gate, "status", "rejected")
        out["issues"] = list(getattr(gate, "issues", []) or [])
        return out
    doc = getattr(gate, "skmd", skmd)
    root = Path(skills_root) if skills_root else _skills_root_default()
    d = root / sid
    path = d / "SKILL.md"
    try:
        d.mkdir(parents=True, exist_ok=True)
        publish_skill_doc(path, doc)          # 原子写（staging+os.replace）
        out["path"] = str(path)
    except Exception as e:
        out["status"] = "write_error"
        out["issues"] = [f"{type(e).__name__}: {e}"]
        return out
    if register:
        try:
            version = frontmatter_semver(doc) or "1"
            out["registered"] = bool(register_version(
                skill_id=sid, version=version,
                description=getattr(gate, "description", ""),
                facets=getattr(gate, "facets", {}) or {},
                declared_tools=getattr(gate, "declared_tools", []) or [],
                body_uri=str(path),
                validation_state=getattr(gate, "status", "validated"),
                validation_report=getattr(gate, "report", {}) or {},
                source_kind="auto"))
        except Exception:
            out["registered"] = False
    if refresh:
        try:
            from .skill_brewer import refresh_skill_adapter
            refresh_skill_adapter()
        except Exception:
            pass
    out["ok"] = True
    out["status"] = "published"
    return out


def build_forge_contract(*, user_query: str, reference_skills: Sequence[str],
                         gap: str = "", deliverables: Sequence[str] = ()) -> str:
    """构造「锻造轮」本轮任务指令（注入主 agent 的 skill·本轮 段）。

    锻造轮=只造技能、不答用户（禁答）；产出 SKILL.md 全文（```skill 围栏）作为最终输出，
    由 publish_forged_skill 落盘/登记/刷新；fenced 块由 extract_skill_md 抽取。
    """
    refs = ", ".join(str(s).strip() for s in (reference_skills or ())
                     if str(s).strip()) or "（无）"
    gap_txt = (gap or "").strip() or "（plan 未明确，自行对照参考技能找能力缺口）"
    lines = [
        "【锻造轮·本轮只造技能，不回答用户（禁答）】",
        "目标：针对本用户任务，锻造/扩写一份可复用的方法论技能（SKILL.md），"
        "供下一轮直接复用交付。",
        "步骤：",
        "1. 用 read_skill(name=…) 读取下列参考技能正文，借其方法论骨架：%s" % refs,
        "2. 对照「缺口」补足参考未覆盖的能力：%s" % gap_txt,
        "3. 产出**一份完整 SKILL.md 全文**：frontmatter 必含 name（小写-连字符）/description；"
        "正文含 ## 适用场景 / ## 方法（分步）/ ## 不适用（边界，必填）；"
        "对给定 codes 通用、**不写死具体股票代码/日期/用户数据**；声明工具用 frontmatter tools。",
        "4. 把 SKILL.md 全文放在一个 ```skill 代码围栏内作为**最终输出**（本轮唯一产物）。",
    ]
    if deliverables:
        lines.append("（下一轮须覆盖的交付物，供你写「方法」时对齐：%s）"
                     % "; ".join(str(d) for d in deliverables[:8]))
    lines.append("★ 本轮**禁止**产出选股结论/买卖建议/交付物结论——只给 SKILL.md。"
                 "用 read_skill 读参考、按需取少量数据校验方法可行即可，勿展开完整分析。")
    return "\n".join(lines)


def extract_skill_md(message: str) -> Optional[str]:
    """从 agent 最终输出抽取 SKILL.md 全文（```skill/```markdown 围栏优先，回退 frontmatter 段）。

    返回以 '---' 开头的完整 SKILL.md；抽不到合法 frontmatter 起头 ⇒ None。
    """
    text = message or ""
    if not text.strip():
        return None
    body = None
    m = re.search(r'```(?:skill|markdown|md)?[ \t]*\r?\n(.*?)\r?\n```', text, re.S)
    if m:
        body = m.group(1)
    elif text.lstrip().startswith("---"):
        body = text.lstrip()
    else:
        i = text.find("\n---")
        if i >= 0:
            body = text[i + 1:]
    if not body:
        return None
    body = body.strip()
    if not body.startswith("---"):
        return None
    return body + "\n"


# ---- R5 指纹去重（防同一锻造请求重复锻造/技能增殖）----
#   键 = 规范化(query) + 排序(参考集) + 缺口digest。表惰性 CREATE IF NOT EXISTS，DB 不可用即 fail-soft 关去重。
_FORGE_TABLE_READY = False


def _ensure_forge_table() -> None:
    global _FORGE_TABLE_READY
    if _FORGE_TABLE_READY:
        return
    try:
        from ..skill_state.skill_registry import _db
        with _db() as conn:
            cur = conn.cursor()
            cur.execute("""
                CREATE TABLE IF NOT EXISTS qd_skill_forge_keys (
                    forge_key TEXT PRIMARY KEY,
                    skill_name TEXT NOT NULL,
                    provenance TEXT NOT NULL DEFAULT 'forged',
                    reference_skills TEXT,
                    gap_digest TEXT,
                    forged_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)
            conn.commit()
            cur.close()
        _FORGE_TABLE_READY = True
    except Exception:
        pass


def _norm_q(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def forge_key(query: str, reference_skills: Sequence[str], gap: str = "") -> str:
    """确定性去重键：规范化 query + 排序参考集 + 缺口 digest（同输入恒同键，可直接做 PK）。"""
    refs = sorted({str(r).strip().lower() for r in (reference_skills or ()) if str(r).strip()})
    gap_dig = hashlib.sha1(str(gap or "").strip().encode("utf-8")).hexdigest()[:12]
    payload = _norm_q(query) + "\x1f" + ",".join(refs) + "\x1f" + gap_dig
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def lookup_forge(key: str) -> Optional[Dict[str, Any]]:
    """按去重键查已锻造技能；命中返回 {skill_name, provenance, ...}，否则 None（fail-soft）。"""
    if not key:
        return None
    _ensure_forge_table()
    try:
        from ..skill_state.skill_registry import _db
        with _db() as conn:
            cur = conn.cursor()
            cur.execute(
                "SELECT skill_name, provenance, forged_at FROM qd_skill_forge_keys WHERE forge_key=%s",
                (key,))
            row = cur.fetchone()
            cur.close()
        return dict(row) if row else None
    except Exception:
        return None


def record_forge(key: str, skill_name: str, *, provenance: str = "forged",
                 reference_skills: Sequence[str] = (), gap_digest: str = "") -> bool:
    """登记锻造指纹（幂等 upsert）；失败 fail-soft 返回 False。"""
    if not key or not skill_name:
        return False
    _ensure_forge_table()
    try:
        from ..skill_state.skill_registry import _db
        _refs = ",".join(sorted({str(r).strip() for r in (reference_skills or ()) if str(r).strip()}))
        with _db() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO qd_skill_forge_keys
                    (forge_key, skill_name, provenance, reference_skills, gap_digest)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (forge_key) DO UPDATE SET
                    skill_name = EXCLUDED.skill_name,
                    provenance = EXCLUDED.provenance,
                    reference_skills = EXCLUDED.reference_skills,
                    gap_digest = EXCLUDED.gap_digest,
                    forged_at = NOW()
            """, (key, skill_name, provenance, _refs, str(gap_digest or "")[:120]))
            conn.commit()
            cur.close()
        return True
    except Exception:
        return False