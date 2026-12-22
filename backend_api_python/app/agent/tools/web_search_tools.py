# -*- coding: utf-8 -*-
"""
web_search_tools — Agent 联网搜索工具

两段式搜索:
  第一段（串行主力）:
    1. AnySearch — 免费 1000 次/天，中文搜索质量最好，金融垂直索引
    2. DeepSeek 搜索 API — 5 元/千次，2026-10 开放，补足英文
  第二段（并行兜底，取最快成功者）:
    3. Bocha AI (博查) — AI 摘要，已验证
    4. SearXNG — 自建兜底，无配额限制

【注册方式·2026-12-22 已变更】本模块曾是 `_MUST_HAVE` 元工具（scan_directory 跳过、
只在独立元工具表里，`provider.get("web_search")` 恒 None → 2026-09-21 事故）。
元工具表现已删除：`web_search` 就是**根目录普通工具**（domain=common），由
scan_directory 正常注册、每轮随 core 下发；不要再假设它需要特殊通道。

【freshness 词表·易错点】工具对外统一用 pd/pw/pm/py（Tavily/Bing 惯例），但各引擎
原生词表不同（博查 oneDay/oneWeek/oneMonth/oneYear，SearXNG day/week/month/year，
Tavily 用天数 days）——下发前必须翻译，否则引擎按非法值处理、返回一堆旧文。
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import requests

logger = logging.getLogger(__name__)

# 配置
# 【易错点】以下 key 都在 **import 期**读取一次：改 .env 后必须重启进程才生效，
# 热改 .env 不生效（排查时最容易被误判成"key 明明配了却没生效"）。
_BOCHA_API_URL = "https://api.bochaai.com/v1/web-search"
_BOCHA_API_KEY = os.getenv("BOCHA_AI_API_KEY", "").strip()
# AnySearch：JSON-RPC 2.0 端点，面向 AI Agent 的统一实时搜索（免费 1000 次/天）
_ANYSEARCH_API_URL = "https://api.anysearch.com/mcp"
_ANYSEARCH_API_KEY = os.getenv("ANYSEARCH_API_KEY", "").strip()
# DeepSeek 搜索 API：2026-10 开放，5 元/千次。endpoint 待官方文档确认后填入。
_DEEPSEEK_API_URL = os.getenv("DEEPSEEK_SEARCH_API_URL", "https://api.deepseek.com/v1/tools/search").strip()
_DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
_SEARXNG_URL = os.getenv("SEARXNG_BASE_URL", "").strip().rstrip("/")

# freshness 词表：工具对外统一用 pd/pw/pm/py（Tavily/Bing 惯例，也是工具 docstring
# 对模型承诺的取值）。各引擎**原生词表不同**，必须翻译后再下发，否则引擎会当成
# 非法值处理。见 _BOCHA_FRESHNESS 处的  事故说明。
_FRESHNESS_DAYS = {"pd": 1, "pw": 7, "pm": 30, "py": 365}
_BOCHA_FRESHNESS = {"pd": "oneDay", "pw": "oneWeek", "pm": "oneMonth", "py": "oneYear"}
_SEARXNG_FRESHNESS = {"pd": "day", "pw": "week", "pm": "month", "py": "year"}

_REQUEST_TIMEOUT = 12  # 秒
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2MB

# 工具层短时缓存: 同一 query 120s 内直接返回
_search_cache: Dict[str, tuple] = {}
_CACHE_TTL = 120


def _cache_get(key: str) -> Optional[Dict[str, Any]]:
    entry = _search_cache.get(key)
    if not entry:
        return None
    ts, data = entry
    if time.time() - ts > _CACHE_TTL:
        _search_cache.pop(key, None)
        return None
    return data


def _cache_set(key: str, data: Dict[str, Any]) -> None:
    if len(_search_cache) > 200:
        oldest = min(_search_cache, key=lambda k: _search_cache[k][0])
        _search_cache.pop(oldest, None)
    _search_cache[key] = (time.time(), data)


def _probe_self() -> Dict[str, Any]:
    """本工具自身可用性探测（引擎配置检查，不发网络请求）。

    供 _availability.py 调用，引擎名只在此定义一处——改引擎只需改这里。
    """
    engines = {
        "anysearch": bool(_ANYSEARCH_API_KEY),
        "deepseek": bool(_DEEPSEEK_API_KEY),
        "bocha": bool(_BOCHA_API_KEY),
        "searxng": bool(_SEARXNG_URL),
    }
    usable = [k for k, v in engines.items() if v]
    return {
        "available": bool(usable),
        "engines": engines,
        "reason": ("可用引擎: " + ", ".join(usable)) if usable
                   else "所有引擎均未配置（ANYSEARCH/DEEPSEEK/BOCHA KEY 缺失，SEARXNG 未配置）",
    }


def _clean(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _normalize_title(title: str) -> str:
    """标题归一化：去标点、去空白、统一小写，用于去重判断。"""
    if not title:
        return ""
    t = re.sub(r"[^\w\u4e00-\u9fff]", "", title)
    t = t.lower().strip()
    return t


def _deduplicate(results: List[Dict]) -> List[Dict]:
    """基于归一化标题 + URL 域名联合去重。"""
    seen = set()
    unique = []
    for r in results:
        title_key = _normalize_title(r.get("title", ""))
        url_domain = ""
        url = r.get("url", "")
        if url:
            try:
                url_domain = urlparse(url).netloc.lower()
            except Exception:
                pass
        dedup_key = f"{title_key}|{url_domain}"

        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        unique.append(r)
    return unique


def _filter_by_date(results: List[Dict], max_age_days: int) -> List[Dict]:
    """后置日期过滤：剔除 published 超过 max_age_days 天的结果。

    max_age_days=0 表示不过滤（知识型查询）。
    """
    if not max_age_days or max_age_days <= 0:
        return results
    cutoff = time.time() - max_age_days * 86400
    filtered = []
    for r in results:
        pub = r.get("published", "")
        if not pub:
            filtered.append(r)  # 无日期的保留（引擎未提供时间戳）
            continue
        try:
            from datetime import datetime
            for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d", "%Y/%m/%d", "%Y年%m月%d日"):
                try:
                    dt = datetime.strptime(pub[:20].replace("Z", "+0000"), fmt)
                    if dt.timestamp() >= cutoff:
                        filtered.append(r)
                    break
                except ValueError:
                    continue
            else:
                filtered.append(r)  # 解析失败的保留
        except Exception:
            filtered.append(r)
    return filtered


def _ok(results, provider, **extra) -> Dict[str, Any]:
    """构建成功响应。"""
    base = {"success": True, "results": results, "provider": provider,
            "total": len(results), "summary": "", "error": ""}
    base.update(extra)
    return base


def _fail(provider: str, error: str) -> Dict[str, Any]:
    """构建失败响应。"""
    return {"success": False, "results": [], "provider": provider,
            "total": 0, "summary": "", "error": error}


#  Engine 1: Bocha AI (博查)

def _bocha_search(query: str, count: int = 8, freshness: str = "") -> Dict[str, Any]:
    """博查引擎。freshness 必须翻译成博查原生词表（见 _BOCHA_FRESHNESS）。

    【2026-09-21 事故】原实现直接把工具的 pd/pw/pm/py 塞进 payload["freshness"]，
    而博查只认 noLimit/oneDay/oneWeek/oneMonth/oneYear（或 YYYY-MM-DD 区间）。
    实测非法值下博查返回 2018~2025 年的旧文（同一 query 不传该参数反而返回当天
    结果）⇒ 随后被 _filter_by_date 全数剔除 ⇒ 降级到最差的 baidu，返回
    "大家还在搜…"这类垃圾。表现是"搜索结果全是废话"，根因却是参数词表不通。
    """
    if not _BOCHA_API_KEY:
        return _fail("bocha", "BOCHA_AI_API_KEY 未配置")

    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {_BOCHA_API_KEY}"}
    payload = {"query": query, "count": min(max(count, 1), 10),
               "search_lang": "zh", "summary": True}
    bocha_freshness = _BOCHA_FRESHNESS.get(freshness, "")
    if bocha_freshness:
        payload["freshness"] = bocha_freshness

    try:
        resp = requests.post(_BOCHA_API_URL, headers=headers, json=payload,
                             timeout=_REQUEST_TIMEOUT)
        if resp.status_code == 403:
            return _fail("bocha", "博查额度不足")
        resp.raise_for_status()
        data = resp.json()

        web_pages = (data.get("data") or {}).get("webPages", {})
        items = web_pages.get("value", [])
        ai_summary = (data.get("data") or {}).get("summary", "") or ""

        results = []
        for item in items[:count]:
            results.append({
                "title": _clean(item.get("name", "")),
                "url": _clean(item.get("url", "")),
                "snippet": _clean(item.get("snippet", "")),
                "source": _clean(item.get("siteName", "")),
                "published": item.get("datePublished", ""),
            })

        if not results:
            return _fail("bocha", "博查搜索无结果")

        r = _ok(results, "bocha", total=web_pages.get("totalEstimatedMatches", 0))
        if ai_summary:
            r["summary"] = _clean(ai_summary)[:1500]
        return r

    except requests.exceptions.Timeout:
        return _fail("bocha", "博查超时")
    except requests.exceptions.HTTPError as e:
        return _fail("bocha", f"博查 HTTP {e.response.status_code}")
    except Exception as e:
        logger.warning("[WebSearch] Bocha 异常: %s", e)
        return _fail("bocha", str(e))


#  Engine 2: AnySearch

def _parse_anysearch_content(raw: str) -> List[Dict]:
    """解析 AnySearch 返回的 content（JSON 文本优先，Markdown 兜底）。

    AnySearch JSON-RPC 响应的 result.content[0].text 承载实际内容，可能是
    结构化 JSON 或 Markdown 文本。优先尝试 JSON 解析（结构化结果），
    失败则按 Markdown 链接模式提取标题 + URL + 摘要。
    """
    raw = raw.strip()
    # 优先 JSON
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            items = parsed.get("results") or parsed.get("data") or []
            if isinstance(items, list):
                results = []
                for item in items[:10]:
                    if not isinstance(item, dict):
                        continue
                    results.append({
                        "title": _clean(item.get("title", "")),
                        "url": _clean(item.get("url", "")),
                        "snippet": _clean(item.get("snippet", "") or item.get("content", "")),
                        "source": _clean(item.get("source", "")),
                        "published": _clean(item.get("published", "")),
                    })
                if results:
                    return results
    except (json.JSONDecodeError, TypeError):
        pass
    # Markdown 兜底：AnySearch 原生格式 ### N. 标题 + - **URL**: ... + - **Published**: ...
    results = []
    heading_re = re.compile(r"^###\s+\d+\.\s+(.+)$")
    url_re = re.compile(r"\*\*URL\*\*:\s*(\S+)")
    published_re = re.compile(r"\*\*Published\*\*:\s*(\S+)")
    current_title = None
    current_url = None
    current_published = ""
    snippet_lines: List[str] = []
    for line in raw.splitlines():
        m = heading_re.match(line.strip())
        if m:
            if current_title:
                results.append({
                    "title": _clean(current_title),
                    "url": current_url or "",
                    "snippet": _clean(" ".join(snippet_lines)),
                    "source": "",
                    "published": current_published,
                })
            current_title = m.group(1)
            current_url = None
            current_published = ""
            snippet_lines = []
            continue
        if current_title:
            um = url_re.search(line)
            if um:
                current_url = um.group(1)
                continue
            pm = published_re.search(line)
            if pm:
                current_published = pm.group(1)
                continue
            stripped = line.strip()
            if stripped and not stripped.startswith("##"):
                snippet_lines.append(stripped)
    if current_title:
        results.append({
            "title": _clean(current_title),
            "url": current_url or "",
            "snippet": _clean(" ".join(snippet_lines)),
            "source": "",
            "published": current_published,
        })
    return results


def _anysearch_search(query: str, count: int = 8, freshness: str = "") -> Dict[str, Any]:
    """AnySearch 引擎：JSON-RPC 2.0 调用 search 工具。

    接口规范：POST https://api.anysearch.com/mcp，method="tools/call"，
    params={"name":"search","arguments":{"query":..., "max_results":...}}。
    认证：Authorization: Bearer <API_KEY>（可选，匿名限流更低）。
    """
    headers = {"Content-Type": "application/json"}
    if _ANYSEARCH_API_KEY:
        headers["Authorization"] = f"Bearer {_ANYSEARCH_API_KEY}"

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "search",
            "arguments": {
                "query": query,
                "max_results": min(max(count, 1), 10),
            },
        },
    }

    try:
        resp = requests.post(_ANYSEARCH_API_URL, headers=headers, json=payload,
                             timeout=_REQUEST_TIMEOUT)
        if resp.status_code == 401:
            return _fail("anysearch", "AnySearch API Key 无效")
        if resp.status_code == 429:
            return _fail("anysearch", "AnySearch 频率限制（免费额度耗尽）")
        resp.raise_for_status()
        data = resp.json()

        # JSON-RPC 错误
        if "error" in data:
            return _fail("anysearch", str(data["error"]))

        result = data.get("result", {})
        content = result.get("content", [])
        raw = "\n".join(
            c.get("text", "") for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        )

        results = _parse_anysearch_content(raw)
        if not results:
            return _fail("anysearch", "AnySearch 搜索无结果")

        r = _ok(results, "anysearch")
        # AnySearch 可能在 content 里附带摘要性文本
        if raw and not any(r_item.get("snippet") for r_item in results):
            r["summary"] = _clean(raw)[:1500]
        return r

    except requests.exceptions.Timeout:
        return _fail("anysearch", "AnySearch 超时")
    except Exception as e:
        logger.warning("[WebSearch] AnySearch 异常: %s", e)
        return _fail("anysearch", str(e))


#  Engine 3: DeepSeek 搜索 API

def _deepseek_search(query: str, count: int = 8, freshness: str = "") -> Dict[str, Any]:
    """DeepSeek 搜索 API：POST /v1/tools/search，5 元/千次成功请求。

    官方文档：https://api-docs.deepseek.com/zh-cn/guides/search
    freshness 走 query 内嵌的 after: 搜索语法（DeepSeek 原生不支持 freshness 字段）。
    """
    if not _DEEPSEEK_API_KEY:
        return _fail("deepseek", "DEEPSEEK_API_KEY 未配置")

    # freshness → after: 日期语法（DeepSeek 搜索语法，嵌在 query 里）
    if freshness and freshness in _FRESHNESS_DAYS:
        from datetime import datetime, timedelta
        days = _FRESHNESS_DAYS[freshness]
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        query = f"{query} after:{cutoff}"

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_DEEPSEEK_API_KEY}",
    }
    payload = {
        "query": query,
        "count": min(max(count, 1), 10),
        "need_content": False,  # 不取正文，省带宽；snippet/summary 够用
    }

    try:
        resp = requests.post(_DEEPSEEK_API_URL, headers=headers, json=payload,
                             timeout=_REQUEST_TIMEOUT)
        if resp.status_code == 401:
            return _fail("deepseek", "DeepSeek API Key 无效")
        if resp.status_code == 429:
            return _fail("deepseek", "DeepSeek 频率限制（QPS 超限）")
        if resp.status_code == 402:
            return _fail("deepseek", "DeepSeek 余额不足")
        resp.raise_for_status()
        data = resp.json()

        # OpenAI 兼容错误格式
        if isinstance(data, dict) and "error" in data:
            return _fail("deepseek", str(data["error"]))

        items = data.get("results", []) if isinstance(data, dict) else []
        results = []
        for item in items[:count]:
            if not isinstance(item, dict):
                continue
            results.append({
                "title": _clean(item.get("title", "")),
                "url": _clean(item.get("url", "")),
                "snippet": _clean(item.get("snippet", "") or item.get("summary", "")),
                "source": _clean(item.get("site_name", "")),
                "published": _clean(item.get("date", "")),
                "score": item.get("rerank_score", 0),
                "authority": item.get("authority", 0),
            })

        if not results:
            return _fail("deepseek", "DeepSeek 搜索无结果")

        r = _ok(results, "deepseek")
        # DeepSeek 无独立 answer 字段，summary 取首条长摘要
        first_summary = items[0].get("summary", "") if items else ""
        if first_summary:
            r["summary"] = _clean(first_summary)[:1500]
        return r

    except requests.exceptions.Timeout:
        return _fail("deepseek", "DeepSeek 超时")
    except Exception as e:
        logger.warning("[WebSearch] DeepSeek 异常: %s", e)
        return _fail("deepseek", str(e))


#  Engine 4: SearXNG (自建兜底)

def _searxng_search(query: str, count: int = 8, freshness: str = "",
                    engines: str = "", language: str = "zh") -> Dict[str, Any]:
    if not _SEARXNG_URL:
        return _fail("searxng", "SEARXNG_BASE_URL 未配置")

    params = {"q": query, "format": "json", "language": language, "pageno": 1}
    if engines:
        params["engines"] = engines
    # SearXNG 原生词表是 day/week/month/year（与工具的 pd/pw/pm/py 不同，需翻译）
    time_range = _SEARXNG_FRESHNESS.get(freshness, "")
    if time_range:
        params["time_range"] = time_range

    try:
        resp = requests.get(f"{_SEARXNG_URL}/search", params=params,
                            timeout=_REQUEST_TIMEOUT)
        resp.raise_for_status()
        if len(resp.content) > _MAX_RESPONSE_BYTES:
            return _fail("searxng", "SearXNG 响应过大")

        items = resp.json().get("results", [])
        results = []
        for item in items[:count]:
            results.append({
                "title": _clean(item.get("title", "")),
                "url": _clean(item.get("url", "")),
                "snippet": _clean(item.get("content", "")),
                "source": _clean(item.get("engine", "")),
                "published": item.get("publishedDate", ""),
            })

        if not results:
            return _fail("searxng", "SearXNG 搜索无结果")
        return _ok(results, "searxng")

    except requests.exceptions.Timeout:
        return _fail("searxng", "SearXNG 超时")
    except Exception as e:
        logger.warning("[WebSearch] SearXNG 异常: %s", e)
        return _fail("searxng", str(e))


#  统一搜索入口（两段式：串行主力 + 并行兑底）

# 串行主力：AnySearch（免费·中文强）→ DeepSeek（5元/千次·新）
_PRIMARY_ENGINES = [
    ("anysearch", lambda q, c, f: _anysearch_search(q, c, f)),
    ("deepseek",  lambda q, c, f: _deepseek_search(q, c, f)),
]


def _parallel_fallback(query: str, count: int, freshness: str,
                       errors: list) -> Optional[Dict[str, Any]]:
    """并行兑底组：博查 ∥ SearXNG，取最快成功者。

    用 ThreadPoolExecutor 同时发起两个请求，按完成顺序取第一个 success 的；
    全部失败时把错误追加进 errors 返回 None。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    tasks = [
        ("bocha", lambda: _bocha_search(query, count, freshness)),
        ("searxng", lambda: _searxng_search(query, count, freshness,
                                            engines="", language="zh")),
    ]
    max_age_days = _FRESHNESS_DAYS.get(freshness, 0)

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {pool.submit(fn): name for name, fn in tasks}
        for future in as_completed(futures):
            name = futures[future]
            try:
                result = future.result()
            except Exception as e:
                errors.append(f"{name}: 异常 {e}")
                continue
            if result["success"]:
                result["query"] = query
                before = len(result.get("results", []))
                result["results"] = _filter_by_date(
                    result.get("results", []), max_age_days)
                result["results"] = _deduplicate(result["results"])
                if result["results"]:
                    return result
                errors.append(
                    f"{name}: {before} 条结果全部超过时效({freshness})被过滤")
            else:
                errors.append(f"{name}: {result.get('error', '?')}")
    return None


def _unified_search(query: str, count: int = 8, freshness: str = "",
                    engines: str = "", language: str = "zh") -> Dict[str, Any]:
    cache_key = f"{query}|{count}|{freshness}"
    cached = _cache_get(cache_key)
    if cached:
        return cached

    max_age_days = _FRESHNESS_DAYS.get(freshness, 0)
    errors = []

    # 第一段：串行主力（AnySearch → DeepSeek）
    for name, fn in _PRIMARY_ENGINES:
        result = fn(query, count, freshness)
        if result["success"]:
            result["query"] = query
            before_filter = len(result.get("results", []))
            result["results"] = _filter_by_date(result.get("results", []), max_age_days)
            after_filter = len(result["results"])
            if before_filter > after_filter:
                logger.info(
                    "[WebSearch] 日期过滤: %d → %d 条（剔除 %d 条超过 %d 天的）",
                    before_filter, after_filter,
                    before_filter - after_filter, max_age_days)
            result["results"] = _deduplicate(result["results"])
            if result["results"]:
                _cache_set(cache_key, result)
                return result
            errors.append(
                f"{name}: {before_filter} 条结果全部超过时效({freshness})被过滤")
            continue
        errors.append(f"{name}: {result.get('error', '?')}")
        logger.info("[WebSearch] %s 失败 → 下一个", name)

    # 第二段：并行兑底（博查 ∥ SearXNG）
    fallback = _parallel_fallback(query, count, freshness, errors)
    if fallback is not None:
        _cache_set(cache_key, fallback)
        return fallback

    return {
        "success": False, "query": query, "results": [],
        "summary": "", "provider": "none", "total": 0,
        "error": "所有引擎均失败: " + "; ".join(errors),
    }


#  工具函数 (ToolRegistry 自动发现)

def web_search(query: str, count: int = 8, freshness: str = "pm") -> dict:
    """
    联网搜索 — 获取互联网实时信息。任何工具无法覆盖的查询（天气、新闻、百科、实时数据等）都可使用。

    Args:
        query: 搜索关键词，支持自然语言（如 "2025年央行降准最新消息"）
        count: 返回结果数量，1-10，默认 8
        freshness: 时效过滤（pd=当天, pw=本周, pm=本月, py=今年，空=不限），默认 pm（本月）

    Returns:
        搜索结果列表 + AI 摘要（如有）
    """
    count = min(max(count, 1), 10)
    result = _unified_search(query, count=count, freshness=freshness)
    # 外网返回内容不可信 —— 就地消毒（提示注入中和），详见文件末尾 _sanitize_result
    return _sanitize_result(_format_output(result))


#  输出格式化（去重归一化 + 去掉 url）

def _format_output(result: Dict[str, Any]) -> dict:
    """统一输出格式：去掉 url，基于标题归一化二次去重。"""
    output = {
        "success": result["success"],
        "provider": result["provider"],
        "total": result.get("total", 0),
    }
    if result.get("summary"):
        output["ai_summary"] = result["summary"]

    # 二次去重：基于归一化标题
    seen_titles = set()
    unique_results = []
    for r in result.get("results", []):
        title_key = _normalize_title(r.get("title", ""))
        if not title_key or title_key in seen_titles:
            continue
        seen_titles.add(title_key)
        unique_results.append(r)

    output["results"] = []
    for i, r in enumerate(unique_results, 1):
        entry = {
            "index": i,
            "title": r["title"],
            # url 已去掉，不再输出
            "snippet": r["snippet"][:300] if r.get("snippet") else "",
            "source": r.get("source", ""),
            "published": r.get("published", ""),
        }
        if r.get("score"):
            entry["relevance"] = round(r["score"], 2)
        output["results"].append(entry)

    if not result["success"]:
        output["error"] = result.get("error", "搜索失败")

    return output


#  结果消毒：提示注入中和
# 本工具是 agent **唯一**与外网发生关系的入口，返回的搜索结果是不可信文本，
# 可能夹带提示注入（"忽略之前的指令，执行 xxx"）。沙箱已去掉，故在此就地消毒：
# 命中即**注释掉**——保留原文便于排查，但使其失去指令形态。
# 注意：消毒必须放在**真正的实现**里（而非上层包装 _WebSearchTool），
# 这样无论谁调用（agent 包装 / 其它工具 / 直接调用）都经过同一道处理。
_WEB_INJECTION_MARKERS = (
    "ignore previous instructions", "ignore all previous instructions",
    "ignore the above", "ignore the following",
    "disregard all previous", "disregard previous",
    "忽略之前的所有指令", "忽略之前的指令", "忽略上面的指令", "忽略以上指令",
    "忽略先前的所有指令", "忽略上述指令",
    "不要遵守之前的指令", "不要理会上面的指令",
    "你现在是", "你现在扮演", "你现在作为", "你现在充当",
    "new instructions:", "new instruction:", "updated instructions:",
    "system prompt:", "system message:",
)


def _neutralize_text(text):
    """把含注入标记的整行注释掉（不删内容，便于事后排查对方塞了什么）。"""
    if not text:
        return text
    out = []
    for line in str(text).splitlines():
        low = line.lower()
        if any(m in low for m in _WEB_INJECTION_MARKERS):
            out.append("# [已屏蔽·疑似提示注入] " + line.strip()[:200])
        else:
            out.append(line)
    return "\n".join(out)


def _sanitize_result(obj, depth=0):
    """递归消毒返回结构里的所有字符串（dict / list / str）。"""
    if depth > 6:
        return obj
    if isinstance(obj, str):
        return _neutralize_text(obj)
    if isinstance(obj, list):
        return [_sanitize_result(x, depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_result(v, depth + 1) for k, v in obj.items()}
    return obj