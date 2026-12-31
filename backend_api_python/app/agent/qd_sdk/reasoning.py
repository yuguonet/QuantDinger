# -*- coding: utf-8 -*-
"""qd_sdk.reasoning —— reasoning_signature 保链（2026-12-31 openclaw 助手新增，修改文档 A-2）。

【问题】SDK 主链用自带的 `OpenAIChatCompletionsModel`，**完全不经过**本仓
`models/openai_chat.py`（全仓 `grep "openai_chat|models\\." qd_sdk/` 零命中）。而
`reasoning_signature` 的保链实现在后者（`models/openai_chat.py:153-235`），其调用链是
`runtime/model.py → llm.py::complete/acomplete`。于是：代码在、测试可能绿、**主链不生效、零报错**。
`llm.py:27` 自述该能力用于「部分网关 withholding 推理明文，丢了会**切断思维链**」。
同样被绕过的还有 tenacity 5 次指数退避、流式聚合、token 统计。

【为什么包在 client.chat.completions.create 这一层 —— 实测得来，不是猜的】
  · 曾考虑在 **input items** 层注入（把 reasoning_signature 加到 assistant 输入项）。
    实测**行不通**：`Converter.items_to_messages()` 直接抛
    `UserError: Unhandled item type or structure: {'role':'assistant', ..., 'reasoning_signature': ...}`
    —— SDK 的输入转换器不认这个额外键（openai-agents 0.30.0 实测）。
  · 而在 `client.chat.completions.create(messages=...)` 这一层，assistant 消息上的
    `reasoning_signature` **可以原样透传**（此时已过 Converter，是 OpenAI chat 格式裸 dict）。
  ⇒ 故切入点选在 create，不碰 SDK 内部 `_fetch_response`（那个随版本变，太脆）。

【两个方向】
  ① 出站（响应→存档）：从 `resp.choices[i].message.reasoning_signature` 取出，按
     「assistant 内容指纹」存进 `_SignatureStore`；
  ② 入站（历史→请求）：`create(messages=...)` 里每条 role=="assistant" 的消息，
     若指纹命中存档，就把 signature 补回该消息，让网关能续上思维链。
  ⚠️ 用**内容指纹**而非下标对齐：多轮/回炉/裁剪后下标会漂移，内容指纹才稳。

【易错点】
  · 流式与非流式都要取：流式在 `delta.reasoning_signature`（见 models/openai_chat.py:157）；
  · 网关不返回该字段时**必须静默跳过**（不是所有网关都给），不能因此报错；
  · 存档是进程内的、按 host 实例隔离的 —— 不做全局单例，避免跨会话串味；
  · 只处理 dict 形态的 messages；SDK 传进来的已是 dump 兼容的 dict（`_to_dump_compatible`）。
"""
from __future__ import annotations

import hashlib
import logging
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

__all__ = ["SignatureStore", "install_reasoning_signature_chain", "extract_signature_from_message"]

#: 指纹长度：够区分且省内存（16 hex = 64 bit，碰撞概率在本用途下可忽略）
_FP_LEN = 16
#: 存档上限：超出按插入序淘汰（防长跑进程无界增长）
_MAX_ENTRIES = 512


def _fp(text: Any) -> str:
    """assistant 内容指纹 —— 用内容而非下标对齐（下标在多轮/回炉/裁剪后会漂移）。"""
    if not isinstance(text, str):
        return ""
    t = text.strip()
    if not t:
        return ""
    return hashlib.sha1(t.encode("utf-8", "replace")).hexdigest()[:_FP_LEN]


class SignatureStore:
    """assistant 内容指纹 → reasoning_signature 的进程内存档（按实例隔离，非全局单例）。"""

    __slots__ = ("_m", "_max")

    def __init__(self, max_entries: int = _MAX_ENTRIES) -> None:
        self._m: Dict[str, str] = {}
        self._max = int(max_entries)

    def put(self, content: Any, sig: Optional[str]) -> None:
        k, v = _fp(content), (sig or "").strip()
        if not k or not v:
            return                      # 无内容或无签名 ⇒ 不存（网关不给是常态）
        if len(self._m) >= self._max and k not in self._m:
            # 插入序淘汰最旧（dict 保序）
            try:
                self._m.pop(next(iter(self._m)))
            except StopIteration:
                pass
        self._m[k] = v

    def get(self, content: Any) -> Optional[str]:
        k = _fp(content)
        return self._m.get(k) if k else None

    def __len__(self) -> int:
        return len(self._m)


def extract_signature_from_message(msg: Any) -> Optional[str]:
    """从一条响应 message / delta 上取 reasoning_signature（取不到返回 None，不报错）。"""
    if msg is None:
        return None
    sig = getattr(msg, "reasoning_signature", None)
    if sig is None and isinstance(msg, dict):
        sig = msg.get("reasoning_signature")
    if isinstance(sig, str) and sig.strip():
        return sig.strip()
    return None


def _harvest_from_response(resp: Any, store: SignatureStore) -> int:
    """从 ChatCompletion 响应里收割 signature 入档，返回收割条数（旁路，异常不外抛）。"""
    n = 0
    try:
        for ch in (getattr(resp, "choices", None) or []):
            msg = getattr(ch, "message", None)
            sig = extract_signature_from_message(msg)
            if sig:
                store.put(getattr(msg, "content", None), sig)
                n += 1
    except Exception as e:              # noqa: BLE001 —— 保链是增强面，失败绝不阻断主链
        logger.debug("[reasoning] 响应侧收割失败（忽略）: %s", e)
    return n


def _inject_into_messages(messages: Any, store: SignatureStore) -> Any:
    """给 messages 里的 assistant 消息补回 reasoning_signature（就地改 dict，返回原对象）。"""
    if not isinstance(messages, Iterable) or isinstance(messages, (str, bytes)):
        return messages
    try:
        for m in messages:
            if not isinstance(m, dict) or m.get("role") != "assistant":
                continue
            if m.get("reasoning_signature"):
                continue                                # 已有就不覆盖
            sig = store.get(m.get("content"))
            if sig:
                m["reasoning_signature"] = sig
    except Exception as e:              # noqa: BLE001
        logger.debug("[reasoning] 请求侧注入失败（忽略）: %s", e)
    return messages


def install_reasoning_signature_chain(client: Any, store: SignatureStore
                                      ) -> SignatureStore:
    """把保链接到一个 AsyncOpenAI 实例上（包 `chat.completions.create`）。

    Args:
        client: `openai.AsyncOpenAI` 实例（SDK 的 `OpenAIChatCompletionsModel` 内部持有）。
        store:  本 host 专属的 `SignatureStore`（传新实例即可隔离会话）。

    Returns:
        传入的 store（便于调用方持有并在测试中断言）。

    幂等：同一 client 重复调用不会层层包裹（打标记 `_qd_reasoning_wrapped`）。
    """
    comp = getattr(getattr(client, "chat", None), "completions", None)
    orig = getattr(comp, "create", None)
    if comp is None or orig is None:
        logger.debug("[reasoning] client 无 chat.completions.create，跳过保链安装")
        return store
    if getattr(comp, "_qd_reasoning_wrapped", False):
        return store                                    # 幂等

    async def _create(*args: Any, **kwargs: Any) -> Any:
        # 入站：给历史 assistant 消息补回 signature
        if "messages" in kwargs:
            _inject_into_messages(kwargs.get("messages"), store)
        resp = await orig(*args, **kwargs)
        # 出站：非流式直接收割；流式的 signature 在 chunk.delta 上，交由
        # `harvest_from_stream_chunk()` 由调用方在消费 chunk 时调用（见下）。
        if not kwargs.get("stream"):
            _harvest_from_response(resp, store)
        return resp

    try:
        comp.create = _create                           # type: ignore[assignment]
        comp._qd_reasoning_wrapped = True               # type: ignore[attr-defined]
    except Exception as e:              # noqa: BLE001 —— 包不上就退化，不阻断
        logger.debug("[reasoning] 安装保链失败（退化为不保链）: %s", e)
    return store


def harvest_from_stream_chunk(chunk: Any, store: SignatureStore,
                              acc_content: Dict[int, List[str]]) -> None:
    """流式路径：从一个 ChatCompletionChunk 收割 signature。

    Args:
        chunk: SDK 消费到的 chunk 对象。
        store: 同一个 `SignatureStore`。
        acc_content: 调用方维护的 `{choice_index: [内容片段...]}`，用于在流结束时拼出
            完整 assistant 内容以生成指纹（流式下 delta 只有片段，签名可能出现在任意一片）。

    用法（调用方在流式循环内）：
        for chunk in stream:
            harvest_from_stream_chunk(chunk, store, acc)
            ...
        # 流结束后，acc 里已按 index 累积；签名与内容在 chunk 层面同时到齐时即可入档。
    """
    try:
        for ch in (getattr(chunk, "choices", None) or []):
            idx = int(getattr(ch, "index", 0) or 0)
            delta = getattr(ch, "delta", None)
            if delta is None:
                continue
            piece = getattr(delta, "content", None)
            if isinstance(piece, str) and piece:
                acc_content.setdefault(idx, []).append(piece)
            sig = extract_signature_from_message(delta)
            if sig:
                # 签名片可能先于/后于内容片到达 ⇒ 用当前已累积内容做指纹；
                # 若此刻还没有内容，暂存到特殊键，由下次内容到达时再归档。
                content_now = "".join(acc_content.get(idx) or [])
                if content_now:
                    store.put(content_now, sig)
                else:
                    acc_content.setdefault(-1 - idx, []).append(sig)   # 暂存签名
    except Exception as e:              # noqa: BLE001
        logger.debug("[reasoning] 流式收割失败（忽略）: %s", e)
