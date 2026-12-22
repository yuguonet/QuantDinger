# -*- coding: utf-8 -*-
"""
组合根 / 对外单例入口（不是 Flask 蓝图——蓝图在 flask_app.py）。

职责：加载 .env 与配置 → 构造 memory / skills / RAG retriever → 持有进程级
`agent = QDAgentService(...)` 单例，并提供同步入口 `run_agent()`。
调用方：flask_app.py（web 路由）、cli.py、message_queue.py、cron/脚本。
"""
from __future__ import annotations

import os
import logging
from types import SimpleNamespace

from .constants import get_agent_max_steps
from .skills_adapter import QDSkillAdapter
from .memory import LocalMemory, PostgresMemory
from .qd_service import QDAgentService
from .session_names import normalize_session_id

logger = logging.getLogger(__name__)

# ---------- 加载 .env（Flask/uvicorn 入口需要显式加载）----------
try:
    from dotenv import load_dotenv
    _dotenv_path = os.path.join(os.path.dirname(__file__), "..", "..", ".env")
    load_dotenv(_dotenv_path, override=False)
except ImportError:
    pass

# ---------- 配置（来自 backend_api_python/.env）----------
VERSION = "1.0.0"
AGENT_ENV = os.getenv("AGENT_ENV", "development")


# （环境解析 fail-safe(用户 )）env 数字解析无 ValueError 兜底时,
# 一个"abc"会让整 agent 包 import 失败、整个后端起不来。统一走 fail-safe
# helper:非数字/空值回落默认;不抛错。范式与 qd_config._context_window 同款。
def _safe_int(key: str, default: int) -> int:
    """H·env 单源（2026-12-17 审计 C7）：委托 utils/env_helpers 统一实现——
    本地副本与单一源漂移面消除（min_value 语义等变体以单一源为准）。"""
    from .utils.env_helpers import _env_int as _canonical
    # min_value=None：旧实现接受任意整数（含 0/负）——OPENAI_MAX_TOKENS=0 类
    # 语义保真（canonical 默认 min_value=1 会把 0 回落 default，行为漂移）。
    return _canonical(key, default, min_value=None, log=True)


def _safe_float(key: str, default: float) -> float:
    from .utils.env_helpers import _env_float as _canonical
    # min_value=None：旧实现接受任意浮点（含负）——语义保真（同 int 口径）。
    return _canonical(key, default, min_value=None, log=True)


LLM_PROVIDER     = os.getenv("LLM_PROVIDER", "")
# 2026-12-08 审计修复（配置双真源）：展示模型对齐 llm.py 实际解析链
# AGENT_LLM_MODEL → {PROVIDER}_MODEL → OPENAI_MODEL（legacy 回落）→ qwen-plus（legacy 默认）
LLM_MODEL        = (os.getenv("AGENT_LLM_MODEL", "")
                    or os.getenv(f'{LLM_PROVIDER.upper()}_MODEL', '')
                    or os.getenv("OPENAI_MODEL", "qwen-plus"))
LLM_API_KEY      = os.getenv("OPENAI_API_KEY", "")
LLM_BASE_URL     = os.getenv("OPENAI_BASE_URL")
LLM_TEMPERATURE  = _safe_float("AGENT_LLM_TEMPERATURE", 0.1)
LLM_MAX_TOKENS   = _safe_int("OPENAI_MAX_TOKENS", 16384)
MEMORY_MAX_HISTORY = _safe_int("AGENT_MEMORY_MAX_HISTORY", 2000)
MEMORY_BACKEND    = os.getenv("MEMORY_BACKEND", "local").lower()
DATABASE_URL      = os.getenv("DATABASE_URL", "")
# 步数语义对齐：AGENT_MAX_STEPS 旧语义 = CodeAgent 代码轮数,
# mimo 语义 = 模型查询次数（一次查询可带多个工具调用）。1 轮 ≈ 2~3 次查询,
# 线性放大 QD_STEP_SCALE（默认 3）；精确控制用 QD_STEP_LIMIT 直接覆盖。
# （fail-safe）QD_STEP_LIMIT/QD_STEP_SCALE 非数字时回落默认(不抛错)。
_step_scale = _safe_int("QD_STEP_SCALE", 3)
_step_limit_raw = (os.getenv("QD_STEP_LIMIT") or "").strip()
_step_limit = _safe_int("QD_STEP_LIMIT", 0) if _step_limit_raw else 0
MAX_TOOL_ROUNDS = _step_limit or max(1, get_agent_max_steps() * max(1, _step_scale))  # 统一常量源 constants.py（审计 B2）
#历史共享会话名（仅作兼容常量保留；新写入一律经 session_names.normalize_session_id
#分桶，空值/legacy 'default' 会派生独立桶 —— 见 ，）。
DEFAULT_SESSION_ID = "default"

# ---------- settings 兼容对象（cli.py / flask_app.py 使用）----------
settings = SimpleNamespace(
    version=VERSION,
    env=AGENT_ENV,
    llm=SimpleNamespace(
        provider=LLM_PROVIDER,
        qd_provider=LLM_PROVIDER,
        model=LLM_MODEL,
        api_key=LLM_API_KEY,
        base_url=LLM_BASE_URL,
        temperature=LLM_TEMPERATURE,
        max_tokens=LLM_MAX_TOKENS,
    ),
    memory=SimpleNamespace(max_history=MEMORY_MAX_HISTORY),
)

# ---------- 初始化 ----------
# 这里原先是 `llm = create_llm({...})`，持一个全局 LLM 实例供
# chain/skill_brewer 复用（`agent_mod.llm`）。旧自建 llm/ 包已退役，LLM 出口统一到
# `app.agent.llm.complete()`（mimo models 驱动，内部按 provider+model+timeout 缓存
# Model 实例），不再需要一个进程级单例对象 —— 酿造侧已改为直接调 complete()。
# 配置展示仍走上面的 `settings.llm`（纯 SimpleNamespace，不含连接）。

if MEMORY_BACKEND == "postgres" and DATABASE_URL:
    memory = PostgresMemory(
        dsn=DATABASE_URL,
        max_messages=MEMORY_MAX_HISTORY,
    )
    logger.info("使用 PostgresMemory: %s", DATABASE_URL.replace("://", "://***@"))
elif MEMORY_BACKEND == "postgres" and not DATABASE_URL:
    logger.warning("MEMORY_BACKEND=postgres 但 DATABASE_URL 未设置，回退 LocalMemory")
    memory = LocalMemory(max_messages=MEMORY_MAX_HISTORY)
else:
    memory = LocalMemory(max_messages=MEMORY_MAX_HISTORY)

# 技能适配器
skills = QDSkillAdapter()

# RAG 检索器
# 三路召回：向量(llama.cpp本地) + PostgreSQL FTS + 关键词 + Reranker精排
from .qd_config import _safe_env_int as _safe_env_int, _safe_env_float as _safe_env_float
RAG_TOP_K = _safe_env_int("RAG_TOP_K", 5)
RAG_SCORE_THRESHOLD = _safe_env_float("RAG_SCORE_THRESHOLD", 0.5)
EMBEDDING_PROVIDER = os.getenv("EMBEDDING_PROVIDER", "")  # llamacpp / dashscope / openai
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "")
EMBEDDING_BASE_URL = os.getenv("EMBEDDING_BASE_URL", "")
EMBEDDING_API_KEY = os.getenv("EMBEDDING_API_KEY", "")

# Reranker 配置
RERANKER_PROVIDER = os.getenv("RERANKER_PROVIDER", "")  # local / api
RERANKER_MODEL = os.getenv("RERANKER_MODEL", "BAAI/bge-reranker-v2-m3")
RERANKER_API_URL = os.getenv("RERANKER_API_URL", "")
RERANKER_API_KEY = os.getenv("RERANKER_API_KEY", "")
RERANK_TOP_K = _safe_env_int("RERANK_TOP_K", 20)  # RRF 后送入 reranker 的数量

# 聊天历史检索开关（.env 中设置 CHAT_HISTORY_SEARCH_ENABLED=true 启用）
CHAT_HISTORY_SEARCH_ENABLED = os.getenv("CHAT_HISTORY_SEARCH_ENABLED", "").lower() in ("true", "1", "yes")

def _build_reranker():
    """构建 Reranker 精排模型。"""
    if not RERANKER_PROVIDER:
        return None
    try:
        from .rag.retriever import BGEReranker
        use_api = RERANKER_PROVIDER.lower() == "api"
        reranker = BGEReranker(
            model_path=RERANKER_MODEL,
            use_api=use_api,
            api_url=RERANKER_API_URL,
            api_key=RERANKER_API_KEY,
        )
        logger.info("[RAG] Reranker 已启用: provider=%s model=%s", RERANKER_PROVIDER, RERANKER_MODEL)
        return reranker
    except Exception as e:
        logger.warning("[RAG] Reranker 初始化失败: %s", e)
        return None


def _build_retriever():
    """构建 RAG 检索器。"""
    try:
        from .rag import EmbeddingModel, QdrantVectorStore, Retriever, KeywordRetriever, MultiRouteRetriever, RetrieverRoute

        routes = []

        # 路线 1: 向量检索（llama.cpp 本地 Embedding + PostgreSQL 存储）
        if DATABASE_URL and EMBEDDING_PROVIDER:
            try:
                embedding = EmbeddingModel(
                    provider=EMBEDDING_PROVIDER,
                    model=EMBEDDING_MODEL,
                    api_key=EMBEDDING_API_KEY,
                    base_url=EMBEDDING_BASE_URL,
                )
                from .rag.pg_vector_store import PgVectorStore
                vector_store = PgVectorStore(
                    dsn=DATABASE_URL,
                    embedding=embedding,
                    score_threshold=RAG_SCORE_THRESHOLD,
                )
                vector_retriever = Retriever(
                    vector_store=vector_store,
                    top_k=RAG_TOP_K,
                    score_threshold=RAG_SCORE_THRESHOLD,
                )
                routes.append(RetrieverRoute("vector", vector_retriever, weight=1.0))
                logger.info("[RAG] 向量检索已启用: provider=%s model=%s", EMBEDDING_PROVIDER, EMBEDDING_MODEL)
            except Exception as e:
                logger.warning("[RAG] 向量检索初始化失败，跳过: %s", e)

        # 路线 2: PostgreSQL 全文搜索（从 qd_analysis_memory）
        if DATABASE_URL:
            try:
                from .rag.postgres_fts import PostgresFTSRetriever
                fts_retriever = PostgresFTSRetriever(dsn=DATABASE_URL, top_k=RAG_TOP_K)
                routes.append(RetrieverRoute("fts", fts_retriever, weight=0.8))
                logger.info("[RAG] PostgreSQL FTS 已启用")
            except Exception as e:
                logger.warning("[RAG] PostgreSQL FTS 初始化失败: %s", e)

        # 路线 3: 聊天历史全文检索（PG FTS，需开启总开关）
        if CHAT_HISTORY_SEARCH_ENABLED and MEMORY_BACKEND == "postgres":
            try:
                from .rag.retriever import ChatHistoryRetriever
                chat_history_retriever = ChatHistoryRetriever(
                    memory=memory,
                    top_k=RAG_TOP_K,
                    weight=0.4,  # 聊天记录权重低于知识文档，避免噪音干扰
                )
                routes.append(RetrieverRoute("chat_history", chat_history_retriever, weight=0.4))
                logger.info("[RAG] 聊天历史检索已启用 (PG FTS)")
            except Exception as e:
                logger.warning("[RAG] 聊天历史检索初始化失败: %s", e)

        # 路线 4: 关键词召回（从 qd_analysis_memory 加载历史分析）
        try:
            kw_docs = _load_analysis_memory_docs()
            if kw_docs:
                keyword_retriever = KeywordRetriever(documents=kw_docs, top_k=RAG_TOP_K)
                routes.append(RetrieverRoute("keyword", keyword_retriever, weight=0.6))
                logger.info("[RAG] 关键词召回已启用: %d 条文档", len(kw_docs))
        except Exception as e:
            logger.warning("[RAG] 关键词召回初始化失败: %s", e)

        if not routes:
            logger.warning("[RAG] 无可用检索路线，RAG 禁用")
            return None

        # 构建 Reranker
        reranker = _build_reranker()

        # 单路召回直接返回
        if len(routes) == 1 and not reranker:
            return routes[0].retriever

        # 多路召回 + RRF + 精排
        return MultiRouteRetriever(
            routes=routes,
            top_k=RAG_TOP_K,
            reranker=reranker,
            rerank_top_k=RERANK_TOP_K,
        )

    except Exception as e:
        logger.warning("[RAG] 初始化失败: %s", e)
        return None


def _load_analysis_memory_docs() -> list:
    """从 qd_analysis_memory 加载历史分析文档，供关键词召回。

    **P2-8（2026-12-15）**：表名收敛 `QD_ANALYSIS_MEMORY_TABLE` env（pack 化后
    pack 声明表名，对齐 rag/postgres_fts.py:51 `table` 参数先例）；默认值保现状。
    """
    if not DATABASE_URL:
        return []
    conn = None
    try:
        import os as _os
        import psycopg2
        from .rag._doc_item import doc_item
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=5)
        cur = conn.cursor()
        _table = _os.getenv("QD_ANALYSIS_MEMORY_TABLE", "qd_analysis_memory")
        cur.execute("""
            SELECT summary, decision, symbol, created_at
            FROM """ + _table + """
            WHERE summary IS NOT NULL AND summary != ''
            ORDER BY created_at DESC
            LIMIT 500
        """)
        docs = []
        for row in cur.fetchall():
            summary, decision, symbol, created_at = row
            # 文档条目统一走 rag._doc_item.doc_item（content 截断+metadata 信封）
            docs.append(doc_item(decision=decision, symbol=symbol,
                                 summary=summary, created_at=created_at,
                                 source="analysis_memory"))
        cur.close()
        return docs
    except Exception as e:
        logger.debug("[RAG] 加载 analysis_memory 失败: %s", e)
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


retriever = _build_retriever()

# 模式：固定 task；执行形态：固定 CodeAgent（AGENT_TYPE 仅作声明校验）
# ——历史曾有 ToolCallingAgent 双形态设想，现架构仅支持 code（工具=Python 函数，
# 沙箱真 CPython 执行）。AGENT_TYPE 配其它值将在启动时告警并强制按 code 运行。
_agent_type = os.getenv("AGENT_TYPE", "code").strip().lower()
if _agent_type != "code":
    logging.getLogger(__name__).warning(
        "[启动] AGENT_TYPE=%s 不受支持，本系统仅支持 CodeAgent 形态，已按 code 运行", _agent_type)
# 工具架构：
#   - ToolProvider 统一注册（tools/ 通用 + 子目录领域工具），一次扫描两种输出（函数 + schema）
#   - 必选工具（tools/ 根目录 common 工具 + 执行层动词）随 core 每轮下发
#     （2026-12-22 去元工具表：web_search/format_result 已是根目录普通工具，
#      不再单独走 tools=[] 注入）
#   - 领域工具 → executor.custom_tools，LLM 通过统一发现口 search_resources 检索、activate_tools 激活
#   - 全量工具 schema → planning YAML {{tool_list}}，供外部 plan 引用工具名
#   - 统一发现口：list_resources/search_resources 是唯一发现入口（skill/tool/
#     capability 级联）；旧 5 发现动词（list_tools/search_tools/list_skills/list_capabilities/
#     search_capabilities）已从工具面摘除、实现保留为内部 API；执行层动词不动
_mode = "task"
logger.info(
    "QuantDinger Agent 启动: %s 模式 | %d 技能 | provider=%s model=%s",
    _mode, len(skills), LLM_PROVIDER, LLM_MODEL,
)

# ---------- 启动自检：工具可用性探测（P5-1 勘误：原注释称惰性 import 不触发失实——import 期即跑）----------
# 2026-12-15 口径勘误（路线图 A9）：原'惰性初始化——import 不再触发'为假句
# （实测 import 期即跑）——已删假句；启动自检 + 首次实例化触发。TOOL_AVAILABILITY 仅供启动日志，
# 实际可用性文本由 qd_tool_face._tool_availability_text() 每轮独立探测。
TOOL_AVAILABILITY: dict = {}
_WARMUP: dict = {"done": False}


def _startup_init() -> None:
    """首次实例化时跑一次：工具可用性探测 + 工具面预热。"""
    global TOOL_AVAILABILITY, _WARMUP
    if _WARMUP.get("done"):
        return
    from .tools._availability import probe_tools
    TOOL_AVAILABILITY = probe_tools()
    for _name, _d in sorted(TOOL_AVAILABILITY.items()):
        if _d.get("available"):
            logger.info("[启动自检] 工具可用: %s —— %s", _name, _d.get("reason", ""))
        else:
            logger.warning("[启动自检] 工具不可用: %s —— %s（该能力本进程不可用，已写入工具地图）",
                           _name, _d.get("reason", ""))
    from .qd_agent import warmup_tool_face
    _WARMUP = warmup_tool_face()
    if not _WARMUP.get("done"):
        logging.getLogger(__name__).warning(
            "[启动] 工具面未预热成功（%s），首条消息将懒加载", _WARMUP.get("error", "未知"))


# ---------- Agent 实例（mimoagent 执行核， 一步到位） ----------
_startup_init()  # 模块加载完成后立即执行一次（P5-1 勘误：注释原写"惰性"失实——本行在 import 期触发；真惰性化需改首次 chat 触发，留 P5 尾巴）
# 旧 TaskAgent/graph/nodes/llm 适配层已退役；对外契约不变（chat/run_agent）。
# 技能读取/记忆/RAG 均已工具化（tools/skill_tools、memory_tools、knowledge）；
# 记忆近史 + RAG 命中由 QDAgentService 自动预取（体验与旧注入管线等价）。
agent = QDAgentService(
    memory=memory,
    retriever=retriever,
    skills=skills,
    agent_config={
        "step_limit": MAX_TOOL_ROUNDS,
        # 服务级可用性事实（工具地图会照此标注，避免模型调用必失败的服务）
        "service_availability": {"search_knowledge": retriever is not None},
    },
)

# 注：旧「启动期预热（NodeContext.init_tools）」已随 nodes.py 退役；
# 工具注册改由 QDAgent._build_tool_registry 在会话首建时一次性完成（同样有进程内缓存）。


def run_agent(message: str, session_id: str = None, timeout: int = 300) -> str:
    """统一同步入口：Flask / CLI / Cron 等所有调用方都走这里。

    内部处理事件循环 + LLM 客户端重置，调用方无需关心 async 细节。

    ★ P2（2026-12-03）：`session_id=None`/空/legacy 'default' 派生独立桶，
    不再与交互问答共用 default（防一次性脚本/播报污染历史）。

    Args:
        message: 用户消息
        session_id: 会话 ID；None/空/'default' → 自动派生独立桶
        timeout: 超时秒数，0 表示不超时
    """
    session_id = normalize_session_id(session_id, source="adhoc")
    # CR-2 修复（2026-12-17 审计）：直调路径预绑定 run_id + 登记 _active——
    # 超时停止位此前按 session_id 翻译（_active 仅 worker 路径登记）⇒ 直调
    # 孤儿 run 翻不出目标、全程烧 token 不自停；且会话粒度会误杀同会话邻居 run。
    from app.agent.qd_hooks import ensure_run_id
    from app.agent.message_queue import _register_active, _clear_active
    _run_id = ensure_run_id(session_id)
    _register_active(_run_id, session_id)
    import asyncio
    loop = asyncio.new_event_loop()
    try:
        coro = agent.chat(message, session_id=session_id)
        if timeout > 0:
            try:
                resp = loop.run_until_complete(asyncio.wait_for(coro, timeout=timeout))
            except asyncio.TimeoutError:
                # P1-3（2026-12-14）+ CR-2：wait_for 超时只取消等待侧协程——worker
                # 线程仍跑完整轮（继续烧 token）。置**run 级**停止位让 run 在步边界
                # 协作自停（qd_service 步边界探针读 current_run_id 查 is_stop_requested_run）。
                from app.agent.message_queue import request_stop_run
                request_stop_run(_run_id)
                return "[run_error] 超过 %ss 未完成" % timeout
        else:
            resp = loop.run_until_complete(coro)
        return resp.content or ""
    finally:
        _clear_active(_run_id)
        # 不再 close 共享 LLM 客户端（审计）：全局唯一 OpenAILLM 的 AsyncOpenAI
        # 客户端绑定创建它的 event loop，任务级 close/复用会造成跨 loop 竞态与并发误杀。
        # 连接池随进程存活，进程退出由 OS 回收； 记录的 "Event loop is closed"
        # 其根源正是跨 loop 复用 + 任务级 close 的组合，close 只会加重而非解决。
        loop.close()


# ---------- 盘后回溯评估 Worker ----------
try:
    # worker 只能有一个——此前 `chain.evaluator` 与 `app.agent.chain.evaluator`
    # 是**两个模块实例**（sys.path 双路径导入 + 裸名/全名混用），
    # 各自的 `_eval_thread` 互不可见 ⇒ `is_alive()` 防重入失效 ⇒ 同进程双 worker、
    # 日志双份、每次盘后评估跑两遍。
    # 根治办法是**只保留一种导入口径**（现统一裸名），不是"选哪个名字"——
    # 只要两种写法并存，换哪个名字都会再长出第二份。护栏：qd_smoke.py::test_29。
    from .chain.evaluator import start_eval_worker
    start_eval_worker()
    logger.info("盘后回溯评估 worker 已启动")
except Exception as e:
    logger.warning("eval worker 启动失败: %s", e)
