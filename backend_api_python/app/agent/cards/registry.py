# -*- coding: utf-8 -*-
"""卡片注册表：扫描 cards/<id>/card.yaml，校验 manifest 并动态装载 module。

Phase A 规则：
- 卡片目录自包含：card.yaml + module.py + tests/；
- manifest 缺必填字段 → 跳过该卡并 warning（不静默、不拖垮进程）；
- module.register(rt, card) 注册 hook；prompt 卡只需 prompt_text()。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
import importlib
import json
import time

import yaml

from ..log import logger
from .runtime import CardRuntime, CardSpec

_CARD_DIR = Path(__file__).resolve().parent
_LOADED = False
_STATUS = {"active", "shadow", "disabled", "draft"}
_OVERRIDE_NAME = "judge.override.json"


def _switch_default(v: Any) -> str:
    """`switch.default` 归一（2026-12-26）。

    【为什么】YAML 1.1 会把**未加引号**的 `off/on/yes/no` 解析成布尔。旧写法
    `str(sw.get("default") or "")` 遇到 `off→False` 会得到 `""`（默认值被静默丢弃），
    `CardSpec.effective_status()` 随即回退到 manifest `status`——实测 web_ref 写
    `default: off` 却被判成 `active`。布尔按语义映射（True→active / False→off），
    其余原样 str；这是防"默认值静默失效"的根因修复，不依赖各卡记得加引号。
    """
    if isinstance(v, bool):
        return "active" if v else "off"
    return str(v or "")


def _resolve_status(data: dict, cdir: Path) -> str:
    """status 装配：card.yaml 默认 ← `judge.override.json`（未过期才生效）。

    卡片裁判（`chain/card_judge`）**只降不升**，把结论写在卡片自己目录里
    （不动源码，删文件即回滚；过期自动失效，避免一次噪声样本把卡永久按住）。
    """
    st = str(data.get("status"))
    p = cdir / _OVERRIDE_NAME
    if not p.is_file():
        return st
    try:
        o = json.loads(p.read_text(encoding="utf-8"))
        nst = str(o.get("status") or "")
        if nst not in _STATUS:
            return st
        exp = str(o.get("expires") or "")
        if exp and exp < time.strftime("%Y-%m-%d"):
            return st
        logger.info("[card] %s 采用裁判覆盖状态 %s→%s（%s）", data.get("id"), st,
                    nst, str(o.get("reason") or "")[:60])
        return nst
    except Exception:
        return st
_REQUIRED = ("id", "name", "layer", "generic", "version", "kind", "fail_mode",
             "status", "impl", "hooks", "metrics", "switch")
_KINDS = ("online", "prompt", "offline", "asset")
_STATUS = ("draft", "shadow", "active", "disabled")
_FAIL_MODES = ("fail-open", "fail-closed")


def _status_and_default(data: dict, cdir: Path):
    """返回 (resolved_status, switch_default)，裁判覆盖必须压过 manifest 默认。

    `CardSpec.effective_status()` 的取值顺序是「env > switch_default > status」。
    裁判覆盖（`judge.override.json`，只降不升）改写的是 resolved status；若
    switch_default 仍取 manifest 的 `switch.default`，降级就被架空——实测
    2026-12-29 anti_pattern：裁判 12-28 已判 shadow（gap=-0.06），运行时
    effective 却仍为 active，pre_action 用 tool_fail_ban 永久拦截可修正参数错误
    （json_paths 最多 16 段），read_artifact 同参循环 14 步。
    无覆盖时保持原优先级不变（web_ref manifest active + switch off 仍需关停）。
    """
    resolved = _resolve_status(data, cdir)
    raw = str(data.get("status") or "")
    sw = data.get("switch") or {}
    sw_def = _switch_default(sw.get("default"))
    if resolved != raw:
        sw_def = resolved
    return resolved, sw_def


def _validate(data: Dict[str, Any], path: Path) -> List[str]:
    errs = []
    for k in _REQUIRED:
        if k not in data:
            errs.append(f"缺字段 {k}")
    if data.get("kind") not in _KINDS:
        errs.append(f"kind 非法: {data.get('kind')}")
    if data.get("status") not in _STATUS:
        errs.append(f"status 非法: {data.get('status')}")
    if data.get("fail_mode") not in _FAIL_MODES:
        errs.append(f"fail_mode 非法: {data.get('fail_mode')}")
    if not isinstance(data.get("hooks"), list):
        errs.append("hooks 必须是 list")
    if not isinstance(data.get("metrics"), list):
        errs.append("metrics 必须是 list")
    sw = data.get("switch")
    if not isinstance(sw, dict) or not sw.get("env"):
        errs.append("switch 必须是 {env, default}")
    try:
        int(data.get("version") or 0)
    except Exception:
        errs.append("version 必须是整数")
    impl = str(data.get("impl") or "")
    if impl:
        # impl 形如 app/agent/cards/<id>/module.py；以包根为基准校验
        rel = impl.split("/cards/", 1)[-1] if "/cards/" in impl else ""
        if rel and not (_CARD_DIR / rel).exists():
            # prompt 卡可只有 prompt.md，无 module.py
            if not (_CARD_DIR / rel).with_suffix(".md").exists():
                errs.append(f"impl 不存在: {impl}")
    return errs


def load_registry(rt: CardRuntime, force: bool = False) -> List[CardSpec]:
    global _LOADED
    if _LOADED and not force:
        return rt.cards()
    loaded: List[CardSpec] = []
    for card_yaml in sorted(_CARD_DIR.glob("*/card.yaml")):
        try:
            data = yaml.safe_load(card_yaml.read_text(encoding="utf-8")) or {}
        except Exception as e:
            logger.warning("[card] %s 读取失败，跳过: %s", card_yaml, e)
            continue
        errs = _validate(data, card_yaml)
        if errs:
            logger.warning("[card] %s manifest 非法，拒绝加载: %s", card_yaml, "；".join(errs))
            continue
        card_id = str(data["id"]).strip()
        if card_id != card_yaml.parent.name:
            logger.warning("[card] %s id=%s 与目录名不一致，拒绝加载", card_yaml, card_id)
            continue
        sw = data.get("switch") or {}
        _resolved_status, _default_status = _status_and_default(data, card_yaml.parent)
        # K4（2026-12-19）：域标注进 CardSpec，供 CardRuntime 按 run 域装配；
        # 空列表 = 全域通用；字符串写法（`domains: finance`）同样接受。
        _doms = data.get("domains") or []
        if isinstance(_doms, str):
            _doms = [_doms]
        card = CardSpec(
            id=card_id,
            name=str(data.get("name") or card_id),
            layer=str(data.get("layer") or ""),
            generic=data.get("generic"),
            version=int(data.get("version") or 1),
            kind=str(data.get("kind")),
            fail_mode=str(data.get("fail_mode")),
            status=_resolved_status,
            impl=str(data.get("impl") or ""),
            hooks=list(data.get("hooks") or []),
            metrics=list(data.get("metrics") or []),
            switch_env=str(sw.get("env") or ""),
            switch_default=_default_status,
            path=str(card_yaml.parent),
            domains=[str(d).strip() for d in _doms if str(d).strip()],
        )
        # 动态 import module（包内相对导入可用）
        mod = None
        try:
            mod = importlib.import_module(f".{card_id}.module", package="app.agent.cards")
        except Exception as e:
            if card.kind in ("prompt", "asset"):
                mod = None      # prompt 卡可无 module.py
            else:
                logger.warning("[card] %s module 导入失败，跳过: %s", card_id, e)
                continue
        card.module = mod
        reg = getattr(mod, "register", None) if mod is not None else None
        if callable(reg):
            try:
                reg(rt, card)
            except Exception as e:
                # P3-12（2026-12-19）：先注册 hook 再入表——原先 add_card 在前，
                # register 抛错会留下"可见但无 hook"的半注册卡片。
                logger.warning("[card] %s register 失败，跳过: %s", card_id, e)
                continue
        rt.add_card(card)   # 幂等；prompt/asset 卡无 register 时也需入表供 prompt_text 读取
        loaded.append(card)
        logger.info("[card] loaded %s (%s/%s)", card_id, card.kind, card.status)
    _LOADED = True
    return loaded


def reset_for_tests() -> None:
    """仅测试用：允许重新扫描（runtime 单例需另建）。"""
    global _LOADED
    _LOADED = False