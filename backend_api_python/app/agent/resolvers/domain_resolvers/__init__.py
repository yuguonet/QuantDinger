# -*- coding: utf-8 -*-
"""domain_resolvers — 各域实体解析器（拔插单元第三处，域拔插化 §7）。

新域三处同名：tools/<domain>/（工具）+ domain_profiles/<domain>.py（卡片）
+ 本目录 <domain>.py（实体解析器，由卡片 SubjectProfile.resolver 直接类引用）。
词表单向注入：resolver 构造时收卡片 resolver_profile，不反向 load_profile。
"""
