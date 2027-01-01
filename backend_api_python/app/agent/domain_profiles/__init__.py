# -*- coding: utf-8 -*-
"""domain_profiles — 域 Profile 卡片注册表（拔插单元，2026-12-09 域拔插化）。

【它是什么】微内核的"插件面"：每张卡片（`<domain>.py` 导出 `PROFILE`）收齐一个
领域的全部专属（抽取契约词表 / 实体解析词表 / 时间口径 / 域提示词 / 域工具…），
主框架只读卡片接口——换域 = 复制 `_template.py` 改名填空，框架零改。

【设计来源】`域拔插化_设计方案.md` §3（拔插单元）/ §5.1（生命周期总纲）。
【约束】`约束.md`：拔插单元走注册表 + docstring，框架层零领域词。

【生命周期（§5.1，钉死运维歧义）】
  · **装配与选用分离**：启动**急切装配**——包导入即扫描本目录全量卡片（不按
    enabled 过滤，装配面 = 目录面），进程级缓存。enabled 是**运维开关**（每
    resolve 实时读库，见 `_policy.py`），不是装配条件：盘中翻开关立即生效。
  · **生命周期单位 = 进程**：配置改动实时生效（走库）；代码改动重启生效。
    运行时无热加载/热卸载 API（退役走"先关后删"四件套，见设计坑 4，YAGNI）。
  · **失败语义（坑 3 时机边界）**：**装配期**失败（import 卡片失败 / kind 冲突 /
    卡片缺 PROFILE）= `ProfileCoverageError` 显性报错（coverage_gap），进程拒绝
    带病上线；**执行期**失败（resolver 解析抛异常）= fail-open + warning
    （见 `resolvers/bridge`），两哲学靠时机边界收口，不打架。

【段模型（I2）】段间隔离，节点契约枚举消费的段清单、越清单即违规：
  · 固定段 typed（`SubjectProfile` / `TimeProfile`）：整段 `None` = 不挂载
    （无中性默认——trading_days vs natural_days 无域无关答案）；字段**构造即炸**，
    校验前移到卡片 import 时；
  · 开放段 Mapping（direction/level/exclude/prompts/policy/resolver_profile/
    domain_tools/patterns）：一对多 key，**空 = 不挂载**，构造后以不可变形式持有
    （MappingProxyType/tuple，防运行时篡改）；
  · 时间口径独立成段（`TimeProfile`），不污染 direction 词表段。

【段间消费清单（节点契约，越清单即违规）】
  抽取节点（chain/claim_extract_llm + chain/claims）：subject / time /
  direction / level / exclude / prompts / policy / patterns / domain_keywords；
  实体解析装配（resolvers/bridge）：subject / resolver_profile；
  预选词典（plan/domain_state）：domain_tools。

【入口】
  `load_profile(domain)` / `load_profiles(domains)` —— 只供段，不做拼接
    （prompt 拼接在抽取节点，注册表不依赖通用骨架）；
  `registered_domains()` —— 已装配的域清单；
  `kind_to_domain(kind)` —— 实体类型 → 域（各卡 `subject.kind` 聚合派生；
    两卡同 kind 装配期唯一性报错——校验与派生同一处完成）；
  `register(profile)` —— 测试/演练注入（后写覆盖先写）。
"""
from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Dict, Iterable, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

__all__ = [
    "SubjectProfile", "TimeProfile", "DomainProfile", "ProfileCoverageError",
    "load_profile", "load_profiles", "registered_domains", "kind_to_domain",
    "subject_code_patterns", "register", "epoch", "snapshot", "restore",
]


class ProfileCoverageError(KeyError):
    """结构性缺失（coverage_gap）：enabled 域没有卡片 / 卡片装配失败 / kind 冲突。

    显性报错、不静默回退（设计坑 1/坑 3）。装配期抛出 = 进程拒绝带病上线；
    抽取节点在 enabled 前置判后传播本异常（由 intake 外层记录 reason）。
    继承 `KeyError`：`data_domain_tools` 等"查不到返回空"的调用方可按 KeyError
    捕获（与设计 §4.3 的 fail-open 约定兼容）。
    """


def _immut(v):
    """开放段值不可变化：Mapping→MappingProxyType、序列→tuple（递归）。"""
    if isinstance(v, Mapping):
        return MappingProxyType({k: _immut(x) for k, x in v.items()})
    if isinstance(v, (list, tuple)):
        return tuple(_immut(x) for x in v)
    return v


# ═══════════════════════════════════════════════════════════════
#  段类型（固定段 typed）
# ═══════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class SubjectProfile:
    """固定段：主语/标的。`None`（整段缺席）⇒ 标的类 claim 静默不产（能力降级）。

    字段：
      kind          主语类型（claim.subject_kind、entity_to_domain 键，如 "stock"）
      code_pattern  代码正则（claim 主语代码匹配，如 6 位代码）
      resolver      实体解析器类——**直接类引用**，非字符串间接（.py 卡片里
                    字符串间接只多一套注册表 + 拼错运行时才炸）
      index_alias   指数别名 → 代码（guess_subject 标的猜测，逐字搬入）
      sector_pattern 板块/题材正则（guess_subject；空 = 不抽板块）
      direction_kinds 有方向模型支撑的 subject_kind 白名单（如 ("stock",)）。
                    非空时，claims.extract_claims 只对名单内 kind 产 direction claim；
                    名单外（如 index/sector 无方向模型）能力降级不产——避免无模型
                    支撑的噪音方向预测污染胜率统计（工作流2·病B）。
                    空 = 域未声明 = 保持原行为（所有 kind 都产，向后兼容）。
    """
    kind: str
    code_pattern: str
    resolver: type
    index_alias: Tuple[Tuple[str, str], ...] = ()
    sector_pattern: str = ""
    direction_kinds: Tuple[str, ...] = ()


@dataclass(frozen=True)
class TimeProfile:
    """固定段：时间口径（独立成段，不污染 direction 词表段）。

    字段：
      horizon_model    视界模型（trading_days|natural_days|calendar_months）
      horizon_ok       合法视界标签——**引用 `chain/label_spec` 派生常量**，
                       不复制字面量（I1）
      bucket           交易日差 → 档位桶函数——**对象引用**（见 `_time_hooks`）
      calendar         交易日历口径（如 "cn_stock"）
      term_map         自然周期词 → 档位（LLM 通道 inferred 用，逐字搬入）
      horizon_rules    视界口语词规则 (正则, 档位)（规则通道 guess_horizon 用）
      explicit_horizon 显式窗口判据正则（规则通道两遍扫描的第一遍判据）
    """
    horizon_model: str
    horizon_ok: Tuple[str, ...]
    bucket: Callable
    calendar: str
    term_map: Tuple[Tuple[Tuple[str, ...], str], ...]
    horizon_rules: Tuple[Tuple[str, str], ...] = ()
    explicit_horizon: str = ""


@dataclass(frozen=True)
class DomainProfile:
    """域 Profile 卡片：某领域全部专属的收口（拔插单元）。

    固定段 typed（subject/time）：None = 整段不挂载；
    开放段 Mapping：一对多 key，空 = 不挂载，构造后不可变；
    domain_keywords：路由/归属词（空 = 不参与计分）。
    """
    name: str
    subject: Optional[SubjectProfile] = None
    time: Optional[TimeProfile] = None
    direction: Mapping[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = MappingProxyType({})
    level: Mapping[str, Tuple[str, ...]] = MappingProxyType({})
    exclude: Mapping[str, str] = MappingProxyType({})
    prompts: Mapping[str, str] = MappingProxyType({})
    policy: Mapping[str, object] = MappingProxyType({})
    resolver_profile: Mapping[str, str] = MappingProxyType({})
    domain_tools: Mapping[str, Tuple[str, ...]] = MappingProxyType({})
    patterns: Mapping[str, str] = MappingProxyType({})
    domain_keywords: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """开放段不可变化（frozen 只锁字段赋值不锁内容，此处补内容锁）。"""
        for seg in ("direction", "level", "exclude", "prompts", "policy",
                    "resolver_profile", "domain_tools", "patterns"):
            object.__setattr__(self, seg, _immut(getattr(self, seg)))
        object.__setattr__(self, "domain_keywords", tuple(self.domain_keywords))
        if self.subject is not None:
            object.__setattr__(self, "subject",
                               _immut_dataclass(self.subject, ("index_alias",)))
        if self.time is not None:
            object.__setattr__(self, "time",
                               _immut_dataclass(self.time, ("term_map", "horizon_rules")))


def _immut_dataclass(obj, tuple_fields):
    """把 frozen dataclass 的序列字段规约成 tuple（构造后禁改）。"""
    for f in tuple_fields:
        object.__setattr__(obj, f, _immut(getattr(obj, f)))
    return obj


# ═══════════════════════════════════════════════════════════════
#  注册表：启动急切装配 + 进程级缓存
# ═══════════════════════════════════════════════════════════════

def _assemble() -> Dict[str, DomainProfile]:
    """扫描本目录卡片并装配（不按 enabled 过滤——装配面 = 目录面）。

    装配期失败一律 `ProfileCoverageError` 显性抛出（故障前置，不静默）。
    """
    pkg = Path(__file__).resolve().parent
    out: Dict[str, DomainProfile] = {}
    for py in sorted(pkg.glob("*.py")):
        if py.name.startswith("_") or py.name == "__init__.py":
            continue
        try:
            mod = importlib.import_module(f".{py.stem}", package=__name__)
        except Exception as e:
            raise ProfileCoverageError(
                f"卡片 {py.name} 装配失败（coverage_gap）：{type(e).__name__}: {e}"
            ) from e
        prof = getattr(mod, "PROFILE", None)
        if not isinstance(prof, DomainProfile):
            raise ProfileCoverageError(
                f"卡片 {py.name} 未导出 PROFILE: DomainProfile（域拔插化 §3.2）")
        if prof.name != py.stem:
            raise ProfileCoverageError(
                f"卡片 {py.name} 的 PROFILE.name={prof.name} 与文件名不一致"
                f"（load_profile 按文件名寻址，两处必须同名）")
        out[prof.name] = prof
    return out


def _kind_map(profiles: Mapping[str, DomainProfile]) -> Dict[str, str]:
    """聚合各卡 subject.kind → domain（唯一性校验与派生同一处完成）。"""
    out: Dict[str, str] = {}
    for name, prof in profiles.items():
        if prof.subject is None:
            continue
        kind = (prof.subject.kind or "").strip().lower()
        if kind in out:
            raise ProfileCoverageError(
                f"subject.kind 冲突：{kind!r} 同时属于 {out[kind]!r} 与 {name!r}"
                f"（两卡同 kind，entity 倒推将二义）")
        out[kind] = name
    return out


def _check_enabled_coverage(profiles: Mapping[str, DomainProfile]) -> None:
    """启用域必须有卡片（coverage_gap）——装配期 fail-fast（H8 修复 2026-12-26）。

    旧 `_assemble` 只扫目录：删/改名一张 enabled 域卡片时启动不报错，与
    `ProfileCoverageError` 宣称的「进程拒绝带病上线」相反（运行期 `load_profile`
    首次才抛，且路由词面会静默吞掉）。

    装配期只校验内置静态默认 `DOMAIN_POLICY`（不读库：启动装配不应依赖 DB 可用；
    库中运维开关由 `_policy.enabled_domains()` 在运行期读，库擅自启用无卡域仍会
    在 `load_profile` 处显性抛错）。
    """
    try:
        from . import _policy
        enabled = _policy.enabled_domains(policy=_policy.DOMAIN_POLICY)
    except Exception:
        return
    missing = sorted(str(d) for d in enabled if d not in profiles)
    if missing:
        raise ProfileCoverageError(
            "enabled 域缺少卡片（coverage_gap）：%s" % ", ".join(missing))


_PROFILES: Dict[str, DomainProfile] = _assemble()
_check_enabled_coverage(_PROFILES)
_KIND_TO_DOMAIN: Dict[str, str] = _kind_map(_PROFILES)
logger.debug("[domain_profiles] 急切装配完成：%s", sorted(_PROFILES))

# 注册表版本号：register()/restore() 每次变更 +1。消费侧（claims 的 _RULES_CACHE /
# _ATTR_WORDS_CACHE）据此判断缓存是否失效。
# ★ 为什么放这里而不是让 register() 去清 claims 缓存：注册表是**叶子**，反向 import /
#   依赖消费层(claims) 会破封装（约束 #1/#2）。epoch 只对外暴露一个 int，零耦合。
_EPOCH: int = 0


def epoch() -> int:
    """注册表版本号（每次 register/restore 自增）。供消费侧判定缓存失效。"""
    return _EPOCH


def _bump_epoch() -> None:
    global _EPOCH
    _EPOCH += 1


def snapshot() -> Dict[str, DomainProfile]:
    """当前注册表快照（测试/演练隔离用；配合 `restore` 成对使用）。"""
    return dict(_PROFILES)


def restore(snap: Mapping[str, DomainProfile]) -> None:
    """从 `snapshot()` 还原注册表（测试隔离）；epoch+1 使消费侧缓存随之失效。"""
    merged = dict(snap)
    kinds = _kind_map(merged)
    _PROFILES.clear()
    _PROFILES.update(merged)
    _KIND_TO_DOMAIN.clear()
    _KIND_TO_DOMAIN.update(kinds)
    _bump_epoch()


def register(profile: DomainProfile) -> None:
    """登记/覆盖一张卡片（测试与拔插演练用；后写覆盖先写）。

    Raises:
        ProfileCoverageError: subject.kind 与其他卡冲突。
    """
    if not isinstance(profile, DomainProfile) or not profile.name:
        raise ProfileCoverageError("register 需要带 name 的 DomainProfile")
    merged = dict(_PROFILES)
    merged[profile.name] = profile
    kinds = _kind_map(merged)      # 冲突即抛（校验与派生同一处）
    _PROFILES.clear()
    _PROFILES.update(merged)
    _KIND_TO_DOMAIN.clear()
    _KIND_TO_DOMAIN.update(kinds)
    _bump_epoch()                  # 通知消费侧：注册表已变，缓存需失效


def load_profile(domain: str) -> DomainProfile:
    """按 domain 名取卡片（只供段，不做拼接）。

    Raises:
        ProfileCoverageError: 未注册的域（enabled 域走到这里 = coverage_gap，
            调用方必须显性传播，不静默回退；disabled 域由 enabled 前置判拦在前面）。
    """
    prof = _PROFILES.get(domain)
    if prof is None:
        raise ProfileCoverageError(
            f"未注册的领域 profile: {domain}（在 domain_profiles/ 加卡片）")
    return prof


def load_profiles(domains: Iterable[str]) -> Dict[str, DomainProfile]:
    """多域命中：命中的多域卡片都加载（同级，无主副）；段空 = 不挂载。"""
    return {d: load_profile(d) for d in (domains or ())}


def registered_domains() -> Tuple[str, ...]:
    """已装配（= 目录内有卡片）的域名清单。"""
    return tuple(sorted(_PROFILES))


def kind_to_domain(kind: str) -> str:
    """实体类型 → 领域名（各卡 subject.kind 派生）；未知返回空。"""
    return _KIND_TO_DOMAIN.get((kind or "").strip().lower(), "")


_CODE_PAT_CACHE: dict = {"epoch": -1, "pats": ()}


def subject_code_patterns() -> Tuple[str, ...]:
    """聚合各卡 `subject.code_pattern`（去重保序；无卡/无 subject ⇒ ()）。

    供框架侧做"代码形态"通用聚合（避免在 utils/chain 里硬编码 A 股 6 位正则）：
    调用方按需编译/拼接，领域新增/删除代码形态只改卡片。
    """
    ep = epoch()
    if _CODE_PAT_CACHE.get("epoch") == ep:
        return _CODE_PAT_CACHE.get("pats") or ()
    out: list = []
    for dom in registered_domains():
        try:
            prof = load_profile(dom)
        except Exception:
            continue
        subj = prof.subject
        pat = str(getattr(subj, "code_pattern", "") or "").strip() if subj is not None else ""
        if pat and pat not in out:
            out.append(pat)
    pats = tuple(out)
    _CODE_PAT_CACHE.update(epoch=ep, pats=pats)
    return pats
