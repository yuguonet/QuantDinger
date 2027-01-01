"""chain/domain_adapter.py — §10.3 领域能力/快照校验注册表（纯函数层）。

共享层只按 domain/schema_version 查注册表，不写领域分支。首期只注册 finance，
其金融专属字段仍只进 outcome.adapter_data；adapter 缺失或 schema 不兼容时返回
unsupported_domain / schema_incompatible 并记为 coverage/exclusion，不用默认
resolver 兜底、不当负面 outcome。阈值与能力声明全在版本化配置。

【生产调用方（2026-12-26 更正：旧文档称「零生产调用方」失实）】
  `evaluation_store.sync_outcome_from_resolution` → `load_config` + `validate`；
  `validate` 的「是否内建 adapter」判定走 `domain_packs.wiring.resolve(domain,"adapter")`。
  `retrieval_policy()` 无消费者已删（M6/M9 2026-12-26）。
【与 `chain/adapter.py` 区别】本模块 = 能力/快照校验配置注册表（默认空配置
`DEFAULT_ADAPTERS_CONFIG` 已内联在本模块，2027-01-01 起无独立 JSON；外部覆盖仍可经
env `QD_DOMAIN_ADAPTER_CONFIG` 指文件）；`chain/adapter.py` = T+N 取数适配器实例入口
（`domain_adapter()`）。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

SCHEMA_VERSION = "domain-adapter-config-v1"
CONFIG_PATH_ENV = "QD_DOMAIN_ADAPTER_CONFIG"

UNSUPPORTED = "unsupported_domain"
INCOMPATIBLE = "schema_incompatible"

# ── 默认配置（2027-01-01 自 chain/domain_adapters.json 内联；见 load_config 注释）──
DEFAULT_ADAPTERS_CONFIG: Dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "adapters": {},
}


def config_path() -> Optional[Path]:
    """外部覆盖配置文件路径（env `QD_DOMAIN_ADAPTER_CONFIG`）；未设 ⇒ None（走内联默认）。"""
    raw = os.getenv(CONFIG_PATH_ENV, "").strip()
    return Path(raw) if raw else None


def load_config(path: Optional[str] = None) -> Dict[str, Any]:
    # 2027-01-01：原 chain/domain_adapters.json（空模板 adapters={}，2026-12-15 落地起
    #   从未变更、全仓无写方、env 从未设置）已内联为本模块 DEFAULT_ADAPTERS_CONFIG；
    #   只有显式 path 或 env 覆盖才读文件。
    p = Path(path) if path else config_path()
    if p is None:
        return copy.deepcopy(DEFAULT_ADAPTERS_CONFIG)
    with open(p, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if not isinstance(cfg, dict) or cfg.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("schema_mismatch")
    adapters = cfg.get("adapters")
    # P1-7（2026-12-15）：空 adapters 是合法态——配置为可选能力声明，
    # 缺失=fiannce 用代码内建默认 adapter（validate 回退 adapter_default）；
    # 此前 raise 使空模板阻断整个 outcome/Brier 链（实测 brier 0/2901 根因）。
    if not isinstance(adapters, dict):
        raise ValueError("adapters must be a JSON object")
    for name, spec in adapters.items():
        if not isinstance(spec, dict) or not spec.get("schema_versions"):
            raise ValueError("invalid adapter: %s" % name)
        for key in ("task_classifier", "validate_snapshot", "resolve_outcome",
                    "evaluation_policy", "retrieval_policy", "retention_policy"):
            if not isinstance(spec.get(key), dict):
                raise ValueError("adapter %s missing %s" % (name, key))
    return copy.deepcopy(cfg)


def validate(domain: str, schema_version: Any, cfg: Dict[str, Any], *,
             snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """查注册表并做 snapshot 必需字段校验；失败一律返回明确原因。"""
    if cfg.get("schema_version") != SCHEMA_VERSION:
        return {"ok": False, "reason": "schema_mismatch", "coverage_gap": ["config_schema_mismatch"]}
    spec = (cfg.get("adapters") or {}).get(str(domain or ""))
    if not isinstance(spec, dict):
        # P1-7 根因修（2026-12-15）：adapter 代码内建（domain_profiles + chain 取数/
        # 判定已接线）——配置文件是**可选能力声明**，缺失/空 ≠适配器不可用。空
        # adapters 回退"内建 adapter"（ok=True + coverage 显式 adapter_default——可
        # 审计），否则 Brier/learning 数据面被 P1-4 空模板静默阻断（实测 brier 0/2901）。
        # A7（2026-12-19 去域字面量）："该域是否内建 adapter"由组合根绑定表声明
        # （PACK_BINDINGS[...]["adapter"]），框架不再写 `== "finance"`；未声明域
        # ⇒ unsupported_domain（域缺席语义与拔插一致）。
        builtin_adapter = False
        try:
            from ..domain_packs import wiring
            builtin_adapter = wiring.resolve(domain, "adapter") is not None
        except Exception:
            builtin_adapter = False
        if builtin_adapter:
            return {"ok": True, "reason": "adapter_default",
                    "domain": str(domain or ""),
                    "domain_schema_version": str(schema_version or ""),
                    "retrieval_policy": {}, "capabilities": [],
                    "coverage_gap": ["adapter_default"]}
        return {"ok": False, "reason": UNSUPPORTED, "coverage_gap": [UNSUPPORTED]}
    versions = spec.get("schema_versions") or []
    if str(schema_version or "") not in versions:
        return {"ok": False, "reason": INCOMPATIBLE, "coverage_gap": [INCOMPATIBLE]}
    required = list(spec["validate_snapshot"].get("required_snapshot_fields") or ())
    if snapshot is not None:
        missing = [key for key in required if snapshot.get(key) in (None, "")]
        if missing:
            return {"ok": False, "reason": "snapshot_incomplete",
                    "coverage_gap": ["snapshot_incomplete"]}
    return {"ok": True, "reason": "ok", "domain": str(domain),
            "domain_schema_version": str(spec.get("current_schema_version") or schema_version),
            "retrieval_policy": copy.deepcopy(spec.get("retrieval_policy") or {}),
            "capabilities": [k for k in spec if isinstance(spec[k], dict)],
            "coverage_gap": []}
