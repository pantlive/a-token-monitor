"""prompts.sqlite3：提问全文索引。建库后权限 0600，检索优先 FTS5 trigram。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Sequence

from ..redact.rules import redact_text_plain


# 中文注释：入库前先脱敏，再按 UTF-8 字节截断，避免一条超长提问撑大索引。
_TEXT_LIMIT_BYTES = 4096

_MODE_KEY = "search_mode"

# 中文注释：批量查询签名时每批最多的路径数。
_STATE_BATCH = 500


@dataclass(frozen=True)
class PromptRow:
    """一条已脱敏的历史提问。"""

    id: int
    product: str
    session_id: str
    cwd: str
    ts: float
    text: str
    # 中文注释：仅用于判断原会话是否还在，不交给网页（避免泄露本机路径）。
    path: str = ""


class PromptStore:
    """短连接读写提问索引。连接不跨线程共享。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._mode = "like"
        self._initialize()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    @property
    def mode(self) -> str:
        """当前检索模式：``fts`` 或 ``like``。"""

        return self._mode

    def file_state(self, product: str, path: str) -> dict[str, tuple[int, float]]:
        """返回这个文件已索引的会话签名：session_id -> (size, mtime)。"""

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT session_id, size, mtime
                FROM prompt_file_state
                WHERE product = ? AND path = ?
                """,
                (product, path),
            ).fetchall()
        return {
            str(session_id): (int(size), float(mtime))
            for session_id, size, mtime in rows
        }

    def file_states(
        self, keys: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], dict[str, tuple[int, float]]]:
        """用一个连接分批查多个 (product, path) 的签名。

        返回 (product, path) -> {session_id: (size, mtime)}；库里没有的路径不出现。
        中文注释：按产品分组，每批最多 ``_STATE_BATCH`` 个路径，参数个数始终低于
        旧版 SQLite 的 999 上限。
        """

        by_product: dict[str, list[str]] = {}
        for product, path in keys:
            by_product.setdefault(str(product), []).append(str(path))
        result: dict[tuple[str, str], dict[str, tuple[int, float]]] = {}
        if not by_product:
            return result
        with closing(self._connect()) as connection:
            for product, paths in by_product.items():
                unique = list(dict.fromkeys(paths))
                for offset in range(0, len(unique), _STATE_BATCH):
                    batch = unique[offset : offset + _STATE_BATCH]
                    placeholders = ",".join("?" for _ in batch)
                    rows = connection.execute(
                        f"""
                        SELECT path, session_id, size, mtime
                        FROM prompt_file_state
                        WHERE product = ? AND path IN ({placeholders})
                        """,
                        (product, *batch),
                    ).fetchall()
                    for path, session_id, size, mtime in rows:
                        result.setdefault((product, str(path)), {})[
                            str(session_id)
                        ] = (int(size), float(mtime))
        return result

    def replace_path(
        self,
        product: str,
        path: str,
        sessions: Sequence[tuple[str, int, float]],
        prompts: Sequence[tuple[str, str, float, str]],
    ) -> None:
        """同一个路径先删后插。``sessions`` 是签名，``prompts`` 是原始提问。

        prompts 的每一项是 (session_id, cwd, ts, raw_text)。文本在这里脱敏并截断。
        """

        unique_sessions: dict[str, tuple[str, int, float]] = {}
        for session_id, size, mtime in sessions:
            unique_sessions[str(session_id)] = (
                str(session_id),
                int(size),
                float(mtime),
            )
        with closing(self._connect()) as connection, connection:
            self._delete_path(connection, product, path)
            for session_id, size, mtime in unique_sessions.values():
                connection.execute(
                    """
                    INSERT INTO prompt_file_state(product, path, session_id, size, mtime)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (product, path, session_id, int(size), float(mtime)),
                )
            for session_id, cwd, ts, raw_text in prompts:
                text = _prepare_text(raw_text)
                if not text:
                    continue
                cursor = connection.execute(
                    """
                    INSERT INTO prompt(product, session_id, path, cwd, ts, text)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (product, session_id, path, cwd or "", float(ts), text),
                )
                if self._mode == "fts" and cursor.lastrowid is not None:
                    connection.execute(
                        "INSERT INTO prompt_fts(rowid, text) VALUES (?, ?)",
                        (int(cursor.lastrowid), text.casefold()),
                    )

    def prune_absent(
        self,
        seen: set[tuple[str, str]],
        *,
        roots: Sequence[Path] = (),
        cutoff: float | None = None,
        live_sessions: set[tuple[str, str]] | None = None,
    ) -> None:
        """删掉本轮没有再见到的路径。只能在完整扫完之后调用。

        与用量索引相同的保留规则：原文件确实消失、仍在当前扫描根内、且
        还有提问的路径保留到 ``cutoff``（lookback_days 到期）为止；同一会话
        已在别处出现时删除旧路径；文件还在但被排除或去重的记录照常删除。
        """

        normalized_roots = tuple(Path(root).expanduser() for root in roots)
        live = live_sessions or set()
        with closing(self._connect()) as connection, connection:
            latest_by_path = {
                (str(product), str(path)): float(latest)
                for product, path, latest in connection.execute(
                    """
                    SELECT product, path, MAX(ts)
                    FROM prompt
                    GROUP BY product, path
                    """
                )
                if isinstance(latest, (int, float))
            }
            rows = connection.execute(
                """
                SELECT product, path, session_id
                FROM prompt_file_state
                """
            ).fetchall()
            by_path: dict[tuple[str, str], dict[str, object]] = {}
            sessions_by_path: dict[tuple[str, str], set[str]] = {}
            for product, path, session_id in rows:
                key = (str(product), str(path))
                bucket = by_path.setdefault(key, {"latest": None})
                latest = latest_by_path.get(key)
                if latest is not None:
                    bucket["latest"] = latest
                sessions_by_path.setdefault(key, set()).add(str(session_id))
            seen_sessions: set[tuple[str, str]] = set(live)
            for product, path in seen:
                for session_id in sessions_by_path.get((product, path), set()):
                    seen_sessions.add((product, session_id))
            for key, bucket in by_path.items():
                if key in seen:
                    continue
                product, path_text = key
                path = Path(path_text)
                sessions = sessions_by_path.get(key, set())
                # 同一会话已在别处出现：旧路径整条清掉，避免检索到重复记录。
                if any((product, item) in seen_sessions for item in sessions):
                    self._delete_path(connection, product, path_text)
                    continue
                if not path.exists():
                    if normalized_roots and not _under_any(path, normalized_roots):
                        self._delete_path(connection, product, path_text)
                        continue
                    stored_latest = bucket.get("latest")
                    if cutoff is not None and (
                        not isinstance(stored_latest, (int, float))
                        or stored_latest < cutoff
                    ):
                        self._delete_path(connection, product, path_text)
                    continue
                # 文件还在却没被本轮扫到：已排除、去重或格式不再支持。
                self._delete_path(connection, product, path_text)

    def search_rows(
        self,
        *,
        keyword: str,
        product: str | None,
        since: float | None,
        cwd: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[PromptRow], int]:
        """按时间倒序返回一页提问。连接关闭前把行拷出来。"""

        clauses: list[str] = []
        arguments: list[object] = []
        folded = keyword.casefold()
        use_fts = self._mode == "fts" and len(folded) >= 3
        if use_fts:
            clauses.append("prompt_fts MATCH ?")
            arguments.append(_fts_query(folded))
        elif folded:
            clauses.append("prompt.text LIKE ? ESCAPE '\\'")
            arguments.append(_like_pattern(keyword))
        if product:
            clauses.append("prompt.product = ?")
            arguments.append(product)
        if since is not None:
            clauses.append("prompt.ts >= ?")
            arguments.append(float(since))
        if cwd:
            clauses.append("prompt.cwd LIKE ? ESCAPE '\\'")
            arguments.append(_like_pattern(cwd))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        source = (
            "prompt JOIN prompt_fts ON prompt.id = prompt_fts.rowid"
            if use_fts
            else "prompt"
        )
        with closing(self._connect()) as connection:
            total_row = connection.execute(
                f"SELECT COUNT(*) FROM {source} {where}",
                tuple(arguments),
            ).fetchone()
            total = int(total_row[0]) if total_row is not None else 0
            found = connection.execute(
                f"""
                SELECT prompt.id, prompt.product, prompt.session_id,
                       prompt.cwd, prompt.ts, prompt.text, prompt.path
                FROM {source}
                {where}
                ORDER BY prompt.ts DESC, prompt.id DESC
                LIMIT ? OFFSET ?
                """,
                tuple([*arguments, int(limit), int(offset)]),
            ).fetchall()
        rows = [
            PromptRow(
                id=int(row[0]),
                product=str(row[1]),
                session_id=str(row[2]),
                cwd=str(row[3] or ""),
                ts=float(row[4]),
                text=str(row[5] or ""),
                path=str(row[6] or ""),
            )
            for row in found
        ]
        return rows, total

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS prompt_file_state (
                    product TEXT NOT NULL,
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime REAL NOT NULL,
                    PRIMARY KEY (product, path, session_id)
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS prompt (
                    id INTEGER PRIMARY KEY,
                    product TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    ts REAL NOT NULL,
                    text TEXT NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS prompt_ts_index
                ON prompt(ts DESC, id DESC)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS prompt_product_ts_index
                ON prompt(product, ts DESC)
                """
            )
        mode = self._stored_mode()
        if mode == "fts" and not self._fts_exists():
            mode = None
        if mode not in {"fts", "like"}:
            mode = "fts" if self._try_create_fts() else "like"
            self._write_mode(mode)
        self._mode = mode

    def _stored_mode(self) -> str | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT value FROM meta WHERE key = ?",
                (_MODE_KEY,),
            ).fetchone()
        if row is None:
            return None
        value = str(row[0])
        return value if value in {"fts", "like"} else None

    def _fts_exists(self) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'prompt_fts'
                """
            ).fetchone()
        return row is not None

    def _try_create_fts(self) -> bool:
        """FTS5 trigram 不可用时返回 False，调用方改走 LIKE。"""

        try:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS prompt_fts
                    USING fts5(text, tokenize='trigram')
                    """
                )
        except sqlite3.OperationalError:
            return False
        return self._fts_exists()

    def _write_mode(self, mode: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """
                INSERT INTO meta(key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (_MODE_KEY, mode),
            )

    def _delete_path(
        self, connection: sqlite3.Connection, product: str, path: str
    ) -> None:
        if self._mode == "fts":
            connection.execute(
                """
                DELETE FROM prompt_fts
                WHERE rowid IN (
                    SELECT id FROM prompt WHERE product = ? AND path = ?
                )
                """,
                (product, path),
            )
        connection.execute(
            "DELETE FROM prompt WHERE product = ? AND path = ?",
            (product, path),
        )
        connection.execute(
            "DELETE FROM prompt_file_state WHERE product = ? AND path = ?",
            (product, path),
        )


def _under_any(path: Path, roots: Sequence[Path]) -> bool:
    """路径是否位于任一扫描根之下（不解析符号链接）。"""

    for root in roots:
        try:
            if path == root or root in path.parents:
                return True
        except OSError:  # pragma: no cover - 纯路径比较
            continue
    return False


def _prepare_text(text: str) -> str:
    """脱敏后再截到 4KB，不把码点切成半个。"""

    cleaned = redact_text_plain(text or "")
    raw = cleaned.encode("utf-8")
    if len(raw) > _TEXT_LIMIT_BYTES:
        cleaned = raw[:_TEXT_LIMIT_BYTES].decode("utf-8", errors="ignore")
    return cleaned.strip()


def _like_pattern(value: str) -> str:
    escaped = (
        value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    )
    return f"%{escaped}%"


def _fts_query(folded: str) -> str:
    """把关键词包成 FTS5 短语，避免查询语法被当成运算符。"""

    return '"' + folded.replace('"', '""') + '"'
