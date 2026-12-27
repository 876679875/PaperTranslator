"""本地 SQLite 翻译历史记录持久化模块（独立保存在用户数据目录，升级覆盖不丢失）。"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from config import get_default_data_dir

_VALID_STATUSES = {"done", "skipped", "failed", "cancelled"}


@dataclass(frozen=True)
class TranslationHistoryItem:
    """单条论文翻译历史记录。"""

    id: int
    created_at: str
    title: str
    source: str
    source_pdf: str
    dual_pdf: str
    mono_pdf: str
    engine_name: str
    model_name: str
    lang_pair: str
    status: str  # done | skipped | failed | cancelled
    duration_sec: float
    error: str = ""

    @property
    def primary_output_pdf(self) -> str:
        for path in (self.dual_pdf, self.mono_pdf):
            if path and Path(path).is_file():
                return path
        return self.dual_pdf or self.mono_pdf


class HistoryStore:
    """线程安全的 SQLite 翻译历史存储（显式关闭连接，防止句柄泄漏）。"""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else (get_default_data_dir() / "history.db")
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS translation_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT '本地',
                    source_pdf TEXT NOT NULL,
                    dual_pdf TEXT NOT NULL DEFAULT '',
                    mono_pdf TEXT NOT NULL DEFAULT '',
                    engine_name TEXT NOT NULL DEFAULT '',
                    model_name TEXT NOT NULL DEFAULT '',
                    lang_pair TEXT NOT NULL DEFAULT 'en -> zh',
                    status TEXT NOT NULL DEFAULT 'done',
                    duration_sec REAL NOT NULL DEFAULT 0.0,
                    error TEXT NOT NULL DEFAULT ''
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_created ON translation_history(created_at DESC, id DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_history_status ON translation_history(status)"
            )

    @staticmethod
    def _row_to_item(r: sqlite3.Row) -> TranslationHistoryItem:
        return TranslationHistoryItem(
            id=int(r["id"]),
            created_at=str(r["created_at"]),
            title=str(r["title"]),
            source=str(r["source"]),
            source_pdf=str(r["source_pdf"]),
            dual_pdf=str(r["dual_pdf"]),
            mono_pdf=str(r["mono_pdf"]),
            engine_name=str(r["engine_name"]),
            model_name=str(r["model_name"]),
            lang_pair=str(r["lang_pair"]),
            status=str(r["status"]),
            duration_sec=float(r["duration_sec"] or 0.0),
            error=str(r["error"] or ""),
        )

    def add(
        self,
        *,
        title: str,
        source_pdf: str | Path,
        source: str = "本地",
        dual_pdf: str | Path | None = None,
        mono_pdf: str | Path | None = None,
        engine_name: str = "",
        model_name: str = "",
        lang_pair: str = "en -> zh",
        status: str = "done",
        duration_sec: float = 0.0,
        error: str = "",
        created_at: str | None = None,
    ) -> int:
        clean_status = status if status in _VALID_STATUSES else "failed"
        ts = created_at or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        src_str = str(source_pdf)
        dual_str = str(dual_pdf) if dual_pdf else ""
        mono_str = str(mono_pdf) if mono_pdf else ""
        clean_title = (title or Path(src_str).stem or "未命名论文").strip()[:300]
        clean_error = (error or "").strip()[:1000]
        clean_dur = max(0.0, float(duration_sec or 0.0))

        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                INSERT INTO translation_history (
                    created_at, title, source, source_pdf, dual_pdf, mono_pdf,
                    engine_name, model_name, lang_pair, status, duration_sec, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    clean_title,
                    (source or "本地").strip()[:40],
                    src_str,
                    dual_str,
                    mono_str,
                    (engine_name or "").strip()[:120],
                    (model_name or "").strip()[:120],
                    (lang_pair or "en -> zh").strip()[:40],
                    clean_status,
                    clean_dur,
                    clean_error,
                ),
            )
            return int(cur.lastrowid or 0)

    def get_by_ids(self, ids: list[int]) -> list[TranslationHistoryItem]:
        clean_ids = [int(i) for i in ids if int(i) > 0]
        if not clean_ids:
            return []
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT id, created_at, title, source, source_pdf, dual_pdf, mono_pdf,
                       engine_name, model_name, lang_pair, status, duration_sec, error
                FROM translation_history
                WHERE id IN ({placeholders})
                ORDER BY id DESC
                """,
                clean_ids,
            ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def list_items(
        self,
        *,
        search: str = "",
        status_filter: str = "all",
        limit: int = 500,
    ) -> list[TranslationHistoryItem]:
        clauses: list[str] = []
        params: list[object] = []

        sf = (status_filter or "all").strip().lower()
        if sf in _VALID_STATUSES:
            clauses.append("status = ?")
            params.append(sf)

        kw = (search or "").strip()
        if kw:
            like = f"%{kw}%"
            clauses.append(
                "(title LIKE ? OR source_pdf LIKE ? OR dual_pdf LIKE ? OR mono_pdf LIKE ? "
                "OR engine_name LIKE ? OR model_name LIKE ?)"
            )
            params.extend([like] * 6)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(2000, int(limit or 500)))
        params.append(safe_limit)

        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT id, created_at, title, source, source_pdf, dual_pdf, mono_pdf,
                       engine_name, model_name, lang_pair, status, duration_sec, error
                FROM translation_history
                {where_sql}
                ORDER BY id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

        return [self._row_to_item(r) for r in rows]

    def delete_many(self, ids: list[int]) -> int:
        clean_ids = [int(i) for i in ids if int(i) > 0]
        if not clean_ids:
            return 0
        placeholders = ",".join("?" for _ in clean_ids)
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                f"DELETE FROM translation_history WHERE id IN ({placeholders})",
                clean_ids,
            )
            return int(cur.rowcount or 0)

    def clear_failed(self) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                "DELETE FROM translation_history WHERE status IN ('failed', 'cancelled')"
            )
            return int(cur.rowcount or 0)

    def clear_all(self) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute("DELETE FROM translation_history")
            return int(cur.rowcount or 0)

    def stats(self) -> dict[str, int]:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM translation_history GROUP BY status"
            ).fetchall()
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        total = sum(counts.values())
        return {
            "total": total,
            "done": counts.get("done", 0),
            "skipped": counts.get("skipped", 0),
            "failed": counts.get("failed", 0) + counts.get("cancelled", 0),
        }
