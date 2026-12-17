"""
QuantDinger Python API - Flask application factory.
"""
import os as _os

# 【2026-10-13 · P5 导入现代化 / 2026-10-14 补刀】**本文件不得把任何目录塞进 sys.path。**
#
# ── 历史包袱（2026-10-14 清除）──
# 早期这里把 `app/` 插到 sys.path[0]，动机有两条，均已失效：
#   ① 让 `app/nanobot/` 遮蔽 pip 里的 nanobot-ai —— 2026-10-14 实测
#      `app/nanobot/` 已不存在、pip 里也没有 nanobot（find_spec 返回 None）；
#   ② 让 legacy 包内裸名导入（`from chain.store import ...`）成立 —— P5 起
#      包内改相对导入、包外改绝对导入（`from app.agent.chain.evaluator import
#      start_eval_worker`），单一 module 名 `app.agent.*`，不再需要注入。
#
# ── 保留注入的代价（实测，`tmp/probe_app_dir_syspath_20261014.py`）──
# `app/` 在 sys.path 会让 11 个顶层目录名变成全进程裸名：
#   agent / utils / routes / services / config / data / data_sources /
#   data_providers / market_cn / market_store / watchlist
# 于是 `app.agent` 与裸名 `agent`、`app/agent/utils` 与 `app/utils` 都能各加载成
# **两个 module 对象** —— 这正是事故 M-1（模块级单例双份、状态互不可见）与
# D-13（同名目录 grep/IDE 易串）的共同成因。历史上还被别处的一次 insert 打翻过
# （2026-10-02：`skills/market-screener/common.py` 误插 `app/` ⇒ 9 个 finance 工具
#  模块静默跳过，工具面 101→91 无人察觉）。
#
# ── 为什么删得掉（有效消费方 = 0）──
# 全仓扫裸名 import 指向 `app/*` 的命中只有三处，且**移除前后都 import 失败**：
#   · `app/market_store/plugin_api.py:48,322` —— `app/market_store/__init__.py`
#     是空文件，本来就拿不到 `MarketStore`（`_HAS_DEPS` 早就是 False）；
#   · `scripts/calibrate_scores.py:22` —— 只挂了 backend 根，`utils.calibration`
#     并不存在（该脚本本就断链）；
#   · 原 `app/agent/tmp/*.bak.py`（备份文件）—— 该目录已于 2026-10-14 整体移入
#     `del/agent_tmp_20261014/`，此处仅为当时的复核记录。
# 动态加载路径也不依赖它：`app/agent/cron/cron_worker.py` 与 `app/routes/cron.py`
# 走 `resolve_function_path()` 给裸名补包前缀后才 `importlib.import_module`，
# `app/agent/capabilities/scanner.py` 挂的是 backend 根而不是 `app/`。
#
# 红线守在 `tests/test_v6_app_dir_syspath.py`：**子进程级**验证 `import app` 之后
# `app/` 不得出现在 sys.path、裸名不得解析进 `app/`；源码级用 AST 禁止本文件
# 出现任何 `sys.path.insert/append`（文本匹配会被注释里的字样骗过）。

import math
import logging
import traceback

from app.utils.logger import setup_logger, get_logger


def _safe_json_dumps(obj, **kwargs):
    """Recursively sanitize NaN/Inf then serialize."""
    import json
    return json.dumps(_sanitize(obj), **kwargs)


def _sanitize(obj):
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            return None
        return obj
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj

logger = get_logger(__name__)

# Global singletons (avoid duplicate strategy threads).
_trading_executor = None
_pending_order_worker = None


def get_trading_executor():
    """Get the trading executor singleton."""
    global _trading_executor
    if _trading_executor is None:
        from app.services.trading_executor import TradingExecutor
        _trading_executor = TradingExecutor()
    return _trading_executor


def get_pending_order_worker():
    """Get the pending order worker singleton."""
    global _pending_order_worker
    if _pending_order_worker is None:
        from app.services.pending_order_worker import PendingOrderWorker
        _pending_order_worker = PendingOrderWorker()
    return _pending_order_worker


def start_polymarket_worker():
    """[DISCONNECTED] Polymarket后台任务 — 已断开，不启动"""
    logger.info("Polymarket worker is disconnected (code preserved, not started)")
    return
    # ── Original code below (preserved) ──
    try:
        from app.services.polymarket_worker import get_polymarket_worker
        get_polymarket_worker().start()
    except Exception as e:
        logger.error(f"Failed to start Polymarket worker: {e}")


def start_portfolio_monitor():
    """Start the portfolio monitor service if enabled.
    
    To enable it, set ENABLE_PORTFOLIO_MONITOR=true.
    """
    import os
    enabled = os.getenv("ENABLE_PORTFOLIO_MONITOR", "true").lower() == "true"
    if not enabled:
        logger.info("Portfolio monitor is disabled. Set ENABLE_PORTFOLIO_MONITOR=true to enable.")
        return
    
    # Avoid running twice with Flask reloader
    debug = os.getenv("PYTHON_API_DEBUG", "false").lower() == "true"
    if debug:
        if os.environ.get("WERKZEUG_RUN_MAIN") != "true":
            return
    
    try:
        from app.services.portfolio_monitor import start_monitor_service
        start_monitor_service()
    except Exception as e:
        logger.error(f"Failed to start portfolio monitor: {e}")


def start_pending_order_worker():
    """Start the pending order worker (disabled by default in paper mode).

    To enable it, set ENABLE_PENDING_ORDER_WORKER=true.
    """
    import os
    # Local deployment: default to enabled so queued orders can be dispatched automatically.
    # To disable it, set ENABLE_PENDING_ORDER_WORKER=false explicitly.
    if os.getenv('ENABLE_PENDING_ORDER_WORKER', 'true').lower() != 'true':
        logger.info("Pending order worker is disabled (paper mode). Set ENABLE_PENDING_ORDER_WORKER=true to enable.")
        return
    try:
        get_pending_order_worker().start()
    except Exception as e:
        logger.error(f"Failed to start pending order worker: {e}")


def start_usdt_order_worker():
    """Start the USDT order background worker.

    Periodically scans pending/paid USDT orders and checks on-chain status.
    Ensures orders are confirmed even if the user closes the browser after payment.
    Only starts if USDT_PAY_ENABLED=true.
    """
    import os
    if str(os.getenv("USDT_PAY_ENABLED", "False")).lower() not in ("1", "true", "yes"):
        logger.info("USDT order worker not started (USDT_PAY_ENABLED is not true).")
        return

    # Avoid running twice with Flask reloader
    debug = os.getenv("PYTHON_API_DEBUG", "false").lower() == "true"
    if debug:
        if os.environ.get("WERKZEUG_RUN_MAIN") != "true":
            return

    try:
        from app.services.usdt_payment_service import get_usdt_order_worker
        get_usdt_order_worker().start()
    except Exception as e:
        logger.error(f"Failed to start USDT order worker: {e}")


def start_sector_history_scheduler():
    """启动板块历史采集调度器（仅在 SECTOR_HISTORY_ENABLED=true 时）

    每日收盘后 15:30 采集行业板块 & 概念板块排名存入 feather，
    保留 ~200 天（~6.5 个月），供趋势/周期/预测分析使用。
    """
    import os
    if os.getenv("SECTOR_HISTORY_ENABLED", "false").lower() != "true":
        logger.info("Sector history scheduler is disabled. Set SECTOR_HISTORY_ENABLED=true to enable.")
        return

    debug = os.getenv("PYTHON_API_DEBUG", "false").lower() == "true"
    if debug and os.environ.get("WERKZEUG_RUN_MAIN") != "true":
        return

    try:
        from app.market_cn.sector_history import SectorHistoryScheduler

        scheduler = SectorHistoryScheduler()
        scheduler.start()
    except Exception as e:
        logger.error(f"Failed to start sector history scheduler: {e}")


def restore_running_strategies():
    """
    Restore running strategies on startup.
    Local deployment: only restores IndicatorStrategy.
    """
    import os
    # You can disable auto-restore to avoid starting many threads on low-resource hosts.
    if os.getenv('DISABLE_RESTORE_RUNNING_STRATEGIES', 'false').lower() == 'true':
        logger.info("Startup strategy restore is disabled via DISABLE_RESTORE_RUNNING_STRATEGIES")
        return
    try:
        from app.services.strategy import StrategyService
        
        strategy_service = StrategyService()
        trading_executor = get_trading_executor()
        
        running_strategies = strategy_service.get_running_strategies_with_type()
        
        if not running_strategies:
            logger.info("No running strategies to restore.")
            return
        
        logger.info(f"Restoring {len(running_strategies)} running strategies...")
        
        restored_count = 0
        for strategy_info in running_strategies:
            strategy_id = strategy_info['id']
            strategy_type = strategy_info.get('strategy_type', '')
            
            try:
                if strategy_type and strategy_type != 'IndicatorStrategy':
                    logger.info(f"Skip restore unsupported strategy type: id={strategy_id}, type={strategy_type}")
                    continue

                success = trading_executor.start_strategy(strategy_id)
                strategy_type_name = 'IndicatorStrategy'
                
                if success:
                    restored_count += 1
                    logger.info(f"[OK] {strategy_type_name} {strategy_id} restored")
                else:
                    logger.warning(f"[FAIL] {strategy_type_name} {strategy_id} restore failed (state may be stale)")
                    # 如果恢复失败，更新数据库状态为stopped，避免策略处于"僵尸"状态
                    try:
                        strategy_service.update_strategy_status(strategy_id, 'stopped')
                        logger.info(f"[FIX] Updated strategy {strategy_id} status to 'stopped' after restore failure")
                    except Exception as e:
                        logger.error(f"Failed to update strategy {strategy_id} status after restore failure: {e}")
            except Exception as e:
                logger.error(f"Error restoring strategy {strategy_id}: {str(e)}")
                logger.error(traceback.format_exc())
        
        logger.info(f"Strategy restore completed: {restored_count}/{len(running_strategies)} restored")
        
    except Exception as e:
        logger.error(f"Failed to restore running strategies: {str(e)}")
        logger.error(traceback.format_exc())
        # Do not raise; avoid breaking app startup.


def create_app(config_name='default'):
    """
    Flask application factory.
    
    Args:
        config_name: config name
        
    Returns:
        Flask app
    """
    from flask import Flask
    from flask.json.provider import DefaultJSONProvider
    from flask_cors import CORS

    class SafeJSONProvider(DefaultJSONProvider):
        """JSON provider that converts NaN / Infinity to null."""
        @staticmethod
        def default(o):
            return DefaultJSONProvider.default(o)
        def dumps(self, obj, **kwargs):
            kwargs.setdefault("default", self.default)
            return _safe_json_dumps(obj, **kwargs)

    app = Flask(__name__)
    app.json_provider_class = SafeJSONProvider
    app.json = SafeJSONProvider(app)

    app.config['JSON_AS_ASCII'] = False
    app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024  # 2 MB max request body
    
    CORS(app)
    
    setup_logger()
    
    # Initialize database and ensure admin user exists
    try:
        from app.utils.db import init_database, get_db_type
        logger.info(f"Database type: {get_db_type()}")
        init_database()
        
        # Ensure admin user exists (multi-user mode)
        from app.services.user_service import get_user_service
        get_user_service().ensure_admin_exists()
    except Exception as e:
        logger.warning(f"Database initialization note: {e}")

    # ── 安全启动检查 ──────────────────────────────────────────
    import os as _os
    _secret = _os.getenv('SECRET_KEY', '')
    _admin_pw = _os.getenv('ADMIN_PASSWORD', '')
    _is_debug = _os.getenv('PYTHON_API_DEBUG', 'False').lower() == 'true'

    if not _secret or _secret == 'quantdinger-secret-key-change-me':
        if not _is_debug:
            logger.critical(
                "SECURITY: SECRET_KEY is using the default value. "
                "Set the SECRET_KEY environment variable to a random string before starting in production. "
                "Example: export SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
            )
        else:
            logger.warning("SECRET_KEY is using the default value — acceptable in debug mode only.")

    if not _admin_pw or _admin_pw == '123456':
        if not _is_debug:
            logger.critical(
                "SECURITY: ADMIN_PASSWORD is using the default '123456'. "
                "Set the ADMIN_PASSWORD environment variable before starting in production."
            )
        else:
            logger.warning("ADMIN_PASSWORD is using the default '123456' — acceptable in debug mode only.")

    from app.routes import register_routes
    register_routes(app)

    # ── SSE TCP_NODELAY 中间件 ───────────────────────────────
    # 问题：Gunicorn gthread worker 的 socket 默认启用 Nagle 算法，
    # 小数据包（SSE 消息 ~100字节）滞留在内核 TCP 发送缓冲区，
    # 前端收不到进度更新，直到连接关闭时才一次性 flush。
    # 解决：对 SSE 响应设置 TCP_NODELAY，强制每个 packet 立即发送。
    # 原理：TCP_NODELAY 作用于 socket fd（内核级别），
    #       socket.fromfd(fd) 创建的新对象与原始 socket 共享同一个 fd，
    #       setsockopt 对 fd 生效后，原始 socket 的发送行为也改变。
    import socket as _socket_module

    class _SSENoDelayMiddleware:
        def __init__(self, wsgi_app):
            self.app = wsgi_app

        def __call__(self, environ, start_response):
            resp = self.app(environ, start_response)
            # 仅对 SSE 响应设置 TCP_NODELAY
            ct = ''
            if hasattr(resp, 'headers'):
                ct = resp.headers.get('Content-Type', '') or resp.headers.get('content-type', '')
            if 'text/event-stream' not in ct:
                return resp

            # 获取底层 socket fd 并设置 TCP_NODELAY
            # 兼容多种 WSGI 服务器（Gunicorn gthread/eventlet/gevent）
            _fd = None
            try:
                if hasattr(resp, 'response'):
                    _sock_obj = resp.response
                    # Gunicorn socket 对象：_sock 是原始 socket.socket
                    if hasattr(_sock_obj, '_sock') and hasattr(_sock_obj._sock, 'fileno'):
                        _fd = _sock_obj._sock.fileno()
                    elif hasattr(_sock_obj, 'fileno'):
                        _fd = _sock_obj.fileno()
                # 降级：从 WSGI environ 获取
                if _fd is None and 'gunicorn.socket' in environ:
                    _fd = environ['gunicorn.socket'].fileno()
            except Exception:
                pass

            if _fd is not None:
                try:
                    _dup = _socket_module.fromfd(_fd, _socket_module.AF_INET, _socket_module.SOCK_STREAM)
                    _dup.setsockopt(_socket_module.IPPROTO_TCP, _socket_module.TCP_NODELAY, 1)
                    _dup.detach()  # 不关闭原始 fd
                except Exception:
                    pass  # 非 TCP socket（如 Unix socket）或 fd 无效，静默降级

            return resp

    app.wsgi_app = _SSENoDelayMiddleware(app.wsgi_app)

    # ── 静默 GeneratorExit ───────────────────────────────────
    # werkzeug 的 _iter_encoded 在客户端断开连接时会抛 GeneratorExit，
    # 这是正常的生成器清理行为，不应作为错误记录。
    @app.teardown_request
    def _silence_generator_exit(exc):
        if isinstance(exc, GeneratorExit):
            return  # 静默，不记录
        # 其他异常交给 Flask 默认处理
    
    # ── 测试态不启动后台运行时（2026-12-17，TraeCode）─────────────────
    # 本段以下是**生产运行时**的启动钩子：订单/组合 worker、行情调度器、
    # 任务执行机（bridge.install 拉起 qd-scanner / qd-agent-sweep）、MQ worker、
    # 盘后评估 worker、股票名录远端同步等，全部是常驻 daemon 线程。
    # 此前 create_app("testing") 也照单全启 ⇒ pytest 进程里这些线程全程存活并
    # 持续扫库（其中 bus.stream 兜底唤醒空转已单独修，见 app/tasks/bus.py），
    # GIL 饥饿把主线程 import 拖到约 8s/模块，全量测试表现为「卡在 58%~74%」
    # （2026-12-17 py-spy 抓栈定位：qd-scanner active+gil）。测试只装配 app。
    if str(config_name or "").strip().lower() == "testing":
        logger.info("[startup] testing 模式：跳过后台 worker/scheduler 启动")
        return app

    # Startup hooks.
    with app.app_context():
        start_pending_order_worker()
        start_portfolio_monitor()
        start_usdt_order_worker()
#        start_polymarket_worker()
        # Offline calibration to make AI thresholds self-tuning.
        restore_running_strategies()

        # ── A股股票基本信息表初始化 ────────────────────────────
        # 每次启动后台同步一次（增量更新 name/status 等字段）。
        # 拉取数量 >= 5200 视为数据完整，才执行停牌/退市标记。
        try:
            from app.utils.basicinfo_db import get_stock_basic_db
            _stock_db = get_stock_basic_db()
            _stock_db.ensure_table()
            import threading
            threading.Thread(
                target=_stock_db.sync_from_remote,
                daemon=True,
                name="stock-basic-init-sync",
            ).start()
            logger.info("[StockBasic] 后台启动同步")
        except Exception as e:
            logger.warning(f"[StockBasic] 初始化跳过: {e}")
        
        # ── A股K线增量同步调度 ── 已迁移至 market_cn.scheduler._post_market_batch ──

        # ── AI 反思 & 校准 worker（必须在 stock_basic_db + backfill 之后）──
        # 这两个 worker 会从 qd_analysis_memory 捞历史记录，通过 Coordinator 拉行情验证。
        # 如果在 Provider / stock_basic_db 就绪前启动，所有请求失败会打爆熔断器。
        try:
            from app.services.ai_calibration import start_ai_calibration_worker
            start_ai_calibration_worker()
        except Exception as e:
            logger.warning(f"AI calibration worker not started: {e}")
        try:
            from app.services.reflection import start_reflection_worker
            start_reflection_worker()
        except Exception as e:
            logger.warning(f"Reflection worker not started: {e}")
        # ── 任务执行机（多形态任务调度，app/tasks）──
        # ⚠ 2026-11-28 执行机已从 app/agent/cron 摘出到 app/tasks（底座层，
        # 依赖铁律：app.tasks 不 import app.agent/app.services），本启动点同步
        # 搬家。历史事故 C-1（模块路径写错被 except 吞掉 ⇒ 定时任务从未启动）
        # 的教训仍在：import 路径必须写全，勿改成裸名。
        # agent/服务能力按依赖铁律走 components 启动期注入（泛化
        # set_alert_notifier 模式）：告警推送、agent_prompt、trace。
        try:
            from app.tasks import components
            from app.tasks.worker import start_cron_worker

            # 告警推送实现注入（未注入时命中告警会 fail-loud 报错，不静默丢弃）。
            def _alert_notify(*, user_id, title, message, channels, targets,
                              symbol, alert_name):
                from app.services.signal_notifier import SignalNotifier
                return SignalNotifier().notify_alert(
                    user_id=user_id, title=title, message=message,
                    channels=channels, targets=targets,
                    symbol=symbol, alert_name=alert_name,
                )

            # agent_prompt 动作处理器（把 prompt 交给 Agent 执行，同步返回摘要）。
            def _agent_prompt_run(prompt, session_id=None, timeout=300):
                from app.agent.message_queue import submit
                future = submit(prompt, session_id=session_id, timeout=timeout)
                return future.result(timeout=timeout)

            # trace 留痕（可选；失败不影响执行）。
            def _trace_emit(event, **fields):
                from app.agent.audit.trace_adapter import TraceAdapter
                TraceAdapter().emit(event, **fields)

            components.register_alert_notifier(_alert_notify)
            components.register_agent_prompt_handler(_agent_prompt_run)
            components.register_trace_emitter(_trace_emit)

            # ── bridge.install()：补齐 scanner 线程 / fire_function / action adapters
            #    / risk_gate / agent_trigger sweep / tick_provider 等生产接线 ──
            #    （之前只有 cron 定时走 start_cron_worker，非时间型触发全部断链）
            try:
                from app.tasks.adapters.bridge import install as _bridge_install
                _bridge_install()
                logger.info("[TaskWorker] bridge 生产接线完成（scanner/action/risk/fire）")
            except Exception as _be:
                logger.warning(f"[TaskWorker] bridge 接线失败（非时间型触发不可用）: {_be}")

            start_cron_worker()
            logger.info("[TaskWorker] 任务执行机已启动（app/tasks，组件注入完成）")
        except Exception as e:
            logger.warning(f"TaskWorker not started: {e}")

        # ── 统一消息队列 Worker 线程池 ─────────────────────
        try:
            from app.agent.message_queue import init_workers
            init_workers(4)
            logger.info("[MQ] 统一消息队列 worker 已启动")
        except Exception as e:
            logger.warning(f"MQ workers not started: {e}")

        # ── market_cn 数据刷新调度器 ─────────────────────────
        try:
            from app.market_cn.scheduler import start as start_market_cn_scheduler
            start_market_cn_scheduler()
        except Exception as e:
            logger.warning(f"market_cn scheduler not started: {e}")

        # ── 自动策略组启动对账 ────────────────────────────────
        # 这是「改了策略代码/开关 → 重启后端 → UI 显示被校准」的落点:
        # 指纹 (config + strategies/*.py|*.yaml 的 sha256) 变更时, 后台跑一次
        # 「补扫当日 + 应然集重建」把 qd_dragon_signals 校准到当前规则。
        # 非阻塞 (daemon 线程), 任何异常只记日志, 绝不影响业务启动。
        try:
            _auto_dbg = _os.getenv("PYTHON_API_DEBUG", "false").lower() == "true"
            if _auto_dbg and _os.environ.get("WERKZEUG_RUN_MAIN") != "true":
                logger.info("auto strategy reconcile skipped (werkzeug reloader parent)")
            else:
                from app.market_cn.auto.startup import reconcile_startup
                logger.info(f"auto strategy reconcile: {reconcile_startup()}")
        except Exception as e:
            logger.warning(f"auto strategy reconcile not started: {e}")

        # ── Agent 盘后回溯评估 worker（T+N 验证 → 权重迭代）──
        # 盘后自动运行，按 timeframe 取实际行情验证决策准确性
        try:
            from app.agent.chain.evaluator import start_eval_worker
            start_eval_worker()
            logger.info("[EvalWorker] 盘后回溯评估 worker 已启动")
        except Exception as e:
            logger.warning(f"EvalWorker not started: {e}")

    return app

