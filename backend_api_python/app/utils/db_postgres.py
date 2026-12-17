"""
PostgreSQL Database Connection Utility

Supports multi-user mode with connection pooling.
Provides placeholder conversion for backward compatibility with legacy code.

Pool tuning (all via env, safe defaults):
    DB_POOL_MIN               minconn                       default 5
    DB_POOL_MAX               maxconn                       default 50
    DB_POOL_ACQUIRE_TIMEOUT   seconds to wait on exhaustion default 10
    DB_POOL_HEALTH_CHECK      "true" / "false"              default "true"
"""
import os
import time
import threading
from typing import Optional, Any, List, Dict
from contextlib import contextmanager
from app.utils.logger import get_logger

logger = get_logger(__name__)

# Try to import psycopg2
try:
    import psycopg2
    from psycopg2 import pool
    from psycopg2 import OperationalError, InterfaceError
    from psycopg2.extras import RealDictCursor
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False
    logger.warning("psycopg2 not installed. PostgreSQL support disabled.")

# Connection pool (global singleton)
_connection_pool: Optional[Any] = None
_pool_lock = threading.Lock()


def _env_int(key: str, default: int) -> int:
    try:
        v = int(os.getenv(key, str(default)))
        return v if v > 0 else default
    except Exception:
        return default


def _env_bool(key: str, default: bool) -> bool:
    v = os.getenv(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


DB_POOL_MIN = _env_int("DB_POOL_MIN", 5)
DB_POOL_MAX = _env_int("DB_POOL_MAX", 50)
DB_POOL_ACQUIRE_TIMEOUT = _env_int("DB_POOL_ACQUIRE_TIMEOUT", 10)
DB_POOL_HEALTH_CHECK = _env_bool("DB_POOL_HEALTH_CHECK", True)


def _get_database_url() -> str:
    """Get database connection URL from environment"""
    return os.getenv('DATABASE_URL', '').strip()


def _parse_database_url(url: str) -> Dict[str, Any]:
    """
    Parse DATABASE_URL format: postgresql://user:password@host:port/dbname
    """
    if not url:
        return {}
    
    # Remove protocol prefix
    if url.startswith('postgresql://'):
        url = url[13:]
    elif url.startswith('postgres://'):
        url = url[11:]
    else:
        return {}
    
    result = {}
    
    # Split user:password@host:port/dbname
    if '@' in url:
        auth, hostpart = url.rsplit('@', 1)
        if ':' in auth:
            result['user'], result['password'] = auth.split(':', 1)
        else:
            result['user'] = auth
    else:
        hostpart = url
    
    # Split host:port/dbname
    if '/' in hostpart:
        hostport, result['dbname'] = hostpart.split('/', 1)
    else:
        hostport = hostpart
    
    if ':' in hostport:
        result['host'], port_str = hostport.split(':', 1)
        result['port'] = int(port_str)
    else:
        result['host'] = hostport
        result['port'] = 5432
    
    return result


def _get_connection_pool():
    """Get or create connection pool"""
    global _connection_pool
    
    if _connection_pool is not None:
        return _connection_pool
    
    with _pool_lock:
        if _connection_pool is not None:
            return _connection_pool
        
        if not HAS_PSYCOPG2:
            raise RuntimeError("psycopg2 is not installed. Cannot use PostgreSQL.")
        
        db_url = _get_database_url()
        if not db_url:
            raise RuntimeError("DATABASE_URL environment variable is not set.")
        
        params = _parse_database_url(db_url)
        if not params:
            raise RuntimeError(f"Invalid DATABASE_URL format: {db_url}")
        
        try:
            _connection_pool = pool.ThreadedConnectionPool(
                minconn=DB_POOL_MIN,
                maxconn=DB_POOL_MAX,
                host=params.get('host', 'localhost'),
                port=params.get('port', 5432),
                user=params.get('user', 'quantdinger'),
                password=params.get('password', ''),
                dbname=params.get('dbname', 'quantdinger'),
                connect_timeout=10,
                # Apply timezone at connection establishment so we don't need
                # per-checkout SET TIME ZONE (which left connections in an
                # "idle in transaction" state when no explicit commit/rollback
                # followed).  keepalives keep dead sockets from lingering in
                # the pool when the PG side or a NAT drops them.
                options="-c timezone=UTC",
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            )
            logger.info(
                f"PostgreSQL connection pool created: "
                f"{params.get('host')}:{params.get('port')}/{params.get('dbname')} "
                f"(min={DB_POOL_MIN}, max={DB_POOL_MAX}, "
                f"acquire_timeout={DB_POOL_ACQUIRE_TIMEOUT}s, "
                f"health_check={DB_POOL_HEALTH_CHECK})"
            )
        except Exception as e:
            logger.error(f"Failed to create PostgreSQL connection pool: {e}")
            raise
        
        return _connection_pool


def _is_connection_healthy(conn) -> bool:
    """Quick health check: make sure the connection is not closed and can
    actually round-trip a trivial query.  Used only when DB_POOL_HEALTH_CHECK
    is on, since SELECT 1 adds a small latency.
    """
    if conn is None:
        return False
    # psycopg2 sets .closed to nonzero when the connection is closed.
    if getattr(conn, "closed", 0):
        return False
    try:
        cur = conn.cursor()
        cur.execute("SELECT 1")
        cur.fetchone()
        cur.close()
        return True
    except Exception:
        return False


def _acquire_conn_with_wait(pg_pool):
    """Wrapper around pg_pool.getconn() that waits up to
    DB_POOL_ACQUIRE_TIMEOUT seconds instead of failing immediately when the
    pool is exhausted (psycopg2's default behaviour).  Also performs a
    lightweight health check on the returned connection and discards dead
    connections back to the pool to let PG reopen fresh ones.
    """
    if not HAS_PSYCOPG2:
        raise RuntimeError("psycopg2 is not installed. Cannot use PostgreSQL.")

    deadline = time.monotonic() + max(1, DB_POOL_ACQUIRE_TIMEOUT)
    backoff = 0.05  # start at 50ms
    last_err: Optional[Exception] = None
    warned = False
    while True:
        try:
            conn = pg_pool.getconn()
        except pool.PoolError as e:
            last_err = e
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.error(
                    f"PostgreSQL pool exhausted: all {DB_POOL_MAX} connections are in use "
                    f"and waiting {DB_POOL_ACQUIRE_TIMEOUT}s did not free any. "
                    f"Consider raising DB_POOL_MAX or investigating long-running queries."
                )
                raise
            if not warned:
                logger.warning(
                    f"PostgreSQL pool exhausted ({DB_POOL_MAX} in use); "
                    f"waiting up to {DB_POOL_ACQUIRE_TIMEOUT}s for a slot..."
                )
                warned = True
            time.sleep(min(backoff, max(0.0, remaining)))
            backoff = min(backoff * 2, 0.5)
            continue

        if DB_POOL_HEALTH_CHECK and not _is_connection_healthy(conn):
            # Drop the dead connection and let the pool create a new one on
            # next attempt.  putconn(close=True) asks the pool to discard it.
            try:
                pg_pool.putconn(conn, close=True)
            except Exception:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise last_err or RuntimeError("DB pool returned only dead connections")
            time.sleep(min(backoff, max(0.0, remaining)))
            continue

        return conn


class PostgresCursor:
    """PostgreSQL cursor wrapper with placeholder conversion for backward compatibility.

    Two ways to get the inserted row's id:

    1. **Preferred** — use ``insert_returning()`` which appends ``RETURNING id``
       and returns the new id directly::

           new_id = cur.insert_returning(
               "INSERT INTO t (a) VALUES (%s)", (val,)
           )

    2. **Legacy** — call ``execute()`` with ``RETURNING id`` already in the SQL,
       then read ``cur.lastrowid``::

           cur.execute("INSERT INTO t (a) VALUES (%s) RETURNING id", (val,))
           new_id = cur.lastrowid

    ``execute()`` auto-appends ``RETURNING *`` only for simple INSERT … VALUES
    (see :meth:`execute`).  For other statements it never mutates your SQL;
    add ``RETURNING id`` yourself or use :meth:`insert_returning`.
    """

    def __init__(self, cursor):
        self._cursor = cursor
        self._last_insert_id = None
        # Row returned by RETURNING (not yet consumed by caller's fetchone)
        self._returning_row: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------
    # Context manager（与 psycopg2 原生 cursor 等价，勿删）
    # ------------------------------------------------------------------
    #  ★ 2026-12-16 修：旧实现缺 __enter__/__exit__，导致所有按 psycopg2 原生写法
    #    写的 `with conn.cursor() as cur:` 全在进入块时抛 TypeError
    #    （'PostgresCursor' object does not support the context manager protocol），
    #    tasks 幂等/风控的 _db_exec 首当其冲 → 全部动作型任务分发失败。
    #    本类自称「游标包装」，就必须是原生 cursor 的忠实替身；缺协议即不是。

    def __enter__(self) -> "PostgresCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        """与 psycopg2 一致：块结束关闭游标，异常继续向上抛。"""
        self.close()
        return False

    # ------------------------------------------------------------------
    # Placeholder / SQL conversion
    # ------------------------------------------------------------------

    @staticmethod
    def _convert_placeholders(query: str) -> str:
        """Convert ``?`` placeholders to PostgreSQL ``%s`` for backward
        compatibility with legacy SQLite-style code.

        ★ 2026-10-19 修（IndexError 三连事故）：只替换**引号字面量之外**的 ``?``。

        旧实现 `query.replace('?', '%s')` 是无条件全局替换——SQL 字符串字面量里
        的 ``?`` 被一并替换，平白多出占位符，psycopg2 直接抛
        `IndexError: tuple index out of range`。实证：chain 权重查询内嵌的链名
        归一正则 `'\\+?\\d{4,6}'` 的量词 ``?`` 被改成 `%s``，占位符 1→3 而参数
        只有 1 个，10-15/10-16/10-19 三次盘后评估全挂，且拖垮整笔 update_weights
        事务（commit 在最后 ⇒ 前面所有写入被连接池 rollback）。

        PostgreSQL 引号规则：单引号 = 字符串字面量（``''`` 为转义引号），
        双引号 = 标识符。两类引号内的 ``?`` 都是数据/标识符一部分，绝不是
        占位符。 routes/*.py 等大量遗留 SQLite 风格 ``?`` 占位符仍依赖本转换，
        故不能删除，只收窄作用范围。
        """
        out = []
        in_single = False   # '...' 字符串字面量
        in_double = False   # "..." 标识符
        i, n = 0, len(query)
        while i < n:
            ch = query[i]
            if in_single or in_double:
                if ch == "'" and in_single or ch == '"' and in_double:
                    if i + 1 < n and query[i + 1] == ch:  # '' / "" 转义引号
                        out.append(ch * 2)
                        i += 2
                        continue
                    in_single = in_double = False
                out.append(ch)
                i += 1
            elif ch == "'":
                in_single = True
                out.append(ch)
                i += 1
            elif ch == '"':
                in_double = True
                out.append(ch)
                i += 1
            elif ch == '?':
                out.append('%s')
                i += 1
            else:
                out.append(ch)
                i += 1
        return ''.join(out)

    @staticmethod
    def _rewrite_insert_or_ignore(query: str) -> str:
        """Rewrite ``INSERT OR IGNORE`` to ``INSERT … ON CONFLICT DO NOTHING``.

        Returns the (possibly rewritten) query.
        """
        import re
        # Check if the query contains INSERT OR IGNORE (case-insensitive)
        if not re.search(r'\bINSERT\s+OR\s+IGNORE\b', query, re.IGNORECASE):
            return query

        # Remove the OR IGNORE keyword
        query = re.sub(
            r'\bINSERT\s+OR\s+IGNORE\b',
            'INSERT',
            query,
            flags=re.IGNORECASE,
        )

        # Insert ON CONFLICT DO NOTHING before RETURNING (if present) or at end
        returning_match = re.search(r'\bRETURNING\b', query, re.IGNORECASE)
        if returning_match:
            pos = returning_match.start()
            query = (
                query[:pos].rstrip()
                + ' ON CONFLICT DO NOTHING '
                + query[pos:]
            )
        else:
            query = query.rstrip().rstrip(';') + ' ON CONFLICT DO NOTHING'

        return query

    # ------------------------------------------------------------------
    # Core execution
    # ------------------------------------------------------------------

    @staticmethod
    def _is_simple_insert(query_upper: str) -> bool:
        """Check if this is a simple INSERT ... VALUES statement (not INSERT ... SELECT
        or INSERT ... ON CONFLICT DO NOTHING) that is safe to auto-append RETURNING id.
        """
        # INSERT ... SELECT — don't auto-append (would return multiple rows)
        # Find the first VALUES or SELECT after INSERT
        insert_pos = query_upper.find('INSERT')
        if insert_pos < 0:
            return False
        after_insert = query_upper[insert_pos:]
        # If SELECT appears before VALUES (or no VALUES), it's INSERT ... SELECT
        values_pos = after_insert.find('VALUES')
        select_pos = after_insert.find('SELECT')
        if select_pos >= 0 and (values_pos < 0 or select_pos < values_pos):
            return False
        # INSERT ... ON CONFLICT DO NOTHING — don't auto-append (may insert 0 rows)
        if 'ON CONFLICT' in after_insert and 'DO NOTHING' in after_insert:
            return False
        return True

    def execute(self, query: str, args: Any = None):
        """Execute SQL statement.

        For simple INSERT … VALUES statements, automatically appends ``RETURNING *``
        so that :attr:`lastrowid` is populated when the table has an ``id`` column.
        ``*`` is used instead of ``id`` so tables whose primary key is not ``id``
        (e.g. ``skill_id`` / composite keys) do not raise UndefinedColumn; the
        wrapper reads ``id`` from the returned row and simply gets ``None`` there.
        This is skipped for:
        - INSERT … SELECT (returns multiple rows)
        - INSERT … ON CONFLICT DO NOTHING (may insert 0 rows)
        - Statements that already contain RETURNING

        If the caller's SQL already contains RETURNING, the returned row is
        captured and made available via :attr:`lastrowid` and :meth:`fetchone`.
        """
        self._last_insert_id = None
        self._returning_row = None

        query = self._rewrite_insert_or_ignore(query)
        query = self._convert_placeholders(query)

        upper_q = query.strip().upper()
        is_insert = upper_q.startswith('INSERT')
        has_returning = 'RETURNING' in upper_q

        # Auto-append RETURNING * for simple INSERT … VALUES. Works for tables
        # with or without an `id` column (the latter gets lastrowid=None).
        if is_insert and not has_returning and self._is_simple_insert(upper_q):
            query = query.rstrip().rstrip(';') + ' RETURNING *'
            has_returning = True

        if args:
            if not isinstance(args, (tuple, list)):
                args = (args,)
            result = self._cursor.execute(query, args)
        else:
            result = self._cursor.execute(query)

        # If the SQL contains RETURNING, capture the row so lastrowid works
        # and the row isn't silently consumed when caller calls fetchone().
        if is_insert and has_returning:
            try:
                row = self._cursor.fetchone()
                if row is not None:
                    row_dict = row if isinstance(row, dict) else dict(row)
                    self._returning_row = row_dict
                    self._last_insert_id = row_dict.get('id')
            except Exception:
                pass

        return result

    def insert_returning(self, query: str, args: Any = None) -> Optional[int]:
        """Execute an INSERT and return the new row's ``id``.

        Appends ``RETURNING *`` if the query doesn't already have it; the ``id``
        is then read from the returned row.  ``*`` keeps this safe for tables
        whose primary key is not ``id`` (returns ``None`` for their ``id``).
        This is the **preferred** way to get the inserted id::

            new_id = cur.insert_returning(
                "INSERT INTO t (a, b) VALUES (%s, %s)", (val_a, val_b)
            )
            db.commit()

        Returns the inserted row's ``id``, or ``None`` if no row was inserted
        (e.g. ``ON CONFLICT DO NOTHING`` hit a conflict) or the table has no
        ``id`` column.
        """
        self._last_insert_id = None
        self._returning_row = None

        query = self._rewrite_insert_or_ignore(query)
        query = self._convert_placeholders(query)

        # Append RETURNING * if not already present; id is picked from the row
        upper_q = query.strip().upper()
        if 'RETURNING' not in upper_q:
            query = query.rstrip().rstrip(';') + ' RETURNING *'

        if args:
            if not isinstance(args, (tuple, list)):
                args = (args,)
            self._cursor.execute(query, args)
        else:
            self._cursor.execute(query)

        try:
            row = self._cursor.fetchone()
            if row is not None:
                row_dict = row if isinstance(row, dict) else dict(row)
                self._returning_row = row_dict
                self._last_insert_id = row_dict.get('id')
        except Exception:
            pass

        return self._last_insert_id

    # ------------------------------------------------------------------
    # Fetch helpers
    # ------------------------------------------------------------------

    def fetchone(self) -> Optional[Dict[str, Any]]:
        """Fetch single row.

        If ``execute()`` was called with a ``RETURNING`` clause, the first
        ``fetchone()`` returns that row (the cursor's internal row was already
        read into :attr:`_returning_row`).
        """
        # Return the cached RETURNING row if it hasn't been consumed yet
        if self._returning_row is not None:
            row = self._returning_row
            self._returning_row = None  # consume
            return row

        row = self._cursor.fetchone()
        if row is None:
            return None
        return row if isinstance(row, dict) else dict(row) if row else None

    def fetchall(self) -> List[Dict[str, Any]]:
        """Fetch all rows"""
        rows = self._cursor.fetchall()
        if not rows:
            return []
        return [row if isinstance(row, dict) else dict(row) for row in rows]

    def executemany(self, query: str, args_list: list):
        """Execute SQL statement for multiple rows"""
        query = self._rewrite_insert_or_ignore(query)
        query = self._convert_placeholders(query)
        # Strip RETURNING clause if present (executemany doesn't support it)
        upper_q = query.upper()
        if 'RETURNING' in upper_q:
            idx = upper_q.rfind('RETURNING')
            query = query[:idx].rstrip()
        return self._cursor.executemany(query, args_list)

    def close(self):
        """Close cursor"""
        self._cursor.close()

    @property
    def lastrowid(self) -> Optional[int]:
        """Get last inserted row ID.

        Populated when:
        - ``execute()`` is called with ``RETURNING id`` in the SQL, or
        - ``insert_returning()`` is used.
        """
        return self._last_insert_id

    @property
    def returning_row(self) -> Optional[Dict[str, Any]]:
        """The full row returned by ``RETURNING`` (if any).

        Useful when ``RETURNING *`` or ``RETURNING col1, col2`` is used.
        """
        return self._returning_row
    
    @property
    def rowcount(self) -> int:
        """Get affected row count"""
        return self._cursor.rowcount

    @property
    def description(self):
        """结果集元信息（None = 本条语句无结果集，如 UPDATE/DELETE/SET）。

        ★ 2026-12-16 补：原生 cursor 有这个属性，包装层漏了它 → 调用方只能靠
        「SQL 前缀猜有没有结果集」，猜错就 `fetchall()` 撞
        `ProgrammingError: no results to fetch`。有无结果集就认它，勿按 SQL 前缀判。
        """
        return self._cursor.description


class PostgresConnection:
    """PostgreSQL connection wrapper"""
    
    def __init__(self, conn):
        self._conn = conn
        self._pool = _get_connection_pool()
    
    def cursor(self) -> PostgresCursor:
        """Create cursor"""
        return PostgresCursor(self._conn.cursor(cursor_factory=RealDictCursor))
    
    def commit(self):
        """Commit transaction"""
        self._conn.commit()
    
    def rollback(self):
        """Rollback transaction"""
        self._conn.rollback()
    
    def close(self):
        """Return connection to pool.  Broken connections are discarded so
        we don't poison the pool with closed sockets.

        ★ L10（cron 模块缺陷审计 20261128）：归还前统一 ``rollback()``——
        只读路径不 commit/rollback 就还池会留下 idle-in-transaction 连接
        （长期占快照/阻碍 vacuum）；若事务处于 aborted 态，下一位借用人
        首条语句即报 "current transaction is aborted"，故障跨请求传播。
        一处修全库收益（本文件是唯一允许的 utils 改动点）。
        """
        if self._pool and self._conn:
            try:
                self._conn.rollback()
            except Exception as e:
                logger.warning(f"Rollback before pool return failed: {e}")
            try:
                broken = bool(getattr(self._conn, "closed", 0))
                self._pool.putconn(self._conn, close=broken)
            except Exception as e:
                logger.warning(f"Failed to return connection to pool: {e}")


@contextmanager
def get_pg_connection():
    """
    Get PostgreSQL database connection (Context Manager).

    Uses _acquire_conn_with_wait so a momentary pool exhaustion does not
    immediately fail the request; we wait up to DB_POOL_ACQUIRE_TIMEOUT
    seconds for a connection to be released.

    Transaction semantics (易误解点，勿按调用点计数误判——2026-12-10 审计事故):
    每个 with 块即一个事务边界 (psycopg2 autocommit=False):
      - 异常 → rollback 并向调用方 re-raise (不吞);
      - 未显式 commit 的改动在连接归还池前统一回滚 (finally);
      - 显式 conn.commit() 在块内正常提交, 单块内多语句天然原子.
    """
    pg_pool = _get_connection_pool()
    conn = None
    broken = False
    try:
        conn = _acquire_conn_with_wait(pg_pool)
        pg_conn = PostgresConnection(conn)
        yield pg_conn
    except Exception as e:
        if conn is not None:
            try:
                conn.rollback()
            except Exception:
                pass
            # If the connection itself died mid-request, discard it instead
            # of returning it to the pool.
            if isinstance(e, (OperationalError, InterfaceError)) or getattr(conn, "closed", 0):
                broken = True
        error_msg = str(e) if e else repr(e)
        error_type = type(e).__name__
        logger.error(f"PostgreSQL operation error ({error_type}): {error_msg}", exc_info=True)
        raise
    finally:
        if conn is not None:
            try:
                # ★ L10：归还前统一 rollback（见 PostgresConnection.close 同款注释）
                conn.rollback()
            except Exception:
                pass
            try:
                pg_pool.putconn(conn, close=broken)
            except Exception:
                pass


def get_pg_connection_sync() -> PostgresConnection:
    """
    Get connection synchronously (caller must close).

    NOTE: this function leaks its connection if the caller forgets to call
    `.close()`.  Prefer `get_pg_connection()` (context manager) whenever
    possible.
    """
    pg_pool = _get_connection_pool()
    conn = _acquire_conn_with_wait(pg_pool)
    return PostgresConnection(conn)


def execute_sql(sql: str, params: tuple = None) -> List[Dict[str, Any]]:
    """
    Execute SQL and return results (convenience function)
    """
    with get_pg_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        if sql.strip().upper().startswith('SELECT'):
            return cursor.fetchall()
        conn.commit()
        return []


def is_postgres_available() -> bool:
    """Check if PostgreSQL is available"""
    if not HAS_PSYCOPG2:
        return False
    
    db_url = _get_database_url()
    if not db_url:
        return False
    
    try:
        with get_pg_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1")
            return True
    except Exception as e:
        logger.debug(f"PostgreSQL not available: {e}")
        return False


def close_pool():
    """Close connection pool (call on app shutdown)"""
    global _connection_pool
    if _connection_pool:
        try:
            _connection_pool.closeall()
            _connection_pool = None
            logger.info("PostgreSQL connection pool closed")
        except Exception as e:
            logger.warning(f"Error closing connection pool: {e}")
