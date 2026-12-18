# -*- coding: utf-8 -*-
"""retrieve — 工具/技能统一检索层（K0 原型）。

域只是检索先验，不是硬隔阂；见 index.py 头部说明。
"""
from .index import ToolDoc, ToolIndex, RESIDENT_DEFAULT  # noqa: F401

__all__ = ["ToolDoc", "ToolIndex", "RESIDENT_DEFAULT"]