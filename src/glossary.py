"""专业术语表（CSV）管理模块，严格兼容 babeldoc / pdf2zh-next 的 source,target,tgt_lng 格式。"""

from __future__ import annotations

import csv
import shutil
from dataclasses import dataclass
from pathlib import Path

from config import ASSETS_DIR, get_default_glossary_dir


CSV_HEADERS = ["source", "target", "tgt_lng"]
_LANG_NORMALIZE_MAP = {
    "zh": "zh-CN", "zh-cn": "zh-CN", "zh-hans": "zh-CN",
    "zh-tw": "zh-TW", "zh-hant": "zh-TW", "zh-hk": "zh-HK",
    "ja": "ja", "jp": "ja", "ja-jp": "ja",
    "ko": "ko-KR", "kr": "ko-KR", "ko-kr": "ko-KR",
    "en": "en",
}


def normalize_babeldoc_lang(code: str) -> str:
    raw = (code or "").strip().replace("_", "-")
    return _LANG_NORMALIZE_MAP.get(raw.lower(), raw or "zh-CN")


@dataclass
class GlossaryItem:
    """单条专业术语映射。"""

    source: str
    target: str
    tgt_lng: str = "zh"


def ensure_glossary_dir(glossary_dir: Path | None = None) -> Path:
    """确保术语表目录存在；若目录为空，自动生成一份示例术语表供编辑。"""
    glossary_dir = glossary_dir or get_default_glossary_dir()
    glossary_dir.mkdir(parents=True, exist_ok=True)
    if not any(glossary_dir.glob("*.csv")):
        starter = glossary_dir / "通用科研术语表.csv"
        template = ASSETS_DIR / "default_glossaries" / starter.name
        if template.is_file():
            try:
                with template.open("rb") as src, starter.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
            except FileExistsError:
                pass
            return glossary_dir
        save_glossary_csv(
            starter,
            [
                GlossaryItem("ablation study", "消融实验", "zh"),
                GlossaryItem("state-of-the-art", "现有最优", "zh"),
                GlossaryItem("ground truth", "真值", "zh"),
            ],
        )
    return glossary_dir


def list_glossary_files(glossary_dir: Path | None = None) -> list[Path]:
    """列出目录下所有 CSV 术语表文件。"""
    directory = ensure_glossary_dir(glossary_dir)
    root = directory.resolve()
    files = []
    for path in directory.glob("*.csv"):
        try:
            if not path.is_symlink() and path.resolve(strict=True).is_relative_to(root) and path.is_file():
                files.append(path)
        except (OSError, RuntimeError):
            continue
    return sorted(files, key=lambda p: p.name.lower())


def load_glossary_csv(csv_path: Path) -> list[GlossaryItem]:
    """读取 CSV 术语表，兼容有无表头以及 2 列/3 列写法。"""
    if not csv_path.is_file():
        return []

    items: list[GlossaryItem] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        first_row = True
        for row in reader:
            if not row or all(not cell.strip() for cell in row):
                continue
            source = row[0].strip() if len(row) >= 1 else ""
            target = row[1].strip() if len(row) >= 2 else ""
            tgt_lng = row[2].strip() if len(row) >= 3 else "zh"

            # 跳过标准表头行
            header = first_row and source.lower() in ("source", "src", "term", "英文", "原词")
            first_row = False
            if header and target.lower() in ("target", "tgt", "translation", "中文", "译文", "译名"):
                continue
            if source and target:
                items.append(GlossaryItem(source=source, target=target, tgt_lng=tgt_lng or "zh"))
    return items


def save_glossary_csv(csv_path: Path, items: list[GlossaryItem]) -> None:
    """将术语条目以 UTF-8 CSV 写入磁盘，供 pdf2zh-next --glossaries 直接读取。"""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    seen: set[tuple[str, str]] = set()
    cleaned: list[GlossaryItem] = []
    for item in items:
        src = item.source.strip()
        tgt = item.target.strip()
        lng = item.tgt_lng.strip() or "zh"
        if not src or not tgt:
            continue
        dedup_key = (src.lower(), lng.lower())
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        cleaned.append(GlossaryItem(source=src, target=tgt, tgt_lng=lng))

    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(CSV_HEADERS)
        for entry in cleaned:
            writer.writerow([entry.source, entry.target, entry.tgt_lng])
