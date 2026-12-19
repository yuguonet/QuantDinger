# -*- coding: utf-8 -*-
"""domain_router —— 域路由层（2026-12-19；通用 LLM 实现，零外部模型依赖）。

【职责边界·2026-12-19 收敛】本层**只做路由**：输入「消息 + 最近几轮上文」，
输出「涉及哪些域」。**不生成答复**——空域/闲聊由主链 `QDAgent.chat_reply`
用完整 messages 做一次无工具对话来回答。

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
组件：多一个模型缓存、镜像体积与下载依赖，收益只是省一次小 LLM 调用。路由调用
与 plan 主调用**并发**执行（`shadow_start/finish`），墙钟几乎不增加。

【开关】
  QD_DOMAIN_ROUTE=0            总开关（关 ⇒ 一律无域）
  QD_DOMAIN_ROUTE_LLM=0        只用正则/词面（离线测试用）
"""
from __future__ import annotations

import json
import os
import re
import threading
from typing import Dict, List, Optional, Tuple

from .log import logger

_SYSTEM_HEAD = ("你是任务域路由器。只判断用户消息涉及下列哪些域，不解答问题、"
                "不输出解释。")


def _env_on(key: str, default: str = "1") -> bool:
    return os.getenv(key, default).strip().lower() not in ("0", "false", "no", "off")


def enabled() -> bool:
    return _env_on("QD_DOMAIN_ROUTE")


def _routes() -> Dict[str, dict]:
    """路由声明（卡片 = 拔插事实源）：examples 语义样例 + patterns 强信号正则。"""
    from .domain_profiles import load_profile, registered_domains
    out: Dict[str, dict] = {}
    for dom in registered_domains():
        try:
            pol = load_profile(dom).policy
        except Exception:  # noqa: BLE001 —— 卡片异常跳过（fail-open）
            continue
        ex = tuple(str(x).strip() for x in (pol.get("routing_examples") or ())
                   if str(x).strip())
        pats = tuple(str(x).strip() for x in (pol.get("routing_patterns") or ())
                     if str(x).strip())
        if ex or pats:
            out[dom] = {"examples": ex, "patterns": pats}
    return out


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


def _parse_payload(text: str, valid: set) -> Tuple[List[str], str]:
    """解析模型 JSON：返回 (domains, primary)。域值必须精确匹配注册域名。"""
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.M).strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return [], ""
    try:
        obj = json.loads(m.group(0))
    except Exception:  # noqa: BLE001
        return [], ""
    if not isinstance(obj, dict):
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
    return doms, prim, str(content)


def route_domains(query: str, hint: str = "",
                  history: str = "") -> Dict[str, object]:
    """路由一条消息：{domains, primary, source}。**永不抛异常、不生成答复**。

    history：最近几轮 user/assistant 文本（可空）。有上文时模型能区分「继续上文」
    与「纯应答/闲聊」，避免「好的/继续」这类短句丢上下文。
    source: pattern(正则兜底) | llm | keyword(词面兜底) | off
    """
    empty = {"domains": [], "primary": "", "source": "off"}
    if not enabled():
        return empty
    routes = _routes()
    if not routes:
        return empty
    text = f"{query or ''} {hint or ''}".strip()
    if not text:
        return empty

    if _env_on("QD_DOMAIN_ROUTE_LLM"):
        try:
            doms, prim, _raw = _llm_route(text, routes, history=history)
            return {"domains": doms, "primary": prim, "source": "llm"}
        except Exception as e:  # noqa: BLE001 —— 路由失败不阻断主链
            logger.warning("[domain_router] LLM 选域失败(fail-open): %s: %s",
                           type(e).__name__, e)

    hits = _pattern_hits(text, routes)
    if hits:
        return {"domains": hits, "primary": hits[0], "source": "pattern"}
    try:
        from .routing import hit_domains
        kw = [d for d in hit_domains(text) if d in routes]
        if kw:
            return {"domains": kw, "primary": kw[0], "source": "keyword"}
    except Exception as e:  # noqa: BLE001
        logger.debug("[domain_router] 词面兜底失败: %s", e)
    return {"domains": [], "primary": "", "source": "keyword"}


# ---------------------------------------------------------------- 并发旁路
def shadow_start(query: str, hint: str = "", history: str = ""):
    """后台跑一次路由（与 plan 主调用并发）；返回 (thread, box)。"""
    box: Dict[str, object] = {}
    def _run() -> None:
        try:
            box["r"] = route_domains(query, hint, history=history)
        except Exception as e:  # noqa: BLE001
            box["e"] = e
    t = threading.Thread(target=_run, name="domain-route-shadow", daemon=True)
    t.start()
    return t, box


def shadow_finish(job, timeout: float = 3.0) -> Optional[Dict[str, object]]:
    """等旁路结果（超时即放弃，不影响主链）。"""
    if not job:
        return None
    t, box = job
    t.join(timeout)
    if t.is_alive():
        logger.debug("[domain_router] 路由旁路超时(%.1fs)，本轮跳过", timeout)
        return None
    return box.get("r")  # type: ignore[return-value]