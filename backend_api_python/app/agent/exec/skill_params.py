# -*- coding: utf-8 -*-
"""执行型技能的**参数覆盖层**（唯一实现；技能与框架都**零声明**）。

## 为什么不再有 params.yaml

任何"每个技能写一份参数表"的做法（写进 run.py、写进 params.yaml、写进
frontmatter）都只是把同一份重复换了位置：10 个技能 = 10 份声明，且与实际读取
的 env 名**必然漂移**（声明改了代码没改，或反过来）。

真正的事实源已经存在：**技能代码里的 env 字面量**。

    v = _envf("QD_SCR_GATE_D20", 0.0)      ← 这一处就是"我接受这个参数"的声明

所以本模块**扫描技能源码**得到白名单：能被覆盖的参数 = 代码里出现过的
`QD_*` / `SKILL_*` env 名。好处：

· 技能零声明：新技能只要正常写 `os.getenv`，立刻具备被覆盖的能力；
· 框架零硬编码：不认任何技能名/业务键名；
· 拼错必报错：写了代码里不存在的 env 名 ⇒ 直接拒绝（不会静默失效）；
· 无第二真源：不存在"声明与实现不一致"这种状态。

## 档位（profile）是什么

框架**不规定档位名**，只把它当**分账标签**（`market-screener@strict`），
用来让 T+N 按档比较胜率。"strict 具体改哪些值"属于**策略知识**，归
卡片 policy（`regime_winrate` 的 `tight_overrides`）——
那里才是随复盘迭代的地方，技能代码与框架都不该存这些数值。

## 隔离前提

覆盖值写进 `os.environ`，只在 `skill_run.py` 起的**一次性子进程**内成立：
进程退出即消失，不污染父进程/并发请求。（父进程写 env 才是错的。）
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

DEFAULT_PROFILE = "standard"
PROFILE_ENV = "QD_SKILL_PROFILE"         # 生效档位（技能可在回执里读）
TRACE_ENV = "QD_SKILL_TRACE_NAME"        # 分账名（技能落库时读）
APPLIED_ENV = "QD_SKILL_PARAMS_APPLIED"  # 生效覆盖明细（JSON，供审计）

# 单次 overrides 键数上限：防组合爆炸，也让参数组可枚举
MAX_OVERRIDES = 5

# 可覆盖 env 名的形状：QD_* / SKILL_*，全大写+数字+下划线
_ENV_RE = re.compile(r"""["']((?:QD|SKILL)_[A-Z0-9_]{2,})["']""")

# 白名单扫描缓存：{技能目录: (指纹, 集合)}
_WHITELIST_CACHE: Dict[str, Tuple[tuple, Set[str]]] = {}


def env_whitelist(skill_dir) -> Set[str]:
    """技能代码里出现过的 env 名集合（**唯一白名单**，来自源码扫描）。

    指纹 = 各 .py 的 (相对路径, mtime, size)，文件改动即重扫；同一进程内
    （`skill_run.py` 一次性子进程）通常只扫一次。
    """
    d = Path(skill_dir)
    if not d.is_dir():
        return set()
    files = sorted(d.rglob("*.py"))
    fp = tuple((str(p.relative_to(d)), p.stat().st_mtime_ns, p.stat().st_size)
               for p in files if p.is_file())
    key = str(d)
    hit = _WHITELIST_CACHE.get(key)
    if hit and hit[0] == fp:
        return hit[1]
    names: Set[str] = set()
    for p in files:
        try:
            names |= set(_ENV_RE.findall(p.read_text(encoding="utf-8", errors="ignore")))
        except OSError:
            continue
    _WHITELIST_CACHE[key] = (fp, names)
    return names


def _coerce(env: str, raw: Any) -> Tuple[Any, str]:
    """只做类型归一（int/float/str），不做业务范围 —— 范围是技能自己的事。

    数值型统一按 float 存、整型输入保留 int：技能侧 `_envf/_envi` 都能吃。
    """
    if isinstance(raw, bool):
        return ("1" if raw else "0"), ""
    if isinstance(raw, (int, float)):
        return raw, ""
    s = str(raw).strip()
    if not s:
        return None, f"参数 {env} 为空"
    try:
        f = float(s)
    except ValueError:
        return s, ""            # 非数值按原样（字符串型参数）
    return (int(f) if f.is_integer() else f), ""


def resolve(skill_dir, profile: str = DEFAULT_PROFILE,
            overrides: Optional[dict] = None) -> Dict[str, Any]:
    """校验覆盖 → 生效值。**fail-loudly**（不静默忽略）。

    Args:
        skill_dir: 技能目录（白名单从该目录源码扫描）
        profile: 分账标签（不限定取值；standard = 不额外分账）
        overrides: {env 名: 值}，键必须是技能代码里出现过的 env

    Returns:
        {"profile": str, "applied": {env: value}}

    Raises:
        ValueError: overrides 非 dict / 超量 / 键不在技能代码里 / 空值
    """
    ov = overrides or {}
    if not isinstance(ov, dict):
        raise ValueError(f"overrides 必须是对象，收到 {type(ov).__name__}")
    if len(ov) > MAX_OVERRIDES:
        raise ValueError(f"overrides 最多 {MAX_OVERRIDES} 个键，收到 {len(ov)}")
    known = env_whitelist(skill_dir)
    applied: Dict[str, Any] = {}
    unknown = []
    for raw_key, raw_val in ov.items():
        env = str(raw_key).strip()
        if env not in known:
            unknown.append(env)
            continue
        v, err = _coerce(env, raw_val)
        if err:
            raise ValueError(err)
        applied[env] = v
    if unknown:
        # 给出近似建议（避免模型反复试错），但绝不猜着接受
        near = sorted(n for n in known
                      if any(tok in n for tok in unknown[0].upper().split("_")))
        raise ValueError(
            f"这些 env 不在技能代码里，无法覆盖: {unknown}"
            + (f"；相近可用: {near[:6]}" if near else
               f"；可用示例: {sorted(known)[:6]}"))
    return {"profile": str(profile or DEFAULT_PROFILE).strip().lower(),
            "applied": applied}


def trace_name(prefix: str, profile: str) -> str:
    """分账名：standard 用原名（与历史样本同池），其余 `<prefix>@<profile>`。"""
    prof = str(profile or DEFAULT_PROFILE).strip().lower()
    return prefix if prof == DEFAULT_PROFILE else f"{prefix}@{prof}"


def apply_env(values: Dict[str, Any]) -> None:
    """把生效值写进**当前子进程**的 os.environ（进程退出即失效）。"""
    for env, val in (values or {}).items():
        os.environ[str(env)] = str(val)


def prepare(skill_dir, skill_name: str, profile: str = DEFAULT_PROFILE,
            overrides: Optional[dict] = None) -> Dict[str, Any]:
    """执行型技能的唯一入口：校验 → 写 env → 记分账名。

    Returns:
        {"profile": str, "applied": {env: v}, "trace_name": str,
         "whitelist_size": int}
        技能目录无 .py ⇒ 白名单为空；此时传 overrides 会报错（正确的：没东西可覆盖），
        但只传 profile 仍允许（退化为分账标签）。
    """
    got = resolve(skill_dir, profile, overrides)
    apply_env(got["applied"])
    os.environ[PROFILE_ENV] = got["profile"]
    tn = trace_name(skill_name, got["profile"])
    os.environ[TRACE_ENV] = tn
    if got["applied"]:
        os.environ[APPLIED_ENV] = ",".join(
            f"{k}={v}" for k, v in sorted(got["applied"].items()))
    return {"profile": got["profile"], "applied": got["applied"],
            "trace_name": tn, "whitelist_size": len(env_whitelist(skill_dir))}