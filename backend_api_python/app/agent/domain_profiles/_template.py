# -*- coding: utf-8 -*-
"""【新域模板】复制本文件改名 `<domain>.py` 填空，框架零改（2026-12-09 域拔插化）。

填空约定（详见 `域拔插化_设计方案.md` §3 / `__init__.py` 段模型）：
  · 固定段（subject/time）：不适用就整段 `None`（= 不挂载，无中性默认）；
    用就填全——缺字段**构造即炸**（卡片 import 时就暴露，别等盘中）。
  · 开放段（direction/level/exclude/prompts/policy/resolver_profile/
    domain_tools/patterns）：空 = 不挂载；prompts 空 = 走通用骨架（能力降级，
    静默不报警）；policy 空 = 框架默认。
  · domain_keywords：路由/归属词，空 = 不参与计分（per-claim 归属落继承规则）。
  · 新域三处同名（§7）：tools/<domain>/（工具）+ 本卡片 + resolvers/domain_resolvers/
    （实体解析器，subject.resolver 指过去）。
"""
from . import DomainProfile   # 段类型从注册表导入，勿本地重定义（防漂移）

PROFILE = DomainProfile(
    name="",                    # 与文件名同名（load_profile 按文件名寻址）
    subject=None,               # 固定段 typed，None=不挂载（不产标的类 claim）
    time=None,                  # 时间口径独立段，None=不挂载（不产 horizon/到期）
    direction={},               # {key: ((bull...), (bear...))}
    level={},                   # {subject.kind: (点位词...)}
    exclude={},                 # {key: 正则串}
    prompts={},                 # {key: LLM 段文本}；空=走骨架默认
    policy={},                  # {"horizon_default": ...}；空=框架默认
    resolver_profile={},        # {词表名: 正则串}；空=不注入
    domain_tools={},            # {细粒度域: (工具名...)}；空=无
    patterns={},                # 规则通道模式段；空=对应规则不挂载
    domain_keywords=(),         # 空=不参与计分
)
