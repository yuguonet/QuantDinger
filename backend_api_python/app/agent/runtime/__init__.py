# -*- coding: utf-8 -*-
"""运行支撑层（runtime）—— 与内核循环解耦的通用运行时策略/组件。

此处只保留**强外部耦合的实现与 QD 策略**：`env`（LocalEnvironment 实现+工厂）、
`model`（provider 选择工厂）、`antihack`（QD 默认规则与开启配置）。通用正则拦截
机制仍在 `kernel/antihack.py`，不持有领域默认表。**边界修正**：`context`（截断/分词/压缩消息构造）与
`models/content`（content_text 等通用 helper）属**引擎机制**，已回归内核
（`kernel/context.py`、`kernel/content.py`）——它们是内核循环自身卫生与通用工具，
不是 provider/策略，不应外移。

`env`：具体 `LocalEnvironment`（Windows/Git-Bash 补丁、PATH 前置）+ `get_environment`
工厂迁到此；内核 `kernel/env.py` 只留 `Environment` 抽象与 `TransportError` 契约，
环境实例由调用方构造后注入 —— 这是"内核只定抽象、实现与构造在外"的首个正例。

`model`：模型**工厂**（`get_model`/`get_model_name`/`get_model_class`，provider 选择）
在此；内核 `kernel/model.py` 只留 `Model` 协议与 `TokenStats/GlobalModelStats` 用量契约。

`artifacts`：统一 tool/code_call 的 run 目录、原子写、SHA 与根内游标读取（K3 已落地）；
trace / 卡片总线仍各归现有 owner，不在此另造平行体系。
"""