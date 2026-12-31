# -*- coding: utf-8 -*-
"""qd_sdk —— OpenAI Agents SDK 接管层（2026-12-30 建）。

【定位】移植期并行子树：`QD_AGENT_RUNTIME=sdk` 时才启用，默认 legacy 走旧链路。
【约束】本包是新框架装配层，保持轻薄；领域资产仍在 tools/ / chain/ / cards/ / domain_packs/。
【易错点】包内不写领域名（约束 #2）；新框架依赖只在这里 import，不污染主链模块顶层。
"""
