"""Zotero 与 Mendeley 本地文献库只读扫描器（绝不修改外部数据库）。"""

from __future__ import annotations

import re
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath


_UUID_STEM_RE = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{32})(?:[_-]\d+)?$",
    re.IGNORECASE,
)


def extract_pdf_display_title(pdf_path: Path) -> str:
    """从 PDF 元数据或首页大号字体中提取真实论文标题，用于替代 Mendeley 的 UUID 文件名。"""
    stem = pdf_path.stem
    try:
        import fitz  # PyMuPDF

        with fitz.open(pdf_path) as doc:
            meta_title = (doc.metadata or {}).get("title", "").strip()
            # 过滤明显无效的元数据（如纯文件名、UUID、Abstract 或 .fm/.doc/.pdf）
            if (
                meta_title
                and len(meta_title) >= 6
                and not _UUID_STEM_RE.match(meta_title)
                and meta_title.lower() not in ("untitled", "document", "microsoft word", "abstract")
                and not meta_title.lower().endswith((".pdf", ".fm", ".doc", ".docx", ".tex"))
            ):
                return " ".join(meta_title.split())[:180]

            # 回退：从首页挑最大字号的连续文本行作为论文标题
            if len(doc) > 0:
                page = doc[0]
                blocks = page.get_text("dict").get("blocks", [])
                spans_info: list[tuple[float, float, str]] = []
                for blk in blocks:
                    if blk.get("type") != 0:
                        continue
                    for line in blk.get("lines", []):
                        line_text = "".join(s.get("text", "") for s in line.get("spans", [])).strip()
                        if not line_text or len(line_text) < 4:
                            continue
                        max_size = max((float(s.get("size", 0)) for s in line.get("spans", [])), default=0.0)
                        y0 = float(line.get("bbox", [0, 0, 0, 0])[1])
                        if y0 < page.rect.height * 0.55:
                            spans_info.append((max_size, y0, line_text))
                if spans_info:
                    top_size = max(item[0] for item in spans_info)
                    title_lines = [
                        item[2]
                        for item in sorted(spans_info, key=lambda x: x[1])
                        if item[0] >= top_size - 1.5
                    ]
                    candidate = " ".join(title_lines[:3]).strip()
                    if len(candidate) >= 6:
                        return " ".join(candidate.split())[:180]
    except Exception:
        pass
    return stem


@dataclass
class LibraryPaper:
    """从 Zotero 或 Mendeley 扫描到的单篇 PDF 文献。"""

    source: str  # "zotero" | "mendeley"
    title: str
    pdf_path: Path
    collection: str = "未分类"
    modified_at: str = ""
    size_mb: float = 0.0
    item_key: str = ""
    collections: tuple[str, ...] = ()


def _copy_sqlite_snapshot(db_path: Path, temp_dir: Path) -> Path:
    """只读备份包含已提交 WAL 的一致视图，锁冲突时有限重试。"""
    snapshot = temp_dir / db_path.name
    uri = db_path.resolve().as_uri() + "?mode=ro"

    # backup() 内部会无限重试 BUSY/LOCKED，connect(timeout=...) 无法单独限制它。
    def check_lock(status: int, remaining: int, total: int) -> None:
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise sqlite3.OperationalError("Zotero 数据库正忙，请稍后重试")

    for attempt in range(3):
        try:
            with closing(sqlite3.connect(uri, uri=True, timeout=0.25)) as src, closing(
                sqlite3.connect(snapshot)
            ) as dst:
                src.backup(dst, progress=check_lock)
            return snapshot
        except sqlite3.OperationalError:
            if attempt == 2:
                raise
            time.sleep(0.1 * (attempt + 1))


def _resolve_attachment(storage_dir: Path, att_key: str, raw_path: str) -> Path | None:
    """在访问文件前拒绝网络路径，并将 storage: 附件限制在其专属目录内。"""
    stored = raw_path.startswith("storage:")
    name = raw_path.removeprefix("storage:")
    win_path = PureWindowsPath(name)
    if name.replace("\\", "/").startswith("//") or win_path.suffix.lower() != ".pdf":
        return None
    try:
        if stored:
            if not re.fullmatch(r"[A-Z0-9]{8}", att_key) or win_path.anchor or ".." in win_path.parts:
                return None
            root = storage_dir.resolve() / att_key
            if root.resolve() != root:
                return None
            path = root.joinpath(*win_path.parts).resolve()
            if not path.is_relative_to(root):
                return None
        else:
            path = Path(name).resolve()
        if str(path).startswith(("\\\\", "//")) or path.suffix.lower() != ".pdf":
            return None
        return path if path.is_file() else None
    except (OSError, RuntimeError, ValueError):
        return None


def scan_zotero_library(zotero_data_dir: Path) -> tuple[list[str], list[LibraryPaper]]:
    """只读扫描 Zotero 7 本地数据目录，返回分类列表和 PDF 文献列表。"""
    db_path = zotero_data_dir / "zotero.sqlite"
    storage_dir = zotero_data_dir / "storage"
    if not db_path.is_file():
        raise FileNotFoundError(f"未找到 Zotero 数据库：{db_path}")

    with tempfile.TemporaryDirectory(prefix="zotero_ro_") as tmp:
        snapshot = _copy_sqlite_snapshot(db_path, Path(tmp))
        conn = sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            # 1. 读取全部非删除分类
            col_rows = conn.execute(
                """
                SELECT collectionID, collectionName
                FROM collections
                WHERE collectionID NOT IN (SELECT collectionID FROM deletedCollections)
                ORDER BY collectionName COLLATE NOCASE
                """
            ).fetchall()
            collection_map = {row["collectionID"]: row["collectionName"] for row in col_rows}

            # 2. 映射父条目 -> 所属分类列表
            item_cols: dict[int, list[str]] = {}
            for row in conn.execute("SELECT collectionID, itemID FROM collectionItems"):
                col_name = collection_map.get(row["collectionID"])
                if col_name:
                    item_cols.setdefault(row["itemID"], []).append(col_name)

            # 3. 查询所有未删除的 PDF 附件及父条目名称
            rows = conn.execute(
                """
                SELECT
                    att.itemID AS att_id,
                    att.parentItemID AS parent_id,
                    att.path AS att_path,
                    att_item.key AS att_key,
                    COALESCE(parent_title.value, att_title.value, att.path) AS display_title
                FROM itemAttachments att
                JOIN items att_item ON att_item.itemID = att.itemID
                LEFT JOIN deletedItems del_att ON del_att.itemID = att.itemID
                LEFT JOIN deletedItems del_parent ON del_parent.itemID = att.parentItemID
                LEFT JOIN itemData parent_td
                    ON parent_td.itemID = att.parentItemID
                    AND parent_td.fieldID = (SELECT fieldID FROM fields WHERE fieldName = 'title' LIMIT 1)
                LEFT JOIN itemDataValues parent_title ON parent_title.valueID = parent_td.valueID
                LEFT JOIN itemData att_td
                    ON att_td.itemID = att.itemID
                    AND att_td.fieldID = (SELECT fieldID FROM fields WHERE fieldName = 'title' LIMIT 1)
                LEFT JOIN itemDataValues att_title ON att_title.valueID = att_td.valueID
                WHERE del_att.itemID IS NULL
                  AND del_parent.itemID IS NULL
                  AND LOWER(COALESCE(att.contentType, '')) = 'application/pdf'
                  AND att.path IS NOT NULL
                """
            ).fetchall()
        finally:
            conn.close()

    papers: list[LibraryPaper] = []
    seen_paths: set[str] = set()
    for row in rows:
        raw_path = str(row["att_path"] or "")
        att_key = str(row["att_key"] or "")
        pdf_path = _resolve_attachment(storage_dir, att_key, raw_path)
        if pdf_path is None:
            continue
        # 跳过已翻译产出的双语/中文 PDF，避免重复入队
        lower_name = pdf_path.name.lower()
        if lower_name.endswith((".dual.pdf", ".mono.pdf", "-dual.pdf", "-mono.pdf")):
            continue

        norm_key = str(pdf_path).lower()
        if norm_key in seen_paths:
            continue
        seen_paths.add(norm_key)

        stat = pdf_path.stat()
        owner_id = row["parent_id"] if row["parent_id"] is not None else row["att_id"]
        cols = tuple(sorted(set(item_cols.get(owner_id, ["未分类"]))))
        papers.append(
            LibraryPaper(
                source="zotero",
                title=str(row["display_title"] or pdf_path.stem),
                pdf_path=pdf_path,
                collection=" / ".join(cols),
                collections=cols,
                modified_at=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                size_mb=round(stat.st_size / (1024 * 1024), 2),
                item_key=att_key,
            )
        )

    papers.sort(key=lambda item: item.modified_at, reverse=True)
    all_collections = sorted({name for name in collection_map.values()})
    return all_collections, papers


def scan_mendeley_directory(mendeley_dir: Path) -> list[LibraryPaper]:
    """递归只读扫描 Mendeley 本地 PDF 目录。"""
    if not mendeley_dir.is_dir():
        raise FileNotFoundError(f"Mendeley 目录不存在：{mendeley_dir}")

    papers: list[LibraryPaper] = []
    for pdf_path in mendeley_dir.rglob("*.pdf"):
        if not pdf_path.is_file():
            continue
        lower_name = pdf_path.name.lower()
        if lower_name.endswith((".dual.pdf", ".mono.pdf", "-dual.pdf", "-mono.pdf")):
            continue
        stat = pdf_path.stat()
        try:
            rel_parent = pdf_path.parent.relative_to(mendeley_dir)
            collection = str(rel_parent) if str(rel_parent) != "." else "根目录"
        except ValueError:
            collection = pdf_path.parent.name

        title = (
            extract_pdf_display_title(pdf_path)
            if _UUID_STEM_RE.match(pdf_path.stem)
            else pdf_path.stem
        )
        papers.append(
            LibraryPaper(
                source="mendeley",
                title=title,
                pdf_path=pdf_path,
                collection=collection,
                collections=(collection,),
                modified_at=datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                size_mb=round(stat.st_size / (1024 * 1024), 2),
            )
        )

    papers.sort(key=lambda item: item.modified_at, reverse=True)
    return papers
