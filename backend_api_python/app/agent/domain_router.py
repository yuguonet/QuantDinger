# -*- coding: utf-8 -*-
"""domain_router —— 域路由层（2026-12-19；通用 LLM 实现，零外部模型依赖）。

【职责边界·2026-12-19 收敛】本层**只做路由**：输入「消息 + 最近几轮上文」，
输出「涉及哪些域」。**不生成答复**——空域（含聊天/常识/天气这类无域请求）由
主链 run 直接回答：core 层基础工具（`tools/` 根目录 common + mimo 原生，
见 `qd_config.CORE_TOOL_DOMAINS`）默认下发，不再走"无工具直答"（2026-12-20
用户反馈：空域曾因无 web_search 而答"无法查询天气"）。

【为什么不让路由直接答】路由是无状态窄任务、被要求只输出 JSON；答复是有状态
开放对话。把答复塞进路由 ⇒ 丢上下文、编造、格式跑偏（实测天气被编成「2024-05-20
晴 28℃」）。主流做法（vLLM SR SAAR / Azure Model Router / LangGraph stateful
router）都是「上下文进路由、答复出主链」。

【为什么带 history】多轮里「好的/继续/那第二个呢」单看当前句无法判域。vLLM SR
SAAR 自带 session memory、Azure Model Router 续会话时考虑 earlier turns ⇒ 给
路由喂最近几轮是主流做法，不是补丁。判定口径：
  · 明确继续/指代追问（继续/接着/第二个/那……呢/改成……）⇒ 回上文域；
  · 纯应答/寒暄（好的/嗯/收到/谢谢）⇒ 空域，交主链用完整上下文回应。

【三层信号】
  1. 卡片 `policy.routing_patterns`：强信号正则（文件后缀/traceback/涨停…），
     作为**兜底**（LLM 不可用/关闭时）与提示词里的关键词提示；
  2. 通用 LLM：system 里动态列域（名称 + 卡片 `routing_examples`），只输出
     `{"domains":[...],"primary":"..."}`；
  3. 词面命中（`routing.hit_domains`）：LLM 与正则都无结果时的最后兜底。
  多标签：LLM 输出 0..n 个；`primary` 必须在 `domains` 内。全部为空 ⇒ 无域（chat）。

【为什么不用 embedding 模型】用户裁定不引入 `BAAI/bge-small-zh-v1.5` 之类的外部
组件：多一个模型缓存、镜像体积与下载依赖，收益只是省一次小 LLM 调用。

【延迟口径（2026-12-20 校正）】路由与 plan **不是**并发关系：空域要决定「跳过
plan 直接 chat」，该判定必须先于 plan LLM（`qd_plan.plan_prerun`），原
`shadow_start/finish` 并发旁路从未接线、已删除。现在的口径：
  · 正则**单域**命中 ⇒ 直接定域，不再付路由 LLM（`QD_DOMAIN_ROUTE_PATTERN_FIRST`
    默认开；多域命中仍交 LLM——正则没有 primary/多标签优先级信息）；
  · 未命中 ⇒ 路由 LLM（窄任务、64 token）→ 串行进 plan；这是 chat 短路的结构性
    成本，`report.route_ms` 单独计量，便于与 plan 段对账。

【开关】
  QD_DOMAIN_ROUTE=0                 总开关（关 ⇒ 一律无域）
  QD_DOMAIN_ROUTE_LLM=0             只用正则/词面（离线测试用）
  QD_DOMAIN_ROUTE_PATTERN_FIRST=0   关掉「正则单域短路」，回退 LLM 优先
"""
from __future__ import annotations

import json
import re
from typing import Dict, List, Optional, Tuple

from .log import logger

_SYSTEM_HEAD = ("你是任务域路由器。只判断用户消息涉及下列哪些域，不解答问题、"
                "不输出解释。")


def enabled() -> bool:
    from .agent_config import RouteConfig
    return RouteConfig.from_env().domain_route


def _routes_status() -> Tuple[Dict[str, dict], List[str]]:
    """路由声明 + 装载失败的域列表（卡片 = 拔插事实源）。"""
    from .domain_profiles import load_profile, registered_domains
    out: Dict[str, dict] = {}
    failed: List[str] = []
    for dom in registered_domains():
        try:
            pol = load_profile(dom).policy
        except Exception:  # noqa: BLE001 —— 卡片异常跳过（fail-open），但登记 degraded
            failed.append(dom)
            continue
        ex = tuple(str(x).strip() for x in (pol.get("routing_examples") or ())
                   if str(x).strip())
        pats = tuple(str(x).strip() for x in (pol.get("routing_patterns") or ())
                     if str(x).strip())
        if ex or pats:
            out[dom] = {"examples": ex, "patterns": pats}
    return out, failed


def _routes() -> Dict[str, dict]:
    """路由声明（兼容旧调用）。"""
    return _routes_status()[0]


def _pattern_hits(text: str, routes: Dict[str, dict]) -> List[str]:
    hits = []
    for dom, spec in routes.items():
        for p in spec["patterns"]:
            try:
                if re.search(p, text, re.I):
                    hits.append(dom)
                    break
            except re.error:  # 卡片写错正则：跳过该条，不拖垮路由
                logger.warning("[domain_router] 非法正则(跳过): %s %r", dom, p)
    return hits


def _system_prompt(routes: Dict[str, dict], has_history: bool = False) -> str:
    lines = [_SYSTEM_HEAD, "可用域："]
    for dom, spec in routes.items():
        ex = "；".join(spec["examples"][:6]) or "（无样例）"
        kw = "、".join(spec["patterns"]) if spec["patterns"] else "无"
        lines.append(f"- {dom}：典型问题——{ex}。关键词提示：{kw}")
    lines.append('只输出一行 JSON：{"domains":["域"],"primary":"域"}。')
    if has_history:
        # 多轮接续（2026-12-19 用户反馈）：只看当前短句会丢上下文。喂最近几轮后，
        # 由模型区分「继续上文」与「纯应答」——前者必须回域进主链。
        lines.append('若提供了[会话上文]：明确继续/指代追问（继续/接着/第二个/'
                     '那……呢/改成……）⇒ 返回上文任务的域；纯应答/寒暄（好的/嗯/'
                     '收到/谢谢）⇒ 空域。')
    lines.append('不涉及任何域时 domains 为 []、primary 为空。'
                 '可多选；primary 必须在 domains 内；不得输出其它内容。')
    return "\n".join(lines)


class _RouteParseError(ValueError):
    """LLM 输出**存在但不可用**（空内容/非 JSON/域名全非法）。

    与「合法空域」严格区分：模型明确回 `{"domains":[]}` 才是 chat；解析失败必须
    回落正则/词面，否则一次坏输出会让金融/代码任务被当成闲聊直答（P1，2026-12-20）。
    """


def _payload_obj(text: str) -> Optional[dict]:
    """从模型输出里取 JSON 对象（去 ```json 围栏）；取不到返回 None。"""
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.M).strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return None
    return obj if isinstance(obj, dict) else None


def _payload_is_ok(text: str, valid: set) -> bool:
    """结构合法且「至少一个域名落在注册表」或「显式空域」。

    域名全非法（如模型凭印象给 `software`）按**解析失败**处理——它同样是坏输出，
    不得当成 chat 短路。
    """
    obj = _payload_obj(text)
    if obj is None:
        return False
    raw = obj.get("domains", [])
    if not isinstance(raw, list):
        return False
    raw_doms = [str(d).strip() for d in raw if str(d).strip()]
    if not raw_doms:
        return True
    return any(d in valid for d in raw_doms)


def _parse_payload(text: str, valid: set) -> Tuple[List[str], str]:
    """解析模型 JSON：返回 (domains, primary)。域值必须精确匹配注册域名。"""
    obj = _payload_obj(text)
    if obj is None:
        return [], ""
    raw = obj.get("domains")
    if not isinstance(raw, list):
        raw = []
    doms: List[str] = []
    for d in raw:
        d = str(d).strip()
        if d in valid and d not in doms:
            doms.append(d)
    prim = str(obj.get("primary") or "").strip()
    if prim not in doms:
        prim = doms[0] if doms else ""
    return doms, prim


def _llm_route(query: str, routes: Dict[str, dict],
               history: str = "") -> Tuple[List[str], str, str]:
    """通用 LLM 选域（窄任务）。返回 (domains, primary, raw)。

    history：最近几轮 user/assistant 文本（可为空）。有上文时模型才能判断
    「这条短句是上一轮任务的追问」还是「纯应答/闲聊」——否则「好的/继续」会被
    误判，接不上上一轮（用户 2026-12-19 反馈）。

    Raises:
        _RouteParseError: 输出存在但不可用（空内容/非 JSON/域名全非法）。
            调用方 `route_domains` 据此回落正则/词面——**不要**把坏输出当 chat。
    """
    from .llm import complete as _complete
    user = (query or "")
    if history:
        user = f"[会话上文]\n{history}\n\n[当前消息]\n{user}"
    msgs = [
        {"role": "system", "content": _system_prompt(routes, bool(history))},
        {"role": "user", "content": user[:1600]},
    ]
    resp = _complete(msgs, max_tokens=64, timeout=40.0,
                     model_kwargs={"thinking": {"type": "disabled"}})
    content = getattr(resp, "content", "") or ""
    if isinstance(content, list):
        content = "".join(str(x.get("text", "")) if isinstance(x, dict) else str(x)
                          for x in content)
    doms, prim = _parse_payload(str(content), set(routes))
    # P1（2026-12-20）：解析失败 ≠ 合法空域。坏输出必须抛出，让 route_domains
    # 回落正则/词面；否则「LLM source + 空域」会被 plan_prerun 当成闲聊直答，
    # 跳过预选与工具链（实测 probe：无效 JSON ⇒ 空域 ⇒ 无工具回答）。
    if not _payload_is_ok(str(content), set(routes)):
        raise _RouteParseError("LLM 输出无合法域（非 JSON 或域名全部未注册）")
    return doms, prim, str(content)


def route_domains(query: str, hint: str = "",
                  history: str = "") -> Dict[str, object]:
    """路由一条消息：{domains, primary, source}。**永不抛异常、不生成答复**。

    history：最近几轮 user/assistant 文本（可空）。有上文时模型能区分「继续上文」
    与「纯应答/闲聊」，避免「好的/继续」这类短句丢上下文。
    source: pattern(正则兜底) | llm | keyword(词面兜底) | off
    degraded: **路由 LLM 尝试过但不可用**（异常/坏输出）⇒ 后续走正则/词面兜底。
        与「确定性单域先行(pattern)」「LLM 关闭」区分开：那两种是设计内路径，不算降级。
        消费方（qd_plan）据此在**规划之前**先做一次外部方法检索（版本3流程）。
    """
    empty = {"domains": [], "primary": "", "source": "off", "degraded": False}
    if not enabled():
        return empty
    routes, _failed = _routes_status()
    if _failed:
        logger.warning("[domain_router] 路由 profile 装载失败（已跳过，degraded=True）: %s",
                       ",".join(_failed))
    if not routes:
        # 全部 profile 装载失败或无路由项：必须标 degraded，域策略可能静默缺席。
        return {"domains": [], "primary": "", "source": "off",
                "degraded": bool(_failed)}
    text = f"{query or ''} {hint or ''}".strip()
    if not text:
        return {**empty, "degraded": bool(_failed)}

    hits = _pattern_hits(text, routes)
    # 确定性优先（2026-12-20）：正则**单域**命中即定域，省掉一次路由 LLM。
    # 多域命中仍交 LLM——正则没有 primary/多标签优先级信息；无命中同理（含
    # 「闲聊 vs 隐式任务」的判定，必须问 LLM）。
    from .agent_config import RouteConfig
    _rc = RouteConfig.from_env()
    if len(hits) == 1 and _rc.domain_route_pattern_first:
        return {"domains": hits, "primary": hits[0], "source": "pattern",
                "degraded": bool(_failed)}

    degraded = False
    if _rc.domain_route_llm:
        try:
            doms, prim, _raw = _llm_route(text, routes, history=history)
            return {"domains": doms, "primary": prim, "source": "llm",
                    "degraded": bool(_failed)}
        except _RouteParseError as e:
            # 坏输出 ≠ 空域：必须继续往下走正则/词面兜底。
            logger.warning("[domain_router] LLM 输出不可用，回落正则/词面: %s", e)
            degraded = True
        except Exception as e:  # noqa: BLE001 —— 路由失败不阻断主链
            logger.warning("[domain_router] LLM 选域失败(fail-open): %s: %s",
                           type(e).__name__, e)
            degraded = True

    if hits:
        return {"domains": hits, "primary": hits[0], "source": "pattern",
                "degraded": bool(degraded or _failed)}
    try:
        from .routing import hit_domains
        kw = [d for d in hit_domains(text) if d in routes]
        if kw:
            return {"domains": kw, "primary": kw[0], "source": "keyword",
                    "degraded": bool(degraded or _failed)}
    except Exception as e:  # noqa: BLE001
        logger.debug("[domain_router] 词面兜底失败: %s", e)
    return {"domains": [], "primary": "", "source": "keyword",
            "degraded": bool(degraded or _failed)}