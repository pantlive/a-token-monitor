"""用量增量的 SQLite 持久索引。"""

from __future__ import annotations

import json
import math
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from ..local_time import local_day_key
from .pricing import (
    _is_long_context,
    _lookup_pricing,
    price_period,
)
from .records import (
    TokenUsage,
    UsageDelta,
    _CachedFile,
    _IndexRow,
    _UsageSource,
    _delta_from_row,
    _state_from_json,
    _state_to_json,
    _usage_from_object,
)
from .search import (
    _FILE_ACCOUNT_VIEW,
    _account_clause,
    _empty_search_result,
    _file_projects,
    _keyword_clause,
    _project_clause,
    _search_pattern,
    _sql_search_page,
)


# 中文注释：解析规则变化时必须升版本，避免沿用错误的历史增量。
# 7：多个实例共用索引时，旧版本按各自内存里的过期偏移重复追加增量，同一段 JSONL
#    可能被记了两次。重复行无法可靠识别（相同 token 数的请求本身就可能重复出现），
#    所以不按 token 值去重，而是清空后按原始文件重建。
_USAGE_INDEX_VERSION = 7

# 中文注释：原会话文件已消失、但历史明细仍在保留期内时使用的账号显示名。
_UNKNOWN_RETAINED_SOURCE = "已归档会话"


# 中文注释：save() 的结果。saved 表示已写入（事务内还要等外层提交）；conflict 表示
# 追加所依据的检查点已被别的实例推进或删除，本次什么都没写；failed 表示写入出错。
SAVE_SAVED = "saved"
SAVE_CONFLICT = "conflict"
SAVE_FAILED = "failed"


class _TransactionResult:
    """``_UsageIndexStore.transaction()`` 的结果，上下文退出后才最终确定。

    - ``shared``：True 表示上下文内的写入共用一个连接、最后统一提交；False 表示
      打不开共享连接，退回逐次短连接（每次 ``save`` 自己提交，结果以返回值为准）。
    - ``ok``：共享连接的提交是否成功；退回短连接时恒为 True。
    - ``error``：提交失败或退回短连接的原因，没有时为 None。
    """

    __slots__ = ("shared", "ok", "error")

    def __init__(self, shared: bool, error: str | None = None) -> None:
        self.shared = shared
        self.ok = True
        self.error = error




# 中文注释：现行时区的 UTC 偏移都是 15 分钟的整数倍，本地零点必然落在 900 秒
# 的整数倍上，所以同一个 900 秒桶里的时间戳一定属于同一个本地自然日。
_LOCAL_DAY_BUCKET_SECONDS = 900


def _sql_local_day_function() -> Callable[[float | None], str | None]:
    """SQLite 回调：把时间戳换算为本地自然日，空值原样返回。

    逐行调 Python 比 SQLite 内置 'localtime' 慢，按 900 秒分桶缓存后，一次检索
    只需换算几千个桶。缓存跟随单个短连接，不会跨越时区变化长期存活。
    """

    cache: dict[int, str] = {}

    def local_day(timestamp: float | None) -> str | None:
        if timestamp is None:
            return None
        bucket = math.floor(float(timestamp) / _LOCAL_DAY_BUCKET_SECONDS)
        key = cache.get(bucket)
        if key is None:
            key = local_day_key(bucket * _LOCAL_DAY_BUCKET_SECONDS)
            cache[bucket] = key
        return key

    return local_day




def _sql_price_period(model: object, timestamp: object) -> int:
    """SQLite 回调：用量所处的价格时段，见 pricing.price_period。"""

    if not isinstance(model, str) or not isinstance(timestamp, (int, float)):
        return 0
    return price_period(model, float(timestamp))

# 中文注释：长上下文计价规则的版本。修改 pricing.py 里任何模型的长上下文阈值或
# 分档方式时加 1，已索引的标记会在下次打开索引时按新规则重算。
# 2：Claude 改按官方规则（4.6+ 不分档、Haiku 5.5 超过 100K ×5、Sonnet 4/4.5 超过 200K）。
# 3：新增 gpt-5.3-codex / codex-auto-review 单价，并按用量发生时间取价。
# 4：新增 Gemini 单价（3.1 Pro 超过 200K 加价）。
# 5：新增 GPT-6.3 Astra 单价（>272K 加价）。
_LONG_CONTEXT_RULES_VERSION = 5

class _UsageIndexStore:
    """把已解析的偏移和 token 增量保存到轻量 SQLite 索引。"""

    def __init__(self, path: Path) -> None:
        """初始化索引文件和表结构。"""

        self.path = path.expanduser()
        self._json1: bool | None = None
        self._pending_checked = False
        # 中文注释：transaction() 打开的共享连接按线程保存；sqlite3 连接默认
        # 不能跨线程使用，其他线程照旧走短连接。
        self._local = threading.local()
        # 中文注释：只在状态目录写入索引，不复制或压缩原始 JSONL。
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()
        # 中文注释：索引含有项目路径和统计信息，只允许当前用户读取。
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        """打开一次短连接，避免 Dashboard 长期占用数据库句柄。"""

        connection = sqlite3.connect(self.path, timeout=1.0)
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=1000")
        # 中文注释：SQLite 的 'localtime' 只认 C 库时区，测试注入的时区和 Python
        # 侧的按天汇总会对不上；按天分组统一走 local_time，保证两边日界线一致。
        connection.create_function(
            "usage_local_day", 1, _sql_local_day_function(), deterministic=True
        )
        # 中文注释：检索按价格时段分组，调价（如 codex-auto-review 转免费）前后的
        # 用量不会落进同一个聚合桶、被同一个单价计价。
        connection.create_function(
            "usage_price_period", 2, _sql_price_period, deterministic=True
        )
        return connection

    def _initialize(self) -> None:
        """创建索引所需的最小表和查询索引。"""

        try:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS usage_file_state (
                        path TEXT PRIMARY KEY,
                        inode INTEGER NOT NULL,
                        mtime_ns INTEGER NOT NULL,
                        file_size INTEGER NOT NULL,
                        next_offset INTEGER NOT NULL,
                        complete INTEGER NOT NULL,
                        state_json TEXT NOT NULL
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS usage_delta (
                        path TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        timestamp REAL NOT NULL,
                        model TEXT NOT NULL,
                        usage_json TEXT NOT NULL,
                        billing_usage_json TEXT,
                        project TEXT,
                        FOREIGN KEY(path) REFERENCES usage_file_state(path)
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS usage_delta_path_index
                    ON usage_delta(path)
                    """
                )
                # 中文注释：用量检索按时间、模型和会话过滤，补上对应索引，
                # 避免历史记录变多后每次检索都全表扫描。
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS usage_delta_timestamp_index
                    ON usage_delta(timestamp)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS usage_delta_model_index
                    ON usage_delta(model, timestamp)
                    """
                )
                # 中文注释：检索要按账号聚合和筛选，但账号身份来自
                # profile / auth.json，不属于 token 明细本身，因此单独按文件
                # 落一张表；只要索引轮次跑过就能 JOIN，不必重读 JSONL。
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS usage_file_account (
                        path TEXT PRIMARY KEY,
                        account_key TEXT NOT NULL,
                        account_name TEXT NOT NULL,
                        account_id TEXT,
                        profile_name TEXT,
                        product TEXT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS usage_file_account_key_index
                    ON usage_file_account(account_key)
                    """
                )
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS usage_meta (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                version_row = connection.execute(
                    "SELECT value FROM usage_meta WHERE key = 'parser_version'"
                ).fetchone()
                if version_row is None or version_row[0] != str(_USAGE_INDEX_VERSION):
                    _upgrade_parser_version(connection)
                    connection.execute(
                        """
                        INSERT INTO usage_meta(key, value)
                        VALUES ('parser_version', ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        """,
                        (str(_USAGE_INDEX_VERSION),),
                    )
                delta_columns = {
                    row[1]
                    for row in connection.execute("PRAGMA table_info(usage_delta)")
                }
                if "project" not in delta_columns:
                    connection.execute(
                        "ALTER TABLE usage_delta ADD COLUMN project TEXT"
                    )
                if "long_context" not in delta_columns:
                    connection.execute(
                        "ALTER TABLE usage_delta ADD COLUMN long_context INTEGER"
                    )
                # 中文注释：长上下文的计价规则（阈值、哪些模型分档）变化后，已落盘的
                # 标记就过期了；清空后由下面的回填按当前价目表重算，不重读 JSONL。
                rules_row = connection.execute(
                    "SELECT value FROM usage_meta WHERE key = 'long_context_rules'"
                ).fetchone()
                if rules_row is None or rules_row[0] != str(_LONG_CONTEXT_RULES_VERSION):
                    connection.execute("UPDATE usage_delta SET long_context = NULL")
                    connection.execute(
                        """
                        INSERT INTO usage_meta(key, value)
                        VALUES ('long_context_rules', ?)
                        ON CONFLICT(key) DO UPDATE SET value = excluded.value
                        """,
                        (str(_LONG_CONTEXT_RULES_VERSION),),
                    )
                # 中文注释：旧索引按行回填一次，避免为了聚合重读所有 JSONL；
                # 回填中断后再次打开会继续补齐。
                if _has_pending_long_context(connection):
                    _backfill_long_context(connection)
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS usage_delta_kind_path_index
                    ON usage_delta(kind, path)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS usage_delta_pending_index
                    ON usage_delta(long_context) WHERE long_context IS NULL
                    """
                )
        except (OSError, sqlite3.DatabaseError):
            # 中文注释：索引损坏时不影响 Dashboard 继续使用内存增量解析。
            raise

    def count_deltas(self) -> int:
        """返回用量增量明细的总行数，供历史数据预览使用。"""

        with closing(self._connect()) as connection:
            row = connection.execute("SELECT COUNT(*) FROM usage_delta").fetchone()
        return int(row[0]) if row is not None else 0

    def count_deltas_before(self, cutoff: float) -> int:
        """返回时间早于 ``cutoff`` 的用量增量行数。"""

        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT COUNT(*) FROM usage_delta WHERE timestamp < ?",
                (float(cutoff),),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def delete_deltas_before(self, cutoff: float) -> int:
        """删除时间早于 ``cutoff`` 的用量增量，返回删除行数。

        中文注释：只删 ``usage_delta`` 明细，绝不动 ``usage_file_state`` 里的
        增量读取检查点，否则已解析文件会被当作新文件全量重读。
        """

        with closing(self._connect()) as connection, connection:
            cursor = connection.execute(
                "DELETE FROM usage_delta WHERE timestamp < ?",
                (float(cutoff),),
            )
        return int(cursor.rowcount or 0)

    def vacuum(self) -> None:
        """删除历史行后压缩索引文件;数据库繁忙时把错误抛给上层处理。"""

        with closing(self._connect()) as connection:
            connection.execute("VACUUM")

    def close(self) -> None:
        """本类只使用短连接，没有需要释放的持久资源;为调用方统一接口保留。"""

    def load(self, path: Path) -> _CachedFile | None:
        """读取一个文件的持久化解析状态；损坏记录按未缓存处理。"""

        try:
            with self._read_connection() as connection:
                row = connection.execute(
                    """
                    SELECT inode, mtime_ns, file_size, next_offset, complete,
                           state_json
                    FROM usage_file_state
                    WHERE path = ?
                    """,
                    (str(path),),
                ).fetchone()
                if row is None:
                    return None
                delta_rows = connection.execute(
                    """
                    SELECT kind, timestamp, model, usage_json,
                           billing_usage_json, project
                    FROM usage_delta
                    WHERE path = ?
                    ORDER BY rowid
                    """,
                    (str(path),),
                )
                return _cached_file_from_rows(row, delta_rows)
        except (
            OSError,
            OverflowError,
            TypeError,
            ValueError,
            json.JSONDecodeError,
            sqlite3.DatabaseError,
        ):
            return None

    def load_many(self, paths: Iterable[Path]) -> dict[Path, _CachedFile]:
        """一次连接批量读取多个文件的解析状态，结果与逐个 ``load`` 一致。

        中文注释：冷启动时逐文件开连接、逐文件查询会把几千次小查询摊到每轮
        索引里；这里两条顺序扫描查完全部状态和增量，再按 path 分组。损坏或
        不存在的记录不出现在结果里，调用方照旧按未缓存处理（逐个 load 兜底）。
        整体查询失败时返回空字典。
        """

        wanted = {str(path): path for path in paths}
        if not wanted:
            return {}
        try:
            with self._read_connection() as connection:
                states: dict[str, tuple[Any, ...]] = {}
                for row in connection.execute(
                    """
                    SELECT path, inode, mtime_ns, file_size, next_offset,
                           complete, state_json
                    FROM usage_file_state
                    """
                ):
                    key = row[0]
                    if key in wanted:
                        states[key] = tuple(row[1:])
                if not states:
                    return {}
                grouped: dict[str, list[tuple[Any, ...]]] = {
                    key: [] for key in states
                }
                for delta_row in connection.execute(
                    """
                    SELECT path, kind, timestamp, model, usage_json,
                           billing_usage_json, project
                    FROM usage_delta
                    ORDER BY rowid
                    """
                ):
                    bucket = grouped.get(delta_row[0])
                    if bucket is not None:
                        bucket.append(tuple(delta_row[1:]))
        except (OSError, sqlite3.DatabaseError):
            return {}
        result: dict[Path, _CachedFile] = {}
        usage_cache: dict[str, TokenUsage | None] = {}
        for key, state_row in states.items():
            try:
                cached = _cached_file_from_rows(
                    state_row, grouped[key], usage_cache
                )
            except (OverflowError, TypeError, ValueError, json.JSONDecodeError):
                cached = None
            if cached is not None:
                result[wanted[key]] = cached
        return result

    @contextmanager
    def transaction(self) -> Iterator[_TransactionResult]:
        """让本线程在上下文内共用一个连接，结束时统一提交一次。

        中文注释：DELETE 日志模式下每次提交都要 fsync，逐文件短连接提交会把
        一轮几十个文件的写入放大成几十次刷盘。上下文内 ``save``/``load`` 复用
        同一连接，每个文件的写入放在独立 SAVEPOINT 里，单个文件失败只回滚
        它自己；上下文外仍是原来的短连接行为。打不开连接时退回短连接。

        产出 ``_TransactionResult``，退出上下文后看 ``ok`` 判断提交是否成功：
        提交失败时整轮写入都已回滚，调用方必须作废据此推进的内存缓存。
        """

        outer = getattr(self._local, "result", None)
        if getattr(self._local, "connection", None) is not None and outer is not None:
            # 中文注释：嵌套调用直接复用外层事务，由外层负责提交并填写结果。
            yield outer
            return
        try:
            connection = self._connect()
        except (OSError, sqlite3.DatabaseError) as error:
            yield _TransactionResult(shared=False, error=_error_text(error))
            return
        try:
            connection.execute("BEGIN")
        except sqlite3.DatabaseError as error:
            connection.close()
            yield _TransactionResult(shared=False, error=_error_text(error))
            return
        result = _TransactionResult(shared=True)
        self._local.connection = connection
        self._local.result = result
        try:
            yield result
        finally:
            self._local.connection = None
            self._local.result = None
            try:
                # 中文注释：上下文里抛出异常时也提交已经写好的文件，保持和
                # 内存缓存一致；之前的逐文件提交语义也是做完一个算一个。
                connection.commit()
            except sqlite3.DatabaseError as error:
                result.ok = False
                result.error = _error_text(error)
                try:
                    connection.rollback()
                except sqlite3.DatabaseError:
                    pass
            finally:
                connection.close()

    @contextmanager
    def _read_connection(self) -> Iterator[sqlite3.Connection]:
        """事务内复用共享连接，否则打开一次只读短连接。"""

        shared = getattr(self._local, "connection", None)
        if shared is not None:
            yield shared
            return
        with closing(self._connect()) as connection:
            yield connection

    @contextmanager
    def _write_connection(
        self, immediate: bool = False
    ) -> Iterator[sqlite3.Connection]:
        """事务内用 SAVEPOINT 包住一次写入，否则用短连接独立提交。

        ``immediate`` 让短连接一开始就拿写锁，先读后写的检查（例如核对检查点）
        与随后的写入之间不会被别的实例插队。
        """

        shared = getattr(self._local, "connection", None)
        if shared is None:
            with closing(self._connect()) as connection, connection:
                if immediate:
                    connection.execute("BEGIN IMMEDIATE")
                yield connection
            return
        shared.execute("SAVEPOINT usage_write")
        try:
            yield shared
        except BaseException:
            try:
                shared.execute("ROLLBACK TO usage_write")
                shared.execute("RELEASE usage_write")
            except sqlite3.DatabaseError:
                pass
            raise
        shared.execute("RELEASE usage_write")

    def search_deltas(
        self,
        *,
        since: float | None = None,
        until: float | None = None,
        models: Sequence[str] = (),
        session: str | None = None,
        project: str | None = None,
        account: str | None = None,
        keyword: str | None = None,
        limit: int | None = None,
    ) -> tuple[_IndexRow, ...]:
        """按时间、模型、会话和账号关键词检索索引里的 token 记录。"""

        clauses: list[str] = []
        parameters: list[Any] = []
        if since is not None:
            clauses.append("timestamp >= ?")
            parameters.append(float(since))
        if until is not None:
            clauses.append("timestamp <= ?")
            parameters.append(float(until))
        selected_models = [item for item in models if item]
        if selected_models:
            placeholders = ", ".join("?" for _ in selected_models)
            clauses.append(f"model IN ({placeholders})")
            parameters.extend(selected_models)
        session_pattern = _search_pattern(session)
        if session_pattern is not None:
            clauses.append("path LIKE ? ESCAPE '\\'")
            parameters.append(session_pattern)
        try:
            with closing(self._connect()) as connection:
                file_projects = _file_projects(connection)
                project_pattern = _search_pattern(project)
                if project_pattern is not None:
                    clause, clause_parameters = _project_clause(
                        project_pattern,
                        file_projects,
                    )
                    clauses.append(clause)
                    parameters.extend(clause_parameters)
                keyword_pattern = _search_pattern(keyword)
                if keyword_pattern is not None:
                    keyword_clause, keyword_parameters = _keyword_clause(
                        keyword_pattern,
                        file_projects,
                    )
                    clauses.append(keyword_clause)
                    parameters.extend(keyword_parameters)
                account_pattern = _search_pattern(account)
                if account_pattern is not None:
                    clauses.append(_account_clause(account_pattern))
                    parameters.extend([account_pattern] * 4)
                where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
                statement = (
                    "SELECT path, kind, timestamp, model, usage_json, "
                    "billing_usage_json, project, accounts.account_key, "
                    "accounts.account_name, accounts.account_id, accounts.product "
                    "FROM usage_delta LEFT JOIN "
                    f"({_FILE_ACCOUNT_VIEW}) AS accounts "
                    "ON accounts.account_path = usage_delta.path"
                    # 中文注释：JOIN 了账号视图，rowid 必须写明表名；较老的 SQLite
                    # （如 3.46）会把裸 rowid 判为歧义列名，查询失败后检索结果变空。
                    f"{where} ORDER BY timestamp DESC, usage_delta.rowid DESC"
                )
                if limit is not None:
                    statement += " LIMIT ?"
                    parameters.append(int(limit))
                rows = connection.execute(statement, parameters).fetchall()
        except sqlite3.DatabaseError:
            # 中文注释：索引损坏或并发写入冲突时退回空结果，不影响 Dashboard。
            return ()
        result: list[_IndexRow] = []
        for row in rows:
            timestamp = row[2]
            model = row[3]
            usage_json = row[4]
            if not isinstance(timestamp, (int, float)) or not isinstance(model, str):
                continue
            if not isinstance(usage_json, str):
                continue
            billing = row[5] if isinstance(row[5], str) else None
            project = row[6] if isinstance(row[6], str) and row[6] else None
            if project is None:
                # 中文注释：索引行本身不带项目时回退到文件级 session 工作目录。
                project = file_projects.get(str(row[0]))
            result.append(
                _IndexRow(
                    path=str(row[0]),
                    kind=str(row[1]),
                    timestamp=float(timestamp),
                    model=model,
                    usage_json=usage_json,
                    billing_usage_json=billing,
                    project=project,
                    account_key=row[7] if isinstance(row[7], str) else None,
                    account_name=row[8] if isinstance(row[8], str) else None,
                    account_id=row[9] if isinstance(row[9], str) else None,
                    product=row[10] if isinstance(row[10], str) else None,
                )
            )
        return tuple(result)

    def session_rows(self, paths: Sequence[str]) -> tuple[_IndexRow, ...]:
        """按路径读取会话的索引记录，用于统计轮数、上下文和累计用量。"""

        wanted = [str(path) for path in paths if path][:500]
        if not wanted:
            return ()
        placeholders = ", ".join("?" for _ in wanted)
        statement = (
            "SELECT path, kind, timestamp, model, usage_json, "
            "billing_usage_json, project FROM usage_delta "
            f"WHERE path IN ({placeholders}) ORDER BY path, timestamp, rowid"
        )
        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(statement, wanted).fetchall()
        except sqlite3.DatabaseError:
            return ()
        result: list[_IndexRow] = []
        for row in rows:
            if not isinstance(row[2], (int, float)) or not isinstance(row[3], str):
                continue
            if not isinstance(row[4], str):
                continue
            result.append(
                _IndexRow(
                    path=str(row[0]),
                    kind=str(row[1]),
                    timestamp=float(row[2]),
                    model=str(row[3]),
                    usage_json=row[4],
                    billing_usage_json=row[5] if isinstance(row[5], str) else None,
                    project=row[6] if isinstance(row[6], str) else None,
                )
            )
        return tuple(result)

    def supports_json_aggregation(self) -> bool:
        """探测索引是否支持 JSON1 聚合（用量检索的快速路径）。"""

        if self._json1 is None:
            try:
                with closing(self._connect()) as connection:
                    connection.execute(
                        "SELECT json_extract('{\"a\":1}', '$.a')"
                    ).fetchone()
                self._json1 = True
            except sqlite3.DatabaseError:
                self._json1 = False
        return self._json1

    def has_pending_long_context(self) -> bool:
        """判断是否还有未回填长上下文标记的行（结果只探测一次）。"""

        if self._pending_checked:
            return False
        try:
            with closing(self._connect()) as connection:
                row = connection.execute(
                    "SELECT 1 FROM usage_delta WHERE long_context IS NULL LIMIT 1"
                ).fetchone()
        except sqlite3.DatabaseError:
            return True
        if row is None:
            self._pending_checked = True
            return False
        return True

    def search_groups(self, **criteria: Any) -> tuple[dict[str, Any], ...]:
        """兼容旧内部调用；页面检索优先使用有界分页入口。"""

        result = self._query_groups(**criteria)
        assert isinstance(result, tuple)
        return result

    def search_page(
        self,
        *,
        group: str,
        sort: str,
        limit: int,
        offset: int,
        **criteria: Any,
    ) -> dict[str, Any]:
        """在 SQLite 内分组、排序和分页，仅将当前页与全量合计返回 Python。"""

        result = self._query_groups(**criteria, page=(group, sort, limit, offset))
        if isinstance(result, dict):
            return result
        return _empty_search_result(
            group=group, sort=sort, limit=limit, offset=offset
        )

    def _query_groups(
        self,
        *,
        since: float | None = None,
        until: float | None = None,
        models: Sequence[str] = (),
        session: str | None = None,
        project: str | None = None,
        account: str | None = None,
        keyword: str | None = None,
        page: tuple[str, str, int, int] | None = None,
    ) -> tuple[dict[str, Any], ...] | dict[str, Any]:
        """在 SQL 里按「日期 + 会话 + 模型 + 长上下文」聚合出 token 分桶。

        只返回聚合结果，不把逐条用量读进 Python；成本由调用方用每个分桶的
        显式长上下文标记计算，保证与逐条估算一致。账号身份用文件级账号表
        JOIN 出来，缺少账号信息的旧索引行按未知账号处理。
        """

        clauses: list[str] = [
            "(kind = 'total' OR path NOT IN "
            "(SELECT path FROM usage_delta WHERE kind = 'total'))"
        ]
        parameters: list[Any] = []
        if since is not None:
            clauses.append("timestamp >= ?")
            parameters.append(float(since))
        if until is not None:
            clauses.append("timestamp <= ?")
            parameters.append(float(until))
        selected_models = [item for item in models if item]
        if selected_models:
            placeholders = ", ".join("?" for _ in selected_models)
            clauses.append(f"model IN ({placeholders})")
            parameters.extend(selected_models)
        session_pattern = _search_pattern(session)
        if session_pattern is not None:
            clauses.append("path LIKE ? ESCAPE '\\'")
            parameters.append(session_pattern)
        try:
            with closing(self._connect()) as connection:
                file_projects = _file_projects(connection)
                project_pattern = _search_pattern(project)
                if project_pattern is not None:
                    clause, clause_parameters = _project_clause(
                        project_pattern,
                        file_projects,
                    )
                    clauses.append(clause)
                    parameters.extend(clause_parameters)
                keyword_pattern = _search_pattern(keyword)
                if keyword_pattern is not None:
                    keyword_clause, keyword_parameters = _keyword_clause(
                        keyword_pattern,
                        file_projects,
                    )
                    clauses.append(keyword_clause)
                    parameters.extend(keyword_parameters)
                account_pattern = _search_pattern(account)
                if account_pattern is not None:
                    clauses.append(_account_clause(account_pattern))
                    parameters.extend([account_pattern] * 4)
                where = " WHERE " + " AND ".join(clauses)
                connection.row_factory = sqlite3.Row
                statement = (
                    "SELECT usage_local_day(timestamp) "
                    "AS day, path, model, COALESCE(long_context, 0) AS long_context, "
                    "usage_price_period(model, timestamp) AS price_period, "
                    "accounts.account_key AS account_key, "
                    "accounts.account_name AS account_name, "
                    "accounts.account_id AS account_id, "
                    "accounts.product AS product, "
                    "COUNT(*) AS records, MIN(timestamp) AS first_at, "
                    "MAX(timestamp) AS last_at, "
                    "SUM(json_extract(usage_json, '$.input_tokens')) AS input_tokens, "
                    "SUM(json_extract(usage_json, '$.cached_input_tokens')) "
                    "AS cached_input_tokens, "
                    "SUM(json_extract(usage_json, '$.cache_write_input_tokens')) "
                    "AS cache_write_input_tokens, "
                    "SUM(json_extract(usage_json, '$.output_tokens')) AS output_tokens, "
                    "SUM(json_extract(usage_json, '$.reasoning_output_tokens')) "
                    "AS reasoning_output_tokens, "
                    "SUM(json_extract(usage_json, '$.total_tokens')) AS total_tokens, "
                    "SUM(COALESCE(json_extract(billing_usage_json, '$.input_tokens'), "
                    "json_extract(usage_json, '$.input_tokens'))) AS billing_input_tokens, "
                    "SUM(COALESCE(json_extract(billing_usage_json, "
                    "'$.cached_input_tokens'), "
                    "json_extract(usage_json, '$.cached_input_tokens'))) "
                    "AS billing_cached_input_tokens, "
                    "SUM(COALESCE(json_extract(billing_usage_json, "
                    "'$.cache_write_input_tokens'), "
                    "json_extract(usage_json, '$.cache_write_input_tokens'))) "
                    "AS billing_cache_write_input_tokens, "
                    "SUM(COALESCE(json_extract(billing_usage_json, '$.output_tokens'), "
                    "json_extract(usage_json, '$.output_tokens'))) "
                    "AS billing_output_tokens "
                    f"FROM usage_delta LEFT JOIN ({_FILE_ACCOUNT_VIEW}) AS accounts "
                    "ON accounts.account_path = usage_delta.path"
                    f"{where} "
                    "GROUP BY day, path, model, long_context, price_period, account_key, "
                    "account_name, account_id, product "
                    "ORDER BY last_at DESC"
                )
                if page is not None:
                    return _sql_search_page(
                        connection, statement, parameters, file_projects, page
                    )
                rows = connection.execute(statement, parameters).fetchall()
                results: list[dict[str, Any]] = []
                for row in rows:
                    payload = dict(row)
                    project = payload.get("project")
                    if not (isinstance(project, str) and project):
                        # 中文注释：索引行不带项目时回退到文件级 session 工作目录。
                        project = file_projects.get(str(payload.get("path")))
                    payload["project"] = project
                    results.append(payload)
        except sqlite3.DatabaseError:
            return ()
        return tuple(results)

    def facets(self) -> dict[str, Any]:
        """返回索引整体的模型、账号列表和覆盖时间范围。"""

        try:
            with closing(self._connect()) as connection:
                summary = connection.execute(
                    "SELECT COUNT(*), MIN(timestamp), MAX(timestamp), "
                    "COUNT(DISTINCT path), COUNT(DISTINCT model) FROM usage_delta"
                ).fetchone()
                model_rows = connection.execute(
                    "SELECT DISTINCT model FROM usage_delta "
                    "WHERE model <> '' ORDER BY model"
                ).fetchall()
                account_rows = connection.execute(
                    "SELECT DISTINCT account_name FROM usage_file_account "
                    "WHERE account_name <> '' ORDER BY account_name"
                ).fetchall()
        except sqlite3.DatabaseError:
            return {
                "records": 0,
                "sessions": 0,
                "models": [],
                "accounts": [],
                "first_at": None,
                "last_at": None,
            }
        return {
            "records": int(summary[0] or 0),
            "sessions": int(summary[3] or 0),
            "models": [str(row[0]) for row in model_rows],
            "accounts": [str(row[0]) for row in account_rows][:200],
            "first_at": float(summary[1]) if summary[1] is not None else None,
            "last_at": float(summary[2]) if summary[2] is not None else None,
        }

    def save(
        self,
        path: Path,
        cached_file: _CachedFile,
        total_deltas: tuple[UsageDelta, ...],
        fallback_deltas: tuple[UsageDelta, ...],
        replace_deltas: bool,
        expected: tuple[tuple[int, int, int], int] | None = None,
    ) -> str:
        """保存文件检查点，只追加本轮新产生的增量。

        ``expected`` 是这次追加所依据的检查点：``(签名, next_offset)``。追加
        （``replace_deltas=False``）时在同一个写事务里先核对数据库里的当前
        检查点，不存在或不一致说明别的实例已经推进或删除了它，返回
        ``SAVE_CONFLICT`` 且不写任何东西，避免同一段 JSONL 被追加两次。
        整份替换不依赖旧检查点，传 None 即可。

        返回 ``SAVE_SAVED`` / ``SAVE_CONFLICT`` / ``SAVE_FAILED``。处在
        ``transaction()`` 里时 ``SAVE_SAVED`` 还要等外层提交成功才算落盘。
        """

        try:
            with self._write_connection(immediate=True) as connection:
                if not replace_deltas and expected is not None:
                    row = connection.execute(
                        """
                        SELECT inode, mtime_ns, file_size, next_offset
                        FROM usage_file_state
                        WHERE path = ?
                        """,
                        (str(path),),
                    ).fetchone()
                    current = (
                        None
                        if row is None
                        else ((int(row[0]), int(row[1]), int(row[2])), int(row[3]))
                    )
                    expected_key = (
                        (
                            int(expected[0][0]),
                            int(expected[0][1]),
                            int(expected[0][2]),
                        ),
                        int(expected[1]),
                    )
                    if current != expected_key:
                        raise _CheckpointConflict()
                if replace_deltas:
                    connection.execute(
                        "DELETE FROM usage_delta WHERE path = ?",
                        (str(path),),
                    )
                rows = [
                    _delta_to_row(str(path), "total", delta)
                    for delta in total_deltas
                ]
                rows.extend(
                    _delta_to_row(str(path), "fallback", delta)
                    for delta in fallback_deltas
                )
                if rows:
                    connection.executemany(
                        """
                        INSERT INTO usage_delta(
                            path, kind, timestamp, model, usage_json,
                            billing_usage_json, project, long_context
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                connection.execute(
                    """
                    INSERT INTO usage_file_state(
                        path, inode, mtime_ns, file_size, next_offset,
                        complete, state_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        inode = excluded.inode,
                        mtime_ns = excluded.mtime_ns,
                        file_size = excluded.file_size,
                        next_offset = excluded.next_offset,
                        complete = excluded.complete,
                        state_json = excluded.state_json
                    """,
                    (
                        str(path),
                        cached_file.signature[0],
                        cached_file.signature[1],
                        cached_file.signature[2],
                        cached_file.next_offset,
                        int(cached_file.complete),
                        _state_to_json(cached_file.state),
                    ),
                )
        except _CheckpointConflict:
            return SAVE_CONFLICT
        except (OSError, OverflowError, TypeError, ValueError, sqlite3.DatabaseError):
            # 中文注释：持久化失败不中断额度监控，由调用方作废内存缓存并重试。
            return SAVE_FAILED
        return SAVE_SAVED

    def missing_with_details(
        self,
        live_paths: Iterable[Path],
        roots: Sequence[Path],
    ) -> tuple[Path, ...]:
        """返回文件已消失、仍在扫描根内且有明细的索引路径。

        中文注释：归档或清理会话后，源文件不在了，但历史用量仍应计入统计，
        直到保留期把明细清空。目录列举和注册表都可能短暂继续给出已删除的
        路径，这里以「文件确实不存在」为准；仍在磁盘上的路径交给调用方按
        当前来源处理。一次全表读取，调用方按来源签名缓存结果。
        """

        live = {str(path) for path in live_paths}
        normalized_roots = tuple(
            path.expanduser() for path in roots if str(path).strip()
        )
        if not normalized_roots:
            return ()
        try:
            with closing(self._connect()) as connection:
                rows = connection.execute(
                    """
                    SELECT state.path,
                           EXISTS(
                               SELECT 1 FROM usage_delta AS delta
                               WHERE delta.path = state.path
                           )
                    FROM usage_file_state AS state
                    """
                ).fetchall()
        except (OSError, sqlite3.DatabaseError):
            return ()
        retained: list[Path] = []
        for raw_path, has_details in rows:
            if not has_details or str(raw_path) in live:
                continue
            path = Path(str(raw_path))
            if path.is_file():
                continue
            if not _under_any_root(path, normalized_roots):
                continue
            retained.append(path)
        return tuple(retained)

    def retained_accounts(
        self,
        paths: Iterable[Path],
    ) -> dict[Path, _UsageSource]:
        """从文件级账号表还原保留来源的账号身份。"""

        wanted = [str(path) for path in paths]
        if not wanted:
            return {}
        result: dict[Path, _UsageSource] = {}
        try:
            with closing(self._connect()) as connection:
                for offset in range(0, len(wanted), 500):
                    batch = wanted[offset : offset + 500]
                    placeholders = ", ".join("?" for _ in batch)
                    rows = connection.execute(
                        f"""
                        SELECT path, account_key, account_name, account_id,
                               profile_name, product
                        FROM usage_file_account
                        WHERE path IN ({placeholders})
                        """,
                        batch,
                    ).fetchall()
                    for row in rows:
                        path = Path(str(row[0]))
                        account_id = (
                            str(row[3]) if isinstance(row[3], str) else None
                        )
                        profile_name = (
                            str(row[4])
                            if isinstance(row[4], str) and str(row[4]).strip()
                            else (str(row[2]) if isinstance(row[2], str) else "")
                        )
                        product = str(row[5]) if isinstance(row[5], str) else None
                        result[path] = _UsageSource(
                            profile_name=profile_name or _UNKNOWN_RETAINED_SOURCE,
                            account_id=account_id,
                            codex_home=None,
                            product=product,
                        )
        except (OSError, sqlite3.DatabaseError):
            return result
        return result

    def prune(
        self,
        paths: Mapping[Path, Any],
        retain: Iterable[Path] = (),
    ) -> bool:
        """删除不在扫描范围、也不属于保留来源的文件索引。

        ``paths`` 是当前仍在扫描的活来源；``retain`` 是文件已消失但历史用量
        仍需保留的路径。中文注释：只按「不在允许集合」删除，保留来源因此不会
        被每轮清理掉；文件还在但被去重或排除的记录仍会删除。
        """

        allowed = {str(path) for path in paths}
        allowed.update(str(path) for path in retain)
        try:
            with self._write_connection() as connection:
                rows = connection.execute(
                    "SELECT path FROM usage_file_state"
                ).fetchall()
                stale = [(row[0],) for row in rows if row[0] not in allowed]
                if stale:
                    connection.executemany(
                        "DELETE FROM usage_delta WHERE path = ?",
                        stale,
                    )
                    connection.executemany(
                        "DELETE FROM usage_file_state WHERE path = ?",
                        stale,
                    )
                account_rows = connection.execute(
                    "SELECT path FROM usage_file_account"
                ).fetchall()
                stale_accounts = [
                    (row[0],) for row in account_rows if row[0] not in allowed
                ]
                if stale_accounts:
                    connection.executemany(
                        "DELETE FROM usage_file_account WHERE path = ?",
                        stale_accounts,
                    )
        except (OSError, sqlite3.DatabaseError):
            return False
        return True

    def save_file_accounts(self, sources: Mapping[Path, _UsageSource]) -> bool:
        """把每个 JSONL 文件所属的账号身份写入索引，供按账号聚合使用。

        写入失败时返回 False，调用方据此决定下一轮是否重试。

        中文注释：账号身份来自 profile / auth.json，不在 token 明细里；这里按
        文件覆盖写入，既让检索能按账号分组和筛选，也保证 profile 换号后旧会话
        仍然归到写入当时的账号。
        """

        rows = [
            (
                str(path),
                source.account_key,
                source.account_name,
                source.account_id,
                source.profile_name,
                source.product,
            )
            for path, source in sources.items()
        ]
        if not rows:
            return True
        try:
            with self._write_connection() as connection:
                connection.executemany(
                    """
                    INSERT INTO usage_file_account(
                        path, account_key, account_name, account_id,
                        profile_name, product
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(path) DO UPDATE SET
                        account_key = excluded.account_key,
                        account_name = excluded.account_name,
                        account_id = excluded.account_id,
                        profile_name = excluded.profile_name,
                        product = excluded.product
                    WHERE usage_file_account.account_key IS NOT excluded.account_key
                        OR usage_file_account.account_name IS NOT excluded.account_name
                        OR usage_file_account.account_id IS NOT excluded.account_id
                        OR usage_file_account.profile_name IS NOT excluded.profile_name
                        OR usage_file_account.product IS NOT excluded.product
                    """,
                    rows,
                )
        except (OSError, OverflowError, TypeError, ValueError, sqlite3.DatabaseError):
            # 中文注释：账号表写入失败只影响分组展示，不影响 token 索引。
            return False
        return True


class _CheckpointConflict(Exception):
    """追加所依据的检查点与数据库不一致，用于回滚当前 SAVEPOINT。"""


def _error_text(error: BaseException) -> str:
    """把数据库异常转成简短文字，供健康摘要显示。"""

    text = str(error).strip()
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def _under_any_root(path: Path, roots: Sequence[Path]) -> bool:
    """判断路径是否仍位于任一扫描根之下（不解析符号链接）。"""

    for root in roots:
        try:
            if path == root or root in path.parents:
                return True
        except OSError:  # pragma: no cover - 纯路径比较通常不会失败
            continue
    return False


def _upgrade_parser_version(connection: sqlite3.Connection) -> None:
    """解析规则升级：重建还在文件的明细，保留已消失文件的记录。

    中文注释：原文件还在的索引整份重建；原文件已删除的读不回来，保留明细
    和检查点但作废签名（inode=0、offset=0、complete=0），文件恢复后签名对
    不上，会从零整份重读，不会重复追加。账号表同样只保留这些路径，避免
    换号信息被一并清掉。
    """

    keep: set[str] = set()
    state_paths: set[str] = set()
    account_paths: set[str] = set()
    delta_paths: set[str] = set()
    try:
        state_paths = {
            str(row[0])
            for row in connection.execute("SELECT path FROM usage_file_state")
        }
        account_paths = {
            str(row[0])
            for row in connection.execute("SELECT path FROM usage_file_account")
        }
        delta_paths = {
            str(row[0])
            for row in connection.execute("SELECT DISTINCT path FROM usage_delta")
        }
    except sqlite3.DatabaseError:
        pass
    for raw_path in state_paths:
        path = Path(str(raw_path))
        try:
            exists = path.is_file()
        except OSError:
            exists = False
        if not exists:
            # 中文注释：原文件已消失，明细读不回来；保留状态和明细，只作废
            # 签名，让文件恢复后整份重读而不是重复追加。
            keep.add(str(raw_path))
    stale_state = [(path,) for path in state_paths if path not in keep]
    stale_accounts = [(path,) for path in account_paths if path not in keep]
    stale_deltas = [(path,) for path in delta_paths if path not in keep]
    if stale_deltas:
        connection.executemany(
            "DELETE FROM usage_delta WHERE path = ?",
            stale_deltas,
        )
    if stale_state:
        connection.executemany(
            "DELETE FROM usage_file_state WHERE path = ?",
            stale_state,
        )
    if stale_accounts:
        connection.executemany(
            "DELETE FROM usage_file_account WHERE path = ?",
            stale_accounts,
        )
    if not keep:
        return
    connection.executemany(
        """
        UPDATE usage_file_state
        SET inode = 0, mtime_ns = 0, file_size = 0, next_offset = 0,
            complete = 0
        WHERE path = ?
        """,
        [(path,) for path in keep],
    )


def _cached_file_from_rows(
    state_row: Sequence[Any],
    delta_rows: Iterable[Sequence[Any]],
    usage_cache: dict[str, TokenUsage | None] | None = None,
) -> _CachedFile | None:
    """把 usage_file_state 一行和它的 usage_delta 行还原成缓存；损坏返回 None。

    ``state_row`` 依次是 inode、mtime_ns、file_size、next_offset、complete、
    state_json；``delta_rows`` 依次是 kind、timestamp、model、usage_json、
    billing_usage_json、project，且已按 rowid 排序。
    """

    state = _state_from_json(state_row[5])
    if state is None:
        return None
    total_deltas: list[UsageDelta] = []
    fallback_deltas: list[UsageDelta] = []
    for delta_row in delta_rows:
        delta = _delta_from_row(tuple(delta_row), usage_cache)
        if delta is None:
            return None
        if delta_row[0] == "total":
            total_deltas.append(delta)
        elif delta_row[0] == "fallback":
            fallback_deltas.append(delta)
        else:
            return None
    return _CachedFile(
        signature=(int(state_row[0]), int(state_row[1]), int(state_row[2])),
        next_offset=int(state_row[3]),
        total_deltas=tuple(total_deltas),
        fallback_deltas=tuple(fallback_deltas),
        state=state,
        complete=bool(state_row[4]),
    )


def _delta_to_row(path: str, kind: str, delta: UsageDelta) -> tuple[object, ...]:
    """把一个 token 增量转换成 SQLite 行。"""

    billing_usage = delta.billing_usage or delta.usage
    return (
        path,
        kind,
        delta.timestamp,
        delta.model,
        json.dumps(delta.usage.to_dict(), separators=(",", ":")),
        json.dumps(billing_usage.to_dict(), separators=(",", ":")),
        delta.project,
        _long_context_flag(billing_usage, delta.model, delta.timestamp),
    )


def _long_context_flag(
    usage: TokenUsage,
    model: str,
    timestamp: float | None = None,
) -> int:
    """判断一次用量是否按长上下文计价，结果随行落盘供聚合查询分组。"""

    pricing = _lookup_pricing(model, timestamp)
    if pricing is None:
        return 0
    return 1 if _is_long_context(usage.input_tokens, pricing) else 0


def _has_pending_long_context(connection: sqlite3.Connection) -> bool:
    """判断索引里是否还有等待回填长上下文标记的行。"""

    try:
        row = connection.execute(
            "SELECT 1 FROM usage_delta WHERE long_context IS NULL LIMIT 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        return False
    return row is not None


def _backfill_long_context(connection: sqlite3.Connection) -> int:
    """给旧索引行补齐长上下文标记，只做一次。"""

    rows = connection.execute(
        "SELECT rowid, model, billing_usage_json, usage_json, timestamp FROM usage_delta"
    ).fetchall()
    updates: list[tuple[int, int]] = []
    for row_id, model, billing_json, usage_json, timestamp in rows:
        if not isinstance(model, str):
            continue
        payload = billing_json if isinstance(billing_json, str) else usage_json
        if not isinstance(payload, str):
            continue
        try:
            usage = _usage_from_object(json.loads(payload))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
        if usage is None:
            continue
        when = float(timestamp) if isinstance(timestamp, (int, float)) else None
        updates.append((_long_context_flag(usage, model, when), int(row_id)))
    if updates:
        connection.executemany(
            "UPDATE usage_delta SET long_context = ? WHERE rowid = ?",
            updates,
        )
    return len(updates)
