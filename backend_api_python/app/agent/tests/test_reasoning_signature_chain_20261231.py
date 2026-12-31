# -*- coding: utf-8 -*-
"""reasoning_signature 保链回归（2026-12-31 openclaw 助手新增，修改文档 A-2）。

【为什么加它】保链失效的形态是「代码在、主链不生效、**零报错**」——没有测试就发现不了。
本测试用**假 client** 把两个方向都跑一遍，不需要网络、不需要 key。

【红了说明什么】保链断了：出站没存档，或入站没补回。深模型多轮对话会丢思维链。
"""
from __future__ import annotations

import asyncio
import importlib.util
import pathlib
import sys

AGENT = pathlib.Path(__file__).resolve().parents[1]


def _load():
    """按路径加载 qd_sdk/reasoning.py —— 不触发 app.agent 包 __init__（其依赖较重）。"""
    spec = importlib.util.spec_from_file_location(
        "_qd_reasoning_under_test", AGENT / "qd_sdk" / "reasoning.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class _Msg:
    def __init__(self, content, sig=None):
        self.content = content
        if sig is not None:
            self.reasoning_signature = sig


class _Choice:
    def __init__(self, msg):
        self.message = msg


class _Resp:
    def __init__(self, msg):
        self.choices = [_Choice(msg)]


class _FakeCompletions:
    """替身：记录收到的 messages，返回带 signature 的响应。"""

    def __init__(self):
        self.seen = []
        self.next_sig = "SIG_FROM_GATEWAY"

    async def create(self, **kw):
        msgs = kw.get("messages")
        # 拷一份快照（后续会被就地注入，必须在此刻记录）
        self.seen.append([dict(x) if isinstance(x, dict) else x for x in (msgs or [])])
        return _Resp(_Msg("助手的回答内容", self.next_sig))


class _FakeClient:
    def __init__(self):
        self.chat = type("C", (), {})()
        self.chat.completions = _FakeCompletions()


def test_outbound_signature_is_harvested():
    """出站：响应里的 reasoning_signature 必须被存入 store。"""
    r = _load()
    store = r.SignatureStore()
    client = _FakeClient()
    r.install_reasoning_signature_chain(client, store)

    asyncio.run(client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": "问"}]))
    assert len(store) == 1, f"响应侧未收割签名，store 长度 = {len(store)}"
    assert store.get("助手的回答内容") == "SIG_FROM_GATEWAY"


def test_inbound_signature_is_injected_back():
    """入站：下一轮历史里的 assistant 消息必须被补回 reasoning_signature。"""
    r = _load()
    store = r.SignatureStore()
    client = _FakeClient()
    r.install_reasoning_signature_chain(client, store)

    # 第 1 轮：拿到带签名的回答
    asyncio.run(client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": "第一问"}]))
    # 第 2 轮：把上一轮回答作为历史 assistant 消息发回去
    history = [
        {"role": "user", "content": "第一问"},
        {"role": "assistant", "content": "助手的回答内容"},
        {"role": "user", "content": "第二问"},
    ]
    asyncio.run(client.chat.completions.create(model="m", messages=history))

    sent = client.chat.completions.seen[-1]
    asst = [m for m in sent if isinstance(m, dict) and m.get("role") == "assistant"]
    assert asst, "测试自身有误：第二轮请求里没有 assistant 消息"
    assert asst[0].get("reasoning_signature") == "SIG_FROM_GATEWAY", (
        f"入站未补回 reasoning_signature —— 思维链会断。实际发出：{asst[0]}")


def test_missing_signature_is_silently_skipped():
    """网关不返回该字段时必须静默跳过，绝不报错（不是所有网关都给）。"""
    r = _load()
    store = r.SignatureStore()

    class _NoSig(_FakeCompletions):
        async def create(self, **kw):
            self.seen.append(kw.get("messages"))
            return _Resp(_Msg("没有签名的回答"))     # 无 reasoning_signature 属性

    client = _FakeClient()
    client.chat.completions = _NoSig()
    r.install_reasoning_signature_chain(client, store)
    asyncio.run(client.chat.completions.create(
        model="m", messages=[{"role": "user", "content": "问"}]))
    assert len(store) == 0, "无签名时不该存任何东西"


def test_install_is_idempotent_and_nonfatal():
    """重复安装不层层包裹；client 形状不对时静默退化、不抛错。"""
    r = _load()
    store = r.SignatureStore()
    client = _FakeClient()
    r.install_reasoning_signature_chain(client, store)
    first = client.chat.completions.create
    r.install_reasoning_signature_chain(client, store)
    assert client.chat.completions.create is first, "重复安装被层层包裹了"

    class _Bad:
        pass
    r.install_reasoning_signature_chain(_Bad(), store)   # 不该抛


def test_store_evicts_oldest_beyond_cap():
    """存档有上限，超出按插入序淘汰（防长跑进程无界增长）。"""
    r = _load()
    store = r.SignatureStore(max_entries=2)
    store.put("a", "SA")
    store.put("b", "SB")
    store.put("c", "SC")
    assert len(store) == 2
    assert store.get("a") is None, "最旧的未被淘汰"
    assert store.get("c") == "SC"
