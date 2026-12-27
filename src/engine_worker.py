"""直连 babeldoc 的流式翻译子进程入口（无需 pdf2zh-next / gradio，支持中英精简内置字体与按需下载）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import statistics
import sys
import tempfile
import threading
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, urlsplit

from glossary import load_glossary_csv, normalize_babeldoc_lang

EVENT_PREFIX = "@@PBT_EVENT@@"

# 随包内置的 12 套核心科研中英文字体（约 51 MB，剔除霞鹜文楷与 GoNotoKurrent 节省 ~53 MB）；日/韩/繁等其他语种按需自动下载
BUNDLED_CN_EN_FONTS: set[str] = {
    "SourceHanSerifCN-Bold.ttf",
    "SourceHanSerifCN-Regular.ttf",
    "SourceHanSansCN-Bold.ttf",
    "SourceHanSansCN-Regular.ttf",
    "NotoSans-Regular.ttf",
    "NotoSans-Bold.ttf",
    "NotoSans-Italic.ttf",
    "NotoSans-BoldItalic.ttf",
    "NotoSerif-Regular.ttf",
    "NotoSerif-Bold.ttf",
    "NotoSerif-Italic.ttf",
    "NotoSerif-BoldItalic.ttf",
}

_EMIT_LOCK = threading.Lock()


def _emit(payload: dict) -> None:
    line = EVENT_PREFIX + json.dumps(payload, ensure_ascii=True)
    with _EMIT_LOCK:
        print(line, flush=True)


def _trim_cn_en_font_families() -> None:
    """将中英文默认字体族收敛到 12 套内置科研中英字体，并将 fallback 重定向至内置字体，避免翻中英文时联网下载大字库。"""
    from babeldoc.assets import embedding_assets_metadata as meta

    fallback_map = (
        (meta.CN_FONT_FAMILY, ["SourceHanSansCN-Regular.ttf", "SourceHanSansCN-Bold.ttf"]),
        (meta.EN_FONT_FAMILY, ["NotoSans-Regular.ttf", "NotoSans-Bold.ttf"]),
    )
    for family, default_fallback in fallback_map:
        for group, font_list in family.items():
            filtered = [f for f in font_list if f in BUNDLED_CN_EN_FONTS]
            if filtered:
                family[group] = filtered
            elif group == "fallback":
                family[group] = list(default_fallback)


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="babeldoc 流式翻译子进程")
    p.add_argument("input_file", help="待翻译 PDF 路径")
    p.add_argument("--google", action="store_true")
    p.add_argument("--openai", action="store_true")
    p.add_argument("--openai-model", default="")
    p.add_argument("--openai-api-key", default="")
    p.add_argument("--openai-base-url", default="")
    p.add_argument("--api-protocol", default="openai", choices=["openai", "anthropic"])
    p.add_argument(
        "--reasoning-effort",
        default="default",
        choices=["default", "none", "low", "medium", "high"],
    )
    p.add_argument("--request-timeout", type=int, default=90)
    p.add_argument("--lang-in", default="en")
    p.add_argument("--lang-out", default="zh")
    p.add_argument("--output", required=True)
    p.add_argument("--qps", type=int, default=15)
    p.add_argument("--pages", default="")
    p.add_argument("--no-dual", action="store_true")
    p.add_argument("--no-mono", action="store_true")
    p.add_argument("--use-alternating-pages-dual", action="store_true")
    p.add_argument("--no-auto-extract-glossary", action="store_true")
    p.add_argument("--split-short-lines", action="store_true")
    p.add_argument("--disable-rich-text-translate", action="store_true")
    p.add_argument("--translate-references", action="store_true")
    p.add_argument("--glossary", action="append", default=[])
    p.add_argument("--glossaries", default="")  # 兼容旧版以逗号分隔的参数
    p.add_argument("--custom-system-prompt", default="")
    p.add_argument("--watermark-output-mode", default="no_watermark")
    return p


_PLACEHOLDER_TOKEN_RE = re.compile(r"\{\s*v\s*\d+\s*\}|</?style[^>]*>|</?b\d*>", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


class _EmptyOrTruncatedTranslationError(RuntimeError):
    """译文为空、被截断或批量 JSON 丢段时抛出，驱动重试或回退保底原文。"""


class _OutputTruncatedError(_EmptyOrTruncatedTranslationError):
    """模型输出触发 finish_reason=length 截断。"""


class _SplitBatchImmediately(RuntimeError):
    """超长批量请求直接触发引擎拆分为单段并行，避免浪费调用或卡死。"""


class _SkipReferenceKeepOriginal(RuntimeError):
    """命中参考文献块时主动跳过大模型调用，让引擎原样保留英文原文与排版。"""


class _FatalApiError(RuntimeError):
    """账户欠费、密钥无效、模型不存在或当日额度耗尽等致命接口异常，立即熔断整篇翻译。"""


def _classify_fatal_api_error(exc: Exception) -> str | None:
    """识别不可恢复的接口账号/计费/鉴权错误，返回明确中文提示；普通瞬时限流返回 None。"""
    status = getattr(exc, "status_code", None)
    raw_msg = str(exc or "")
    body = getattr(exc, "body", None)
    if body is not None:
        raw_msg = f"{raw_msg} {body}"
    resp = getattr(exc, "response", None)
    if resp is not None:
        try:
            resp_text = getattr(resp, "text", "")
            if resp_text:
                raw_msg = f"{raw_msg} {resp_text[:500]}"
        except Exception:
            pass
    low = raw_msg.lower()

    if (
        status == 401
        or "authenticationerror" in low
        or "invalid api key" in low
        or "incorrect api key" in low
        or "api key not valid" in low
        or "valid api key" in low
        or "api_key_invalid" in low
        or "api key expired" in low
        or "api_key_expired" in low
        or "unauthenticated" in low
    ):
        return "API Key 无效或已过期，已中止翻译，请检查“4. 模型接口与设置”中的密钥。"

    if status == 402 or any(
        k in low
        for k in (
            "insufficient balance",
            "insufficient_quota",
            "exceeded your current quota",
            "arrearage",
            "account is in arrears",
            "balance is insufficient",
            "balance not enough",
            "余额不足",
            "欠费",
        )
    ):
        return "API 账户余额不足或额度已耗尽，已中止翻译，请充值或切换其他模型方案。"

    if "billing" in low and any(k in low for k in ("not active", "hard limit", "disabled", "suspended")):
        return "API 结算账户受限或已达消费上限，已中止翻译，请检查账号账单或切换其他方案。"

    if status == 429 and any(
        k in low
        for k in (
            "requestsperday",
            "requests per day",
            "per_day",
            "daily limit",
            "day limit",
        )
    ):
        return "接口当日免费额度（RPD）已用尽，已中止翻译，请等待次日重置或切换其他模型方案。"

    if status == 404 or "model_not_found" in low or "does not exist" in low:
        return "所选模型不存在或当前接口不支持，已中止翻译，请点“自动检测模型”重新选择。"

    return None


_DOI_URL_RE = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/|doi\s*[:：]\s*)?\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", re.I
)
_YEAR_RE = re.compile(r"\b(?:19\d{2}|20[0-2]\d)\b")
_JOURNAL_VOL_PAGE_RE = re.compile(r"\b(?:19\d{2}|20[0-2]\d)\s*;\s*\d+(?:\s*\([^)]+\))?\s*:\s*\d+")
_AUTHOR_NAME_INITIAL_PART = (
    r"(?:[A-Z][A-Za-zÀ-ÿ'\-]{1,24}(?:,\s*[A-Z]\.|\s+[A-Z](?:[A-Z]|-[A-Z]){0,2}[,.])"
    r"|[A-Z]\.\s*(?:[A-Z]\.\s*)?[A-Z][A-Za-zÀ-ÿ'\-]{1,24}[,.])"
)
_REF_ENTRY_START_RE = re.compile(
    r"(?:^|[\s.;])(?:\[\d{1,3}\]|\{\s*v\s*\d+\s*\}|\d{1,3}\.)\s*" + _AUTHOR_NAME_INITIAL_PART
)
_REF_SINGLE_HEAD_RE = re.compile(
    r"^\s*(?:(?:\[\d{1,3}\]|\{\s*v\s*\d+\s*\}|\d{1,3}\.)\s*)?" + _AUTHOR_NAME_INITIAL_PART
)
_AUTHOR_YEAR_ENTRY_RE = re.compile(
    r"(?:^|\n|[.;]\s*)[A-Z][A-Za-zÀ-ÿ'\-]+,\s*[A-Z]\..{0,140}?\((?:19\d{2}|20[0-2]\d)[a-z]?\)"
)
_REF_SIGNAL_RE = re.compile(
    r"(?:https?://|doi\s*[:：]|\bpp?\.\s*\d|\bvol\.\s*\d|\bproc\.|\bproceedings\s+of\b|\btrans\.|\bint\.?\s*j\.?\b|"
    r"\bet\s+al\.|\bsae\s+technical\s+paper|\bifac\b|\bieee\b|\belsevier\b|\bspringer\b|\bpatent\b|\bcongress\b|"
    r"\bsymposium\b|\bcolloquium\b|\b(?:19\d{2}|20[0-2]\d)\s*;\s*\d+(?:\s*\([^)]+\))?\s*:\s*\d+)",
    re.IGNORECASE,
)
_BODY_PROSE_HEAD_RE = re.compile(
    r"^\s*(?:in\s+this|the\s+|this\s+|from\s+|as\s+|it\s+|we\s+|however|moreover|therefore|"
    r"fig\.|figure\s|table\s|section\s|eq\.|equation\s|abstract|keywords|introduction|conclusion|received\s+\d)",
    re.IGNORECASE,
)
_RUNNING_JOURNAL_YEAR_PAGES_RE = re.compile(
    r"^(?:[A-Za-zÀ-ÿ0-9&.,'/\-\s]{2,110})\b\d{1,4}\s*\((?:19\d{2}|20[0-2]\d)\)\s*"
    r"(?:\d+(?:\s*[-–—]\s*\d+)?|\{\s*v\s*\d+\s*\})\s*$"
)
_RUNNING_JOURNAL_VOL_ISSUE_RE = re.compile(
    r"^(?:\d{1,5}\s+)?[A-Z][A-Za-zÀ-ÿ&.,'/\-\s]{4,90}\b\d{1,4}\s*\(\d{1,3}(?:[-–—]\d{1,3})?\)(?:\s+\d{1,5})?\s*$"
)
_RUNNING_JOURNAL_VOL_PP_RE = re.compile(
    r"\bVol\.?\s*\d+\b.*(?:\b(?:Iss|No)\.?\s*\d+\b|\bpp?\.?\s*\d+)",
    re.IGNORECASE,
)
_RUNNING_AUTHOR_HEADER_RE = re.compile(
    r"^\s*(?=.*(?:\d|\b[A-Z]\.|\bet\s+al\.))(?:\d{1,5}\s+)?"
    r"(?:(?:[A-Z]\.\s*){0,3}[A-Z][A-Za-zÀ-ÿ'\-]{1,28}"
    r"(?:\s+et\s+al\.|\s+(?:and|&)\s+(?:[A-Z]\.\s*){0,3}[A-Z][A-Za-zÀ-ÿ'\-]{1,28}))"
    r"(?:\s+\d{1,5})?\s*$"
)
_REF_MULTI_AUTHOR_HEAD_RE = re.compile(
    r"^\s*(?:\[\d{1,3}\]|\{\s*v\s*\d+\s*\}|\d{1,3}\.)\s*"
    r"(?:[A-Z][A-Za-zÀ-ÿ'\-]+\s+[A-Z](?:[A-Z]|-[A-Z]){0,2},\s*){2,}"
)
_REF_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\.?\s+)?(?:references|bibliography|literature\s+cited|works\s+cited|参考文献)\s*[:：]?\s*$",
    re.IGNORECASE,
)
_POST_REF_SECTION_HEADING_RE = re.compile(
    r"^\s*(?:\d+(?:\.\d+)*\.?\s+)?(?:appendix(?:\s+[A-Z0-9]+)?|appendices|supplementary(?:\s+\w+){0,2}|"
    r"supporting\s+information|author\s+biograph(?:y|ies)|biographies|vitae|nomenclature|附录)\b",
    re.IGNORECASE,
)


def _normalize_ref_fingerprint(text: str) -> str:
    """去除占位符、断词连字符、空白、标点并折叠变音符，用于跨栏/断行参考文献精准指纹比对。"""
    if not text:
        return ""
    cleaned = _PLACEHOLDER_TOKEN_RE.sub("", text)
    cleaned = cleaned.replace("\u00ad", "").replace("\ufffd", "").replace("ß", "ss")
    decomposed = unicodedata.normalize("NFKD", cleaned)
    chars = [ch.lower() for ch in decomposed if ch.isalnum()]
    return "".join(chars)


def _normalize_running_header_template(text: str) -> str:
    """将页眉/页脚文本去掉页码数字并归一化，用于跨页重复页眉自动识别。"""
    if not text:
        return ""
    cleaned = _PLACEHOLDER_TOKEN_RE.sub("", text)
    cleaned = re.sub(r"\b\d{1,5}\b", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


class _PdfReferenceIndex:
    """基于 PyMuPDF 坐标感知预扫描的参考文献区指纹库与重复页眉模板集。"""

    def __init__(
        self, ref_blob: str = "", repeated_headers: set[str] | None = None, ref_lines: set[str] | None = None
    ) -> None:
        self.ref_blob = ref_blob
        self.ref_lines = ref_lines or set()
        self.repeated_headers: set[str] = repeated_headers or set()

    def matches_header(self, text: str) -> bool:
        if not self.repeated_headers:
            return False
        raw = (text or "").strip()
        if not raw or raw.count("\n") > 1:
            return False
        single_line = " ".join(raw.splitlines()).strip()
        if len(single_line) < 4 or len(single_line) > 180:
            return False
        tmpl = _normalize_running_header_template(single_line)
        return len(tmpl) >= 6 and tmpl in self.repeated_headers

    def matches_reference(self, text: str) -> bool:
        if not self.ref_blob:
            return False
        raw = (text or "").strip()
        # 保留 References / Bibliography 标题本身，让其正常译为「参考文献」
        if _REF_SECTION_HEADING_RE.match(raw):
            return False
        norm = _normalize_ref_fingerprint(raw)
        if len(norm) < 18:
            return False
        if len(norm) <= 45:
            if norm in self.ref_lines:
                return True
            has_signal = (
                re.match(r"^(?:\[\d+\]|\d+\.|\{\s*v\s*\d+\s*\})", raw)
                or _YEAR_RE.search(raw)
                or _REF_SINGLE_HEAD_RE.match(raw)
                or _REF_SIGNAL_RE.search(raw)
                or _DOI_URL_RE.search(raw)
            )
            return bool(has_signal and norm in self.ref_blob)

        if norm in self.ref_blob:
            return True
        win = 22
        step = max(14, (len(norm) - win) // 35)
        positions = list(range(0, len(norm) - win + 1, step))
        if positions[-1] != len(norm) - win:
            positions.append(len(norm) - win)
        # 允许占位符、断行带来的局部位移，但不把远隔或逆序的片段拼成一条引文。
        required = (65 * len(positions) + 99) // 100
        drift = max(12, min(120, len(norm) // 5))
        for i, start in enumerate(positions[:len(positions) - required + 1]):
            anchor = norm[start:start + win]
            first = self.ref_blob.find(anchor)
            while first >= 0:
                hits, prev = 1, first
                for pos in positions[i + 1:]:
                    expected = first + pos - start
                    loc = self.ref_blob.find(
                        norm[pos:pos + win], max(prev + 1, expected - drift), expected + drift + win
                    )
                    if loc >= 0:
                        prev = loc
                        hits += 1
                        if hits >= required:
                            return True
                first = self.ref_blob.find(anchor, first + 1)
        return False


_ACTIVE_REF_INDEX: _PdfReferenceIndex = _PdfReferenceIndex()


def _set_active_reference_index(index: _PdfReferenceIndex | None) -> None:
    global _ACTIVE_REF_INDEX
    _ACTIVE_REF_INDEX = index or _PdfReferenceIndex()


_TextBlock = tuple[float, float, float, float, str]


def _reading_order(blocks: list[_TextBlock], width: float) -> list[_TextBlock]:
    """每个通栏块结束一个分区。区内按左栏、右栏分别自上而下读取。"""
    ordered: list[_TextBlock] = []
    left: list[_TextBlock] = []
    right: list[_TextBlock] = []
    for block in sorted(blocks, key=lambda b: (b[1], b[0])):
        x0, _, x1, _, text = block
        wide = x0 < width * 0.35 and x1 > width * 0.65
        centered_heading = x0 < width / 2 < x1 and _REF_SECTION_HEADING_RE.match(text)
        if wide or centered_heading:
            ordered.extend(left)
            ordered.extend(right)
            left.clear()
            right.clear()
            ordered.append(block)
        elif (x0 + x1) / 2 < width / 2:
            left.append(block)
        else:
            right.append(block)
    return ordered + left + right


def _margin_template(block: _TextBlock, height: float) -> str:
    _, y0, _, y1, text = block
    if (y1 <= height * 0.085 or y0 >= height * 0.915) and len(text) <= 160 and text.count("\n") <= 1:
        if not any(_REF_SECTION_HEADING_RE.match(line.strip()) for line in text.splitlines()):
            return _normalize_running_header_template(text)
    return ""


def _build_pdf_reference_index(pdf_path: Path) -> _PdfReferenceIndex:
    """先确定跨页重复页眉，再按显示坐标与分栏阅读顺序收集参考文献。"""
    pages: list[tuple[float, float, list[_TextBlock]]] = []
    header_pages: dict[str, set[int]] = {}
    try:
        import pymupdf

        with pymupdf.open(str(pdf_path)) as doc:
            for pno, page in enumerate(doc):
                width, height = page.rect.width, page.rect.height
                blocks = []
                rotation = page.rotation_matrix
                for raw in page.get_text("blocks"):
                    if len(raw) < 7 or raw[6] != 0 or not raw[4].strip():
                        continue
                    rect = pymupdf.Rect(raw[:4]) * rotation
                    block = (rect.x0, rect.y0, rect.x1, rect.y1, raw[4].strip())
                    blocks.append(block)
                    template = _margin_template(block, height)
                    if len(template) >= 6:
                        header_pages.setdefault(template, set()).add(pno)
                pages.append((width, height, blocks))
    except Exception:
        logging.getLogger(__name__).warning("参考文献预扫描失败", exc_info=True)
        return _PdfReferenceIndex()

    repeated = {key for key, seen in header_pages.items() if len(seen) >= 2}
    chunks: list[str] = []
    ref_lines: set[str] = set()
    in_references = False
    for pno, (width, height, blocks) in enumerate(pages):
        if pno == 0 and len(pages) >= 4 and any(
            re.search(r"(?im)^\s*(?:table of contents|contents|目录)\s*$", block[4]) for block in blocks
        ):
            continue  # 仅跳过明确的目录页，长文档也可能从参考文献开始
        body = [block for block in blocks if _margin_template(block, height) not in repeated]
        for *_, text in _reading_order(body, width):
            lines = [line.strip() for line in text.splitlines() if line.strip()]
            if not in_references:
                heading = next((i for i, line in enumerate(lines[:3]) if _REF_SECTION_HEADING_RE.match(line)), None)
                if heading is None:
                    continue
                in_references = True
                lines = lines[heading + 1:]
            if not lines:
                continue
            if len(lines[0]) <= 60 and _POST_REF_SECTION_HEADING_RE.match(lines[0]):
                return _PdfReferenceIndex("".join(chunks), repeated, ref_lines)
            normalized = [_normalize_ref_fingerprint(line) for line in lines]
            chunk = "".join(normalized)
            chunks.append(chunk)
            ref_lines.update(normalized)
            ref_lines.add(chunk)
    return _PdfReferenceIndex("".join(chunks), repeated, ref_lines)


def _looks_like_running_header(text: str) -> bool:
    """高置信度识别英文期刊页眉/页脚（含重复页眉模板、Roiser et al. 335、336 International J of Engine Research 25(2) 等）。"""
    raw = (text or "").strip()
    if not raw or raw.count("\n") > 1:
        return False
    single_line = " ".join(raw.splitlines()).strip()
    if len(single_line) < 6 or len(single_line) > 180:
        return False
    if _BODY_PROSE_HEAD_RE.match(single_line):
        return False
    if _ACTIVE_REF_INDEX.matches_header(single_line):
        return True
    if _RUNNING_AUTHOR_HEADER_RE.match(single_line):
        return True
    if _RUNNING_JOURNAL_YEAR_PAGES_RE.match(single_line):
        return True
    if _RUNNING_JOURNAL_VOL_ISSUE_RE.match(single_line) and len(single_line) <= 140:
        return True
    if _RUNNING_JOURNAL_VOL_PP_RE.search(single_line) and len(single_line) <= 150:
        return True
    return False


def _looks_like_reference_block(text: str) -> bool:
    """高置信度识别英文参考文献或期刊页眉/页脚（优先匹配 PDF 坐标预扫描指纹库，再走规则兜底）。"""
    raw = (text or "").strip()
    if _looks_like_running_header(raw):
        return True
    if _ACTIVE_REF_INDEX.matches_reference(raw):
        return True
    # 首页收稿/修订/录用日期栏（常附带文章自身 DOI）属于论文元信息，不算参考文献
    low = raw.lower()
    if "received" in low and ("accepted" in low or "revised" in low):
        return False

    unique_dois = {doi.casefold().rstrip(".,;:)") for doi in _DOI_URL_RE.findall(raw)}
    if len(unique_dois) >= 2:
        return True
    if len(raw) < 35:
        return False

    # 整栏合并的无 DOI 期刊参考文献（如 Fuel / Combust Flame 的 YEAR;VOL:PAGES 格式）
    jvp_hits = len(_JOURNAL_VOL_PAGE_RE.findall(raw))
    if jvp_hits >= 2:
        return True

    entry_hits = len(_REF_ENTRY_START_RE.findall(raw))
    year_hits = len(_YEAR_RE.findall(raw))
    signal_hits = len(_REF_SIGNAL_RE.findall(raw))

    # 多条合并参考文献块（支持 [1]、{v1} 与 1. 数字点号格式的 Elsevier / SAGE / Springer / IEEE 引文）
    if entry_hits >= 2 and (year_hits >= 2 or signal_hits >= 2 or jvp_hits >= 1):
        return True

    # 无编号作者-年份制参考文献列表（如 APA / Springer 整栏合并）
    if len(_AUTHOR_YEAR_ENTRY_RE.findall(raw)) >= 2:
        return True

    if _BODY_PROSE_HEAD_RE.match(raw):
        return False

    # 被拆成单行的多作者编号引文开头（如 [1] Yang B, Wei X, Xi C, ... 或 1. Klell M, ...）
    if len(raw) <= 300 and _REF_MULTI_AUTHOR_HEAD_RE.match(raw):
        return True

    # 含编号引文起始 + 年份/期刊卷页/DOI 特征（覆盖跨块拆分的参考文献）
    if entry_hits >= 1 and (
        unique_dois
        or jvp_hits >= 1
        or "doi.org/" in low
        or "partnerid=" in low
        or (year_hits >= 1 and signal_hits >= 1 and len(raw) <= 1200)
        or (year_hits >= 1 and len(raw) <= 700)
    ):
        return True

    # 明显的期刊卷期页码格式（如 2022;307:121553 或 2007;32(15):3545–54）
    if jvp_hits >= 1 and len(raw) <= 900:
        return True

    # 单条参考文献（以 作者姓 + 缩写名 开头，含出版年份和明显期刊/会议/DOI/页码特征）
    if len(raw) <= 1000 and _REF_SINGLE_HEAD_RE.match(raw) and year_hits >= 1 and signal_hits >= 1:
        return True

    return False


def _enforce_skip_references(text: str, *, is_llm_prompt: bool) -> None:
    """在查缓存和调用模型之前拦截参考文献块，避免旧缓存复活已翻过的参考文献。"""
    if not text:
        return
    if is_llm_prompt:
        batch_inputs = _extract_batch_input_items(text)
        if batch_inputs is not None:
            non_empty = [(k, v) for k, v in batch_inputs.items() if v.strip()]
            if non_empty:
                ref_flags = [_looks_like_reference_block(v) for _, v in non_empty]
                if all(ref_flags):
                    raise _SkipReferenceKeepOriginal("skip references batch")
                if any(ref_flags) and len(non_empty) > 1:
                    raise _SplitBatchImmediately("mixed batch contains references")
            return
        single_parts = _split_single_prompt(text)
        if single_parts is not None and _looks_like_reference_block(single_parts[1]):
            raise _SkipReferenceKeepOriginal("skip reference paragraph")
        return
    if _looks_like_reference_block(text):
        raise _SkipReferenceKeepOriginal("skip reference paragraph")


def _avoid_placeholder_cut(text: str, split_at: int) -> int:
    """确保切分点不落在 {v12} 或 <style ...> 占位符中间。"""
    if split_at <= 0 or split_at >= len(text):
        return split_at
    for m in _PLACEHOLDER_TOKEN_RE.finditer(text):
        if m.start() < split_at < m.end():
            return m.start() if m.start() > 0 else m.end()
        if m.start() >= split_at:
            break
    return split_at


def _split_text_chunks(text: str, max_chars: int = 3800) -> list[str]:
    """按换行或句界切分超长文本，并避开公式/样式占位符。"""
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_chars:
        window = remaining[:max_chars]
        split_at = window.rfind("\n")
        if split_at < max_chars // 2:
            for sep in (". ", "。", "; ", "；", ", "):
                pos = window.rfind(sep)
                if pos >= max_chars // 2:
                    split_at = pos + len(sep)
                    break
        if split_at <= 0:
            split_at = max_chars
        split_at = _avoid_placeholder_cut(remaining, split_at)
        if split_at <= 0:
            split_at = min(len(remaining), max_chars)
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
    if remaining:
        chunks.append(remaining)
    return chunks


def _split_single_prompt(prompt: str) -> tuple[str, str] | None:
    """拆分 babeldoc 单段 LLM 提示词，返回 (前缀含标记与换行, 正文)。"""
    if "## Here is the input:" in prompt:
        return None
    marker = "Now translate the following text:"
    idx = prompt.rfind(marker)
    if idx < 0:
        return None
    body_start = idx + len(marker)
    body = prompt[body_start:]
    leading_ws = len(body) - len(body.lstrip("\r\n"))
    prefix = prompt[: body_start + leading_ws]
    src_body = body[leading_ws:]
    if not src_body.strip():
        return None
    return prefix, src_body


def _extract_batch_input_items(prompt: str) -> dict[int, str] | None:
    """识别 babeldoc 多段落 JSON 批量提示词，返回 {id: input_text}。"""
    marker = "## Here is the input:"
    idx = prompt.rfind(marker)
    if idx < 0:
        return None
    tail = prompt[idx + len(marker) :].strip()
    start = tail.find("[")
    end = tail.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        items = json.loads(tail[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(items, list) or not items:
        return None
    mapping: dict[int, str] = {}
    for item in items:
        if not isinstance(item, dict) or "id" not in item or "input" not in item:
            return None
        mapping[int(item["id"])] = str(item.get("input") or "")
    return mapping


def _validate_llm_translation_output(
    prompt: str,
    raw_output: str | None,
    finish_reason: str | None = None,
) -> str:
    """校验 LLM 译文，防止空串、max_tokens 截断或批量 JSON 空条目抹白页面。"""
    text = (raw_output or "").strip()
    if not text:
        raise _EmptyOrTruncatedTranslationError("模型返回空译文")
    if finish_reason == "length":
        raise _OutputTruncatedError("模型输出达到 max_tokens 上限被截断")

    batch_inputs = _extract_batch_input_items(prompt)
    if batch_inputs is not None:
        m_fence = _CODE_FENCE_RE.match(text)
        candidate = m_fence.group(1).strip() if m_fence else text
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError as exc:
            raise _EmptyOrTruncatedTranslationError(f"批量译文 JSON 格式不完整: {exc}") from exc
        if not isinstance(parsed, list):
            raise _EmptyOrTruncatedTranslationError("批量译文非 JSON 数组")
        out_map: dict[int, str] = {}
        for item in parsed:
            if isinstance(item, dict) and "id" in item:
                val = item.get("output")
                out_map[int(item["id"])] = val if isinstance(val, str) else ""
        for item_id, src_text in batch_inputs.items():
            if not src_text.strip():
                continue
            out_text = out_map.get(item_id, "")
            if not out_text.strip():
                raise _EmptyOrTruncatedTranslationError(f"批量译文第 {item_id} 段为空")
        return candidate

    # 单段提示词：如果原段有充足可读正文，但译文去掉占位符后全空，判为异常
    single_marker = "Now translate the following text:"
    s_idx = prompt.rfind(single_marker)
    if s_idx >= 0:
        src_body = prompt[s_idx + len(single_marker) :].strip()
        src_clean = _PLACEHOLDER_TOKEN_RE.sub("", src_body)
        out_clean = _PLACEHOLDER_TOKEN_RE.sub("", text)
        if sum(1 for ch in src_clean if ch.isalnum()) >= 40 and not any(ch.isalnum() for ch in out_clean):
            raise _EmptyOrTruncatedTranslationError("单段译文丢失全部正文内容")

    return text


_ANTHROPIC_API_VERSION = "2023-06-01"


def _build_openai_reasoning_extra_body(base_url: str, effort: str) -> dict:
    """按服务商规范构建 OpenAI 兼容思考强度扩展参数（400 不支持时由调用方自动降级）。"""
    norm = (effort or "default").strip().lower()
    if norm not in ("none", "low", "medium", "high"):
        return {}
    low_url = (base_url or "").strip().lower()
    if norm == "none":
        if "dashscope.aliyuncs.com" in low_url:
            return {"enable_thinking": False}
        if any(h in low_url for h in ("deepseek.com", "bigmodel.cn", "volces.com")):
            return {"thinking": {"type": "disabled"}}
        return {"reasoning_effort": "none"}

    extra: dict = {"reasoning_effort": norm}
    if "dashscope.aliyuncs.com" in low_url:
        extra["enable_thinking"] = True
    elif any(h in low_url for h in ("deepseek.com", "bigmodel.cn", "volces.com")):
        extra["thinking"] = {"type": "enabled"}
    return extra


def _apply_anthropic_reasoning_payload(payload: dict, effort: str) -> list[str]:
    """按 Anthropic Messages API 规范注入 adaptive thinking 与 output_config.effort。"""
    norm = (effort or "default").strip().lower()
    if norm not in ("none", "low", "medium", "high"):
        return []
    if norm == "none":
        payload["thinking"] = {"type": "disabled"}
        return ["thinking"]
    payload["thinking"] = {"type": "adaptive"}
    payload["output_config"] = {"effort": norm}
    payload["max_tokens"] = max(int(payload.get("max_tokens") or 0), 4096)
    payload.pop("temperature", None)
    return ["thinking", "output_config"]


class _RetryableApiError(RuntimeError):
    """非致命可重试异常（网络波动、超时、服务端 5xx、非法响应结构）。"""


class _RetryableRateLimitError(RuntimeError):
    """统一限流重试异常（保留 Retry-After 秒数）。"""

    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = max(0.0, float(retry_after or 0.0))


def _sanitize_secret(text: str, api_key: str = "") -> str:
    cleaned = str(text or "")
    if api_key and len(api_key.strip()) >= 6:
        cleaned = cleaned.replace(api_key.strip(), "***")
    cleaned = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***", cleaned)
    cleaned = re.sub(r"(?i)(x-api-key['\"\s:=]+)[A-Za-z0-9._\-]{8,}", r"\1***", cleaned)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_\-]{12,}\b", "sk-***", cleaned)
    return cleaned


def _is_reasoning_param_rejected(err_text: str, injected_keys: tuple[str, ...] | list[str] = ()) -> bool:
    """仅当 400 报错明确指向实际注入的思考参数时触发降级，防止无关 400 误判。"""
    low = (err_text or "").lower()
    target_keys = tuple(k.lower() for k in injected_keys) if injected_keys else (
        "reasoning_effort",
        "thinking",
        "enable_thinking",
        "output_config",
    )
    if not any(k in low for k in target_keys):
        return False
    return any(
        tok in low
        for tok in (
            "unrecognized",
            "unknown",
            "unsupported",
            "not permitted",
            "extra inputs",
            "invalid",
            "not supported",
            "unexpected",
            "forbidden",
        )
    )


def _build_anthropic_messages_endpoint(base_url: str) -> str:
    clean = (base_url or "https://api.anthropic.com/v1").strip().rstrip("/")
    if clean.endswith("/messages"):
        return clean
    if clean.endswith("/v1"):
        return f"{clean}/messages"
    return f"{clean}/v1/messages"


def _cache_endpoint(base_url: str, api_key: str) -> str:
    """区分不同部署，忽略 URL 中的身份凭据、查询串与片段。"""
    parts = urlsplit(base_url.strip())
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = parts.port
    if port and (parts.scheme, port) not in {("https", 443), ("http", 80)}:
        host = f"{host}:{port}"
    path = parts.path.rstrip("/")
    if api_key:
        path = path.replace(api_key, "***").replace(quote(api_key, safe=""), "***")
    return f"{parts.scheme.lower()}://{host}{path}"


def create_safe_openai_translator(
    lang_in: str,
    lang_out: str,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    ignore_cache: bool = False,
    skip_references: bool = False,
    qps: int = 15,
    api_protocol: str = "openai",
    reasoning_effort: str = "default",
    request_timeout: int = 90,
):
    """带两层自动拆分、可调超时、思考强度自适应、Anthropic 原生协议与熔断拦截的翻译器。"""
    from types import SimpleNamespace

    import httpx
    import openai
    from babeldoc.babeldoc_exception.BabelDOCException import ContentFilterError
    from babeldoc.translator.translator import (
        OpenAITranslator,
        _translate_rate_limiter,
    )

    model_low = (model or "").lower()
    base_low = (base_url or "").lower()
    use_anthropic = (api_protocol or "").strip().lower() == "anthropic" or "anthropic.com" in base_low
    norm_effort = (reasoning_effort or "default").strip().lower()
    eff_timeout = max(10.0, min(300.0, float(request_timeout or 90)))
    is_deepseek = "deepseek" in model_low
    is_gemini_endpoint = "generativelanguage.googleapis.com" in base_low
    is_large_output_model = is_deepseek or is_gemini_endpoint or ("gemini" in model_low) or use_anthropic
    llm_max_tokens = 8192 if is_large_output_model else 4096
    batch_char_limit = 5000 if is_large_output_model else 3500
    single_chunk_limit = 4000 if is_large_output_model else 2600
    # Gemini 免费层常见 15 RPM（0.25 QPS）：当并发设为 1 时自动平滑限速到约 14 RPM，避免刷 429
    min_request_interval = 4.3 if (is_gemini_endpoint and qps <= 1) else 0.0

    class SafeOpenAITranslator(OpenAITranslator):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._pace_lock = threading.Lock()
            self._next_allowed_time = 0.0
            self._min_request_interval = min_request_interval
            self._llm_max_tokens = llm_max_tokens
            self._batch_char_limit = batch_char_limit
            self._fatal_lock = threading.Lock()
            self._fatal_error: str | None = None
            self._fatal_callback = None
            self._use_anthropic = use_anthropic
            self._base_url_str = base_url or ""
            self._api_key_str = api_key or ""
            self._reasoning_effort = norm_effort
            self._reasoning_disabled = norm_effort == "default"
            endpoint = _cache_endpoint(str(self.client.base_url), self._api_key_str)
            for key, value in (
                ("base_url", endpoint),
                ("api_protocol", "anthropic" if use_anthropic else "openai"),
                ("reasoning_effort", norm_effort),
            ):
                try:
                    self.add_cache_impact_parameters(key, value)
                except Exception as exc:
                    logging.getLogger(__name__).warning("注册缓存参数 %s 失败 (%s)", key, type(exc).__name__)
            if min_request_interval > 0:
                _emit(
                    {
                        "type": "info",
                        "message": f"[提示] Gemini 免费低并发模式已启用平滑限速（约每 {min_request_interval:.1f} 秒 1 次，避免触发 15 RPM 限流）...",
                    }
                )
            self._http_client = httpx.Client(
                limits=httpx.Limits(
                    max_connections=64,
                    max_keepalive_connections=12,
                    keepalive_expiry=5.0,
                ),
                timeout=httpx.Timeout(connect=15.0, read=eff_timeout, write=30.0, pool=30.0),
            )
            # 替换 babeldoc 默认的 600s 超时客户端与隐藏重试，防止高并发末尾假死
            self.client = openai.OpenAI(
                base_url=base_url,
                api_key=api_key,
                max_retries=0,
                http_client=self._http_client,
            )

        def _wait_for_pacing(self) -> None:
            if self._min_request_interval <= 0:
                return
            with self._pace_lock:
                now = time.monotonic()
                wait = self._next_allowed_time - now
                if wait > 0:
                    time.sleep(wait)
                    now = time.monotonic()
                self._next_allowed_time = now + self._min_request_interval

        def set_fatal_callback(self, callback) -> None:
            self._fatal_callback = callback

        def _trip_fatal_error(self, message: str) -> None:
            cb = None
            with self._fatal_lock:
                if self._fatal_error is None:
                    self._fatal_error = message
                    cb = self._fatal_callback
            if cb is not None:
                try:
                    cb(message)
                except Exception:
                    pass

        def _cooldown_pacer(self, delay_sec: float) -> None:
            if delay_sec <= 0:
                return
            with self._pace_lock:
                target = time.monotonic() + delay_sec
                if target > self._next_allowed_time:
                    self._next_allowed_time = target

        def translate(self, text, ignore_cache=False, rate_limit_params: dict | None = None):
            self.translate_call_count += 1
            if skip_references and isinstance(text, str):
                _enforce_skip_references(text, is_llm_prompt=False)
            if not (self.ignore_cache or ignore_cache):
                try:
                    cached = self.cache.get(text)
                    if isinstance(cached, str) and cached.strip():
                        self.translate_cache_call_count += 1
                        return cached
                except Exception:
                    pass
            _translate_rate_limiter.wait()
            translation = self.do_translate(text, rate_limit_params)
            if isinstance(translation, str) and translation.strip() and not (
                self.ignore_cache or ignore_cache
            ):
                try:
                    self.cache.set(text, translation)
                except Exception:
                    pass
            return translation

        def llm_translate(self, text, ignore_cache=False, rate_limit_params: dict | None = None):
            self.translate_call_count += 1
            if skip_references and isinstance(text, str):
                _enforce_skip_references(text, is_llm_prompt=True)
            if not (self.ignore_cache or ignore_cache):
                try:
                    cached = self.cache.get(text)
                    if isinstance(cached, str) and cached.strip():
                        try:
                            validated = _validate_llm_translation_output(text, cached)
                            self.translate_cache_call_count += 1
                            return validated
                        except _EmptyOrTruncatedTranslationError:
                            pass
                except Exception:
                    pass
            _translate_rate_limiter.wait()
            translation = self.do_llm_translate(text, rate_limit_params)
            if isinstance(translation, str) and translation.strip() and not (
                self.ignore_cache or ignore_cache
            ):
                try:
                    self.cache.set(text, translation)
                except Exception:
                    pass
            return translation

        def _call_anthropic_messages(
            self,
            messages: list[dict],
            *,
            max_tokens: int | None = None,
        ):
            """原生调用 Anthropic /v1/messages，严格遵守 Claude 5.5 参数规范并接入统一重试与熔断。"""
            endpoint = _build_anthropic_messages_endpoint(self._base_url_str)
            system_parts: list[str] = []
            anth_messages: list[dict] = []
            for m in messages:
                role = str(m.get("role") or "user")
                content = str(m.get("content") or "")
                if role == "system":
                    if content.strip():
                        system_parts.append(content)
                else:
                    anth_messages.append(
                        {"role": role if role in ("user", "assistant") else "user", "content": content}
                    )
            if not anth_messages:
                anth_messages.append({"role": "user", "content": ""})

            base_payload: dict = {
                "model": self.model,
                "max_tokens": int(max_tokens or self._llm_max_tokens or 4096),
                "messages": anth_messages,
            }
            if system_parts:
                base_payload["system"] = "\n\n".join(system_parts)
            # Claude 5.5 拒绝 temperature/top_p/top_k，原生 Anthropic 请求无条件剔除采样参数
            for forbidden_key in ("temperature", "top_p", "top_k"):
                base_payload.pop(forbidden_key, None)

            headers = {
                "x-api-key": self._api_key_str,
                "anthropic-version": _ANTHROPIC_API_VERSION,
                "Content-Type": "application/json",
            }

            try_reasoning = not self._reasoning_disabled
            resp: httpx.Response | None = None
            for attempt in range(2):
                payload = dict(base_payload)
                added_keys: list[str] = []
                if try_reasoning:
                    added_keys = _apply_anthropic_reasoning_payload(payload, self._reasoning_effort)
                    for forbidden_key in ("temperature", "top_p", "top_k"):
                        payload.pop(forbidden_key, None)

                self._wait_for_pacing()
                if self._fatal_error:
                    raise _FatalApiError(self._fatal_error)
                try:
                    resp = self._http_client.post(endpoint, headers=headers, json=payload)
                except httpx.TimeoutException as exc:
                    raise _RetryableApiError("请求超时") from exc
                except httpx.TransportError as exc:
                    raise _RetryableApiError("连接波动") from exc

                if (
                    resp.status_code == 400
                    and attempt == 0
                    and added_keys
                    and _is_reasoning_param_rejected(resp.text, added_keys)
                ):
                    try_reasoning = False
                    continue

                if resp.status_code == 200:
                    if attempt == 1 and not try_reasoning:
                        # 仅在降级请求确认成功后才缓存禁用状态
                        self._reasoning_disabled = True
                    break

                safe_body = _sanitize_secret(resp.text[:400], self._api_key_str)
                fake_err = SimpleNamespace(status_code=resp.status_code, message=safe_body)
                fatal_msg = _classify_fatal_api_error(fake_err)
                if fatal_msg:
                    self._trip_fatal_error(fatal_msg)
                    raise _FatalApiError(fatal_msg)
                if resp.status_code == 429:
                    ra_val = 0.0
                    ra_hdr = resp.headers.get("retry-after") or resp.headers.get("Retry-After")
                    if ra_hdr:
                        try:
                            ra_val = float(ra_hdr)
                        except ValueError:
                            ra_val = 0.0
                    raise _RetryableRateLimitError(f"Anthropic HTTP 429: {safe_body[:160]}", retry_after=ra_val)
                if resp.status_code >= 500:
                    raise _RetryableApiError(f"服务端异常 HTTP {resp.status_code}")
                raise RuntimeError(f"Anthropic HTTP {resp.status_code}: {safe_body[:240]}")

            assert resp is not None
            try:
                data = resp.json()
            except ValueError as exc:
                raise _RetryableApiError("接口返回非 JSON 内容") from exc
            if not isinstance(data, dict):
                raise _RetryableApiError("接口返回结构异常")

            stop_reason = str(data.get("stop_reason") or "").strip().lower()
            if stop_reason == "refusal":
                raise ContentFilterError("Anthropic 模型因内容安全策略拒绝翻译该段")

            text_out = "".join(
                str(b.get("text") or "")
                for b in (data.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "text"
            )
            finish_reason = (
                "length" if stop_reason in ("max_tokens", "model_context_window_exceeded") else "stop"
            )
            usage_raw = data.get("usage") if isinstance(data.get("usage"), dict) else {}
            in_tok = int(usage_raw.get("input_tokens") or 0)
            out_tok = int(usage_raw.get("output_tokens") or 0)
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=text_out),
                        finish_reason=finish_reason,
                    )
                ],
                usage=SimpleNamespace(
                    prompt_tokens=in_tok,
                    completion_tokens=out_tok,
                    total_tokens=in_tok + out_tok,
                ),
            )

        def _call_chat_completion(
            self,
            messages: list[dict],
            *,
            max_tokens: int | None = None,
            rate_limit_params: dict | None = None,
        ):
            if self._fatal_error:
                raise _FatalApiError(self._fatal_error)
            if self._use_anthropic:
                response = self._call_anthropic_messages(messages, max_tokens=max_tokens)
                self.update_token_count(response)
                return response

            options = {}
            if self.send_temperature:
                options.update(self.options)
            if max_tokens is not None:
                options["max_tokens"] = max_tokens
            if (
                self.enable_json_mode_if_requested
                and rate_limit_params
                and rate_limit_params.get("request_json_mode", False)
            ):
                options["response_format"] = {"type": "json_object"}

            extra_headers = {}
            if self.send_dashscope_header:
                extra_headers["X-DashScope-DataInspection"] = (
                    '{"input": "disable", "output": "disable"}'
                )

            base_extra_body: dict | None = dict(self.extra_body) if isinstance(self.extra_body, dict) else None
            try_reasoning = not self._reasoning_disabled

            for attempt in range(2):
                reasoning_extra = (
                    _build_openai_reasoning_extra_body(self._base_url_str, self._reasoning_effort)
                    if try_reasoning
                    else {}
                )
                merged_extra_body = (
                    {**(base_extra_body or {}), **reasoning_extra}
                    if reasoning_extra
                    else base_extra_body
                )
                try:
                    self._wait_for_pacing()
                    if self._fatal_error:
                        raise _FatalApiError(self._fatal_error)
                    response = self.client.chat.completions.create(
                        model=self.model,
                        **options,
                        messages=messages,
                        extra_headers=extra_headers or None,
                        extra_body=merged_extra_body,
                    )
                    if attempt == 1 and not try_reasoning:
                        # 仅在降级重试成功后才缓存禁用状态
                        self._reasoning_disabled = True
                    self.update_token_count(response)
                    return response
                except openai.BadRequestError as e:
                    if (
                        attempt == 0
                        and reasoning_extra
                        and _is_reasoning_param_rejected(str(e), list(reasoning_extra.keys()))
                    ):
                        try_reasoning = False
                        continue
                    fatal_msg = _classify_fatal_api_error(e)
                    if fatal_msg:
                        self._trip_fatal_error(fatal_msg)
                        raise _FatalApiError(fatal_msg) from e
                    if (
                        "系统检测到输入或生成内容可能包含不安全或敏感内容，请您避免输入易产生敏感内容的提示语，感谢您的配合。"
                        in e.message
                    ):
                        raise ContentFilterError(e.message) from e
                    raise
                except openai.APIStatusError as e:
                    fatal_msg = _classify_fatal_api_error(e)
                    if fatal_msg:
                        self._trip_fatal_error(fatal_msg)
                        raise _FatalApiError(fatal_msg) from e
                    raise

        def _invoke_with_retry(
            self,
            call_fn,
            *,
            max_non_rate_attempts: int,
            label: str,
            fast_fail_on_truncate: bool = False,
        ) -> str:
            non_rate_tries = 0
            rate_tries = 0
            while True:
                try:
                    return call_fn()
                except (openai.RateLimitError, _RetryableRateLimitError) as exc:
                    rate_tries += 1
                    if rate_tries >= 6:
                        raise
                    retry_after = float(getattr(exc, "retry_after", 0.0) or 0.0)
                    resp_obj = getattr(exc, "response", None)
                    if retry_after <= 0 and resp_obj is not None:
                        ra_hdr = resp_obj.headers.get("retry-after") or resp_obj.headers.get("Retry-After")
                        if ra_hdr:
                            try:
                                retry_after = float(ra_hdr)
                            except ValueError:
                                retry_after = 0.0
                    if is_gemini_endpoint:
                        default_wait = float((5, 10, 15, 25, 35)[min(rate_tries - 1, 4)])
                        wait_sec = max(default_wait, min(60.0, retry_after))
                    else:
                        wait_sec = max(min(15.0, float(2 ** (rate_tries - 1))), min(30.0, retry_after))
                    self._cooldown_pacer(wait_sec)
                    _emit({"type": "info", "message": f"[提示] {label}触发接口限流，{wait_sec:.0f}s 后重试（{rate_tries}/5）..."})
                    time.sleep(wait_sec)
                except _OutputTruncatedError:
                    if fast_fail_on_truncate:
                        raise
                    non_rate_tries += 1
                    if non_rate_tries >= max_non_rate_attempts:
                        raise
                    time.sleep(1.0)
                except (
                    openai.APITimeoutError,
                    openai.APIConnectionError,
                    openai.InternalServerError,
                    _RetryableApiError,
                    _EmptyOrTruncatedTranslationError,
                ) as exc:
                    non_rate_tries += 1
                    if non_rate_tries >= max_non_rate_attempts:
                        raise
                    if isinstance(exc, openai.APITimeoutError):
                        reason = "请求超时"
                    elif isinstance(exc, openai.APIConnectionError):
                        reason = "连接波动"
                    else:
                        reason = str(exc)[:40]
                    wait_sec = min(4.0, float(non_rate_tries))
                    _emit(
                        {
                            "type": "info",
                            "message": f"[提示] {label}{reason}，{wait_sec:.0f}s 后第 {non_rate_tries + 1} 次尝试...",
                        }
                    )
                    time.sleep(wait_sec)

        def do_translate(self, text, rate_limit_params: dict | None = None) -> str:
            if skip_references and isinstance(text, str):
                _enforce_skip_references(text, is_llm_prompt=False)

            def _once() -> str:
                response = self._call_chat_completion(
                    self.prompt(text),
                    max_tokens=llm_max_tokens,
                    rate_limit_params=rate_limit_params,
                )
                choice = response.choices[0]
                if getattr(choice, "finish_reason", None) == "length":
                    raise _OutputTruncatedError("普通翻译模式输出长度截断")
                content = (choice.message.content or "").strip()
                if (text or "").strip() and not content:
                    raise _EmptyOrTruncatedTranslationError("普通翻译模式返回空译文")
                return content

            return self._invoke_with_retry(_once, max_non_rate_attempts=3, label="普通翻译")

        def _translate_single_chunked(
            self,
            prefix: str,
            src_body: str,
            chunk_limit: int,
            rate_limit_params: dict | None = None,
        ) -> str:
            chunks = _split_text_chunks(src_body, max_chars=chunk_limit)
            _emit(
                {
                    "type": "info",
                    "message": f"[提示] 检测到超长单段（{len(src_body)} 字），自动切分为 {len(chunks)} 块逐块翻译...",
                }
            )
            results: list[str] = []
            for idx, chunk in enumerate(chunks, 1):
                if not chunk.strip():
                    results.append(chunk)
                    continue
                chunk_prompt = prefix + chunk

                def _once_chunk() -> str:
                    response = self._call_chat_completion(
                        [{"role": "user", "content": chunk_prompt}],
                        max_tokens=llm_max_tokens,
                        rate_limit_params=rate_limit_params,
                    )
                    choice = response.choices[0]
                    return _validate_llm_translation_output(
                        chunk_prompt,
                        choice.message.content,
                        finish_reason=getattr(choice, "finish_reason", None),
                    )

                out = self._invoke_with_retry(
                    _once_chunk,
                    max_non_rate_attempts=3,
                    label=f"长段第 {idx}/{len(chunks)} 块",
                )
                results.append(out)
            joined = "\n".join(p.strip() for p in results if p.strip()).strip()
            if not joined:
                raise _EmptyOrTruncatedTranslationError("切块翻译合并后为空")
            return joined

        def do_llm_translate(self, text, rate_limit_params: dict | None = None):
            if text is None:
                return None

            # 1. 多段 JSON 批量：优先跳过纯参考文献批，超长批次直接拆单段并行
            batch_inputs = _extract_batch_input_items(text)
            if batch_inputs is not None:
                if skip_references:
                    non_empty = [(k, v) for k, v in batch_inputs.items() if v.strip()]
                    if non_empty:
                        ref_flags = [_looks_like_reference_block(v) for _, v in non_empty]
                        if all(ref_flags):
                            raise _SkipReferenceKeepOriginal("skip references batch")
                        if any(ref_flags) and len(non_empty) > 1:
                            raise _SplitBatchImmediately("mixed batch contains references")
                if len(batch_inputs) > 1 and len(text) > batch_char_limit:
                    _emit(
                        {
                            "type": "info",
                            "message": f"[提示] 检测到超长合并批次（{len(batch_inputs)} 段 / {len(text)} 字），自动拆分为逐段并行翻译...",
                        }
                    )
                    raise _SplitBatchImmediately(f"batch too large: {len(text)} chars")

                def _once_batch() -> str:
                    response = self._call_chat_completion(
                        [{"role": "user", "content": text}],
                        max_tokens=llm_max_tokens,
                        rate_limit_params=rate_limit_params,
                    )
                    choice = response.choices[0]
                    return _validate_llm_translation_output(
                        text,
                        choice.message.content,
                        finish_reason=getattr(choice, "finish_reason", None),
                    )

                try:
                    return self._invoke_with_retry(
                        _once_batch,
                        max_non_rate_attempts=2,
                        label="批量翻译",
                        fast_fail_on_truncate=True,
                    )
                except _FatalApiError:
                    raise
                except Exception:
                    if len(batch_inputs) > 1 and not self._fatal_error:
                        _emit(
                            {
                                "type": "info",
                                "message": f"[提示] 批量翻译（{len(batch_inputs)} 段）未通过校验，自动回退为逐段单翻...",
                            }
                        )
                    raise

            # 2. 单段模式：优先跳过参考文献；正文超过当前模型安全阈值时自动切块（兼容 4096 上限模型）
            single_parts = _split_single_prompt(text)
            if single_parts is not None:
                prefix, src_body = single_parts
                if skip_references and _looks_like_reference_block(src_body):
                    raise _SkipReferenceKeepOriginal("skip reference paragraph")
                if len(src_body) > single_chunk_limit:
                    return self._translate_single_chunked(
                        prefix, src_body, single_chunk_limit, rate_limit_params
                    )

            def _once_single() -> str:
                response = self._call_chat_completion(
                    [{"role": "user", "content": text}],
                    max_tokens=llm_max_tokens,
                    rate_limit_params=rate_limit_params,
                )
                choice = response.choices[0]
                return _validate_llm_translation_output(
                    text,
                    choice.message.content,
                    finish_reason=getattr(choice, "finish_reason", None),
                )

            try:
                return self._invoke_with_retry(
                    _once_single,
                    max_non_rate_attempts=3,
                    label="单段翻译",
                    fast_fail_on_truncate=True,
                )
            except _OutputTruncatedError:
                # 即使未超过字符阈值，若 token 密集触发长度截断，仍自动对半切块重试一次
                if single_parts is not None and len(single_parts[1]) >= 400:
                    prefix, src_body = single_parts
                    half = max(600, len(src_body) // 2)
                    return self._translate_single_chunked(
                        prefix, src_body, half, rate_limit_params
                    )
                raise

    return SafeOpenAITranslator(
        lang_in=lang_in,
        lang_out=lang_out,
        model=model,
        base_url=base_url,
        api_key=api_key,
        ignore_cache=ignore_cache,
    )


def create_google_translator(lang_in: str, lang_out: str, skip_references: bool = False):
    """构造免 Key Google 免费翻译器（支持 POST 分段、平滑限速与限流/断连中文提示）。"""
    import httpx
    from babeldoc.translator.translator import BaseTranslator, _translate_rate_limiter

    class GoogleFreeTranslator(BaseTranslator):
        name = "google"
        lang_map = {
            "zh": "zh-CN",
            "zh-cn": "zh-CN",
            "zh-hans": "zh-CN",
            "zh-tw": "zh-TW",
            "zh-hant": "zh-TW",
            "zh-hk": "zh-TW",
            "ko-kr": "ko",
            "jp": "ja",
        }

        def __init__(self, l_in: str, l_out: str, ignore_cache: bool = False):
            super().__init__(l_in, l_out, ignore_cache)
            self.model = "google-free"
            self._pace_lock = threading.Lock()
            self._next_allowed_time = 0.0
            self._last_warn_time = 0.0
            self._min_interval = 0.55
            self._client = httpx.Client(
                limits=httpx.Limits(
                    max_connections=16,
                    max_keepalive_connections=6,
                    keepalive_expiry=5.0,
                ),
                timeout=httpx.Timeout(connect=10.0, read=25.0, write=15.0, pool=15.0),
                headers={"User-Agent": "Mozilla/5.0"},
                follow_redirects=True,
            )

        def _wait_pace(self) -> None:
            with self._pace_lock:
                now = time.monotonic()
                wait = self._next_allowed_time - now
                if wait > 0:
                    time.sleep(wait)
                    now = time.monotonic()
                self._next_allowed_time = now + self._min_interval

        def _cooldown_and_warn(self, delay_sec: float, message: str) -> None:
            should_emit = False
            with self._pace_lock:
                now = time.monotonic()
                target = now + delay_sec
                if target > self._next_allowed_time:
                    self._next_allowed_time = target
                if now - self._last_warn_time >= 4.0:
                    self._last_warn_time = now
                    should_emit = True
            if should_emit:
                _emit({"type": "info", "message": message})

        def translate(self, text, ignore_cache=False, rate_limit_params: dict | None = None):
            self.translate_call_count += 1
            if skip_references and isinstance(text, str):
                _enforce_skip_references(text, is_llm_prompt=False)
            if not (self.ignore_cache or ignore_cache):
                try:
                    cached = self.cache.get(text)
                    if isinstance(cached, str) and cached.strip():
                        self.translate_cache_call_count += 1
                        return cached
                except Exception:
                    pass
            _translate_rate_limiter.wait()
            translation = self.do_translate(text, rate_limit_params)
            if isinstance(translation, str) and translation.strip() and not (
                self.ignore_cache or ignore_cache
            ):
                try:
                    self.cache.set(text, translation)
                except Exception:
                    pass
            return translation

        def _translate_chunk(self, chunk: str) -> str:
            rate_tries = 0
            net_tries = 0
            while True:
                self._wait_pace()
                try:
                    resp = self._client.post(
                        "https://translate.googleapis.com/translate_a/single",
                        params={
                            "client": "gtx",
                            "sl": self.lang_in,
                            "tl": self.lang_out,
                            "dt": "t",
                        },
                        data={"q": chunk},
                    )
                    if resp.status_code == 429:
                        rate_tries += 1
                        if rate_tries >= 5:
                            resp.raise_for_status()
                        wait_sec = float((5, 10, 15, 25)[min(rate_tries - 1, 3)])
                        self._cooldown_and_warn(
                            wait_sec,
                            f"[提示] Google 免费翻译触发限流（429），{wait_sec:.0f}s 后重试（{rate_tries}/4）；如持续限流建议切换 DeepSeek 或智谱免费模型...",
                        )
                        time.sleep(wait_sec)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    if not isinstance(data, list) or not data or not isinstance(data[0], list):
                        raise RuntimeError("Google 翻译返回格式异常")
                    out = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
                    if chunk.strip() and not out:
                        raise RuntimeError("Google 翻译返回空译文")
                    return out
                except (httpx.HTTPError, RuntimeError) as exc:
                    net_tries += 1
                    if net_tries >= 3:
                        raise
                    wait_sec = float(2 * net_tries)
                    reason = "连接超时" if isinstance(exc, httpx.TimeoutException) else "连接异常"
                    self._cooldown_and_warn(
                        wait_sec,
                        f"[提示] Google 免费翻译{reason}，{wait_sec:.0f}s 后第 {net_tries + 1} 次尝试（无稳定代理建议切换 DeepSeek 或智谱免费模型）...",
                    )
                    time.sleep(wait_sec)

        def do_translate(self, text: str, rate_limit_params: dict | None = None) -> str:
            if not text or not text.strip():
                return text
            if skip_references and _looks_like_reference_block(text):
                raise _SkipReferenceKeepOriginal("skip reference paragraph")
            chunks = _split_text_chunks(text, max_chars=3800)
            parts = [self._translate_chunk(c) for c in chunks]
            out = "".join(parts).strip()
            if not out:
                raise RuntimeError("Google 翻译返回空译文")
            return out

        def do_llm_translate(self, text, rate_limit_params=None):
            raise NotImplementedError("Google 免费翻译不支持 LLM 提示词模式")

        def get_formular_placeholder(self, placeholder_id: int | str):
            return "{v" + str(placeholder_id) + "}", rf"\{{\s*v\s*{placeholder_id}\s*\}}"

    return GoogleFreeTranslator(lang_in, lang_out, ignore_cache=False)


def _parse_page_indices(pages_spec: str, total_pages: int) -> list[int]:
    """解析类似 '1-3,5' 的页码范围，返回去重排序后的 0-based 页码列表。"""
    if total_pages <= 0:
        return []
    raw = (pages_spec or "").strip()
    if not raw:
        return list(range(total_pages))
    selected: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if "-" in token:
            a_s, b_s = token.split("-", 1)
            try:
                start = max(1, int(a_s.strip())) if a_s.strip() else 1
                end = min(total_pages, int(b_s.strip())) if b_s.strip() else total_pages
            except ValueError:
                continue
            for p in range(start, end + 1):
                selected.add(p - 1)
        else:
            try:
                p = int(token)
            except ValueError:
                continue
            if 1 <= p <= total_pages:
                selected.add(p - 1)
    return sorted(selected) if selected else list(range(total_pages))


def _inspect_pdf_scan_state(pdf_path: Path, pages_spec: str = "") -> tuple[int, int, list[int]]:
    """快速检测 PDF 扫描状态，返回 (目标总页数, 整页大图扫描页数, 无文字层的纯图片扫描页列表)。"""
    import pymupdf

    doc = pymupdf.open(pdf_path)
    try:
        indices = _parse_page_indices(pages_spec, len(doc))
        full_img_count = 0
        pure_img_pages: list[int] = []
        for pno in indices:
            page = doc[pno]
            p_area = float(page.rect.width * page.rect.height)
            max_img_ratio = 0.0
            for info in page.get_image_info(xrefs=True):
                rect = (pymupdf.Rect(info["bbox"]) * page.rotation_matrix) & page.rect
                ratio = (rect.width * rect.height) / p_area if p_area > 0 else 0.0
                if ratio > max_img_ratio:
                    max_img_ratio = ratio
            if max_img_ratio >= 0.70:
                full_img_count += 1
                alnum_len = sum(1 for ch in page.get_text("text") if ch.isalnum())
                if alnum_len < 30:
                    pure_img_pages.append(pno)
        return len(indices), full_img_count, pure_img_pages
    finally:
        doc.close()


def _build_rapidocr_searchable_pdf(
    src_pdf: Path,
    pure_img_pages: list[int],
    temp_dir: Path,
    dpi: int = 200,
) -> tuple[Path, int]:
    """对纯图片扫描页执行本地 RapidOCR（PP-OCRv6 ONNX），写入坐标对齐的不可见文字层。"""
    import numpy as np
    import pymupdf
    from rapidocr import RapidOCR

    for lg_name in ("RapidOCR", "rapidocr"):
        lg = logging.getLogger(lg_name)
        lg.setLevel(logging.CRITICAL)
        lg.propagate = False

    _emit({"type": "stage", "stage": "rapidocr", "overall_progress": 10})
    _emit(
        {
            "type": "info",
            "message": f"[提示] 检测到纯图片扫描版 PDF（共 {len(pure_img_pages)} 页无文字层），正在使用本地 RapidOCR（PP-OCRv6）离线识别文字...",
        }
    )

    ocr_engine = RapidOCR()
    doc = pymupdf.open(src_pdf)
    total_lines = 0
    try:
        total_targets = len(pure_img_pages)
        for idx, pno in enumerate(pure_img_pages, 1):
            _emit(
                {
                    "type": "info",
                    "message": f"[提示] 本地 RapidOCR 识别进度：第 {idx}/{total_targets} 页（原文档第 {pno + 1} 页）...",
                }
            )
            page = doc[pno]
            pix = page.get_pixmap(dpi=dpi)
            img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            res = ocr_engine(img)
            scale_x = float(page.rect.width) / float(pix.width)
            scale_y = float(page.rect.height) / float(pix.height)

            items: list[tuple[float, float, float, float, str]] = []
            if res.boxes is not None and res.txts is not None:
                scores = res.scores if res.scores is not None else [1.0] * len(res.txts)
                for box, txt, sc in zip(res.boxes, res.txts, scores):
                    text = str(txt or "").strip()
                    if not text or float(sc) < 0.4:
                        continue
                    xs = [float(pt[0]) * scale_x for pt in box]
                    ys = [float(pt[1]) * scale_y for pt in box]
                    items.append((min(xs), min(ys), max(xs), max(ys), text))

            heights = [y1 - y0 for _, y0, _, y1, _ in items if 6.0 <= (y1 - y0) <= 22.0]
            med_h = statistics.median(heights) if heights else 10.5
            body_fs = round(max(6.0, min(14.0, med_h * 0.78)), 1)

            for x0, y0, x1, y1, text in items:
                box_h = max(4.0, y1 - y0)
                box_w = max(4.0, x1 - x0)
                # 将相近行高的正文字号统一量化，便于 babeldoc 将多行 OCR 结果自然合并成段落
                if 0.72 * med_h <= box_h <= 1.35 * med_h:
                    fs = body_fs
                else:
                    fs = round(max(5.5, min(36.0, box_h * 0.78)), 1)
                font = "helv" if text.isascii() else "china-s"
                tw = pymupdf.get_text_length(text, fontname=font, fontsize=fs)
                if tw > box_w:
                    fs *= box_w / tw
                baseline_y = y1 - box_h * 0.15
                # OCR 坐标来自已旋转的显示图；insert_text 接收未旋转的 PDF 坐标。
                origin = pymupdf.Point(x0, baseline_y) * page.derotation_matrix
                try:
                    page.insert_text(
                        origin,
                        text,
                        fontsize=fs,
                        fontname=font,
                        rotate=page.rotation,
                        render_mode=3,
                    )
                    total_lines += 1
                except Exception:
                    logging.getLogger(__name__).warning("第 %d 页 OCR 文字层写入失败", pno + 1, exc_info=True)

        # 保持与原 PDF 完全一致的文件名，确保最终双语输出文件名不受临时路径影响
        out_pdf = temp_dir / src_pdf.name
        doc.save(out_pdf)
    finally:
        doc.close()

    _emit(
        {
            "type": "info",
            "message": f"[提示] 本地 RapidOCR 离线识别完成（共识别 {total_lines} 行文字）。",
        }
    )
    return out_pdf, total_lines


_OVERSEAS_HOSTS: dict[str, str] = {
    "translate.googleapis.com": "Google 免费翻译",
    "generativelanguage.googleapis.com": "Google Gemini 官方接口",
    "api.openai.com": "OpenAI 官方接口",
    "api.anthropic.com": "Anthropic Claude 官方接口",
}


def _check_overseas_connectivity(
    *,
    is_google: bool,
    base_url: str = "",
    timeout: float = 5.0,
) -> tuple[bool, str]:
    """对依赖外网代理的接口（Google 翻译 / Gemini / OpenAI 官方）做严格总时长 <= timeout 秒的快速连通性预检。"""
    from urllib.parse import urlparse
    import httpx

    target_url = ""
    host = ""
    label = ""
    if is_google:
        host = "translate.googleapis.com"
        label = _OVERSEAS_HOSTS[host]
        target_url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=zh-CN&dt=t&q=ok"
    else:
        parsed = urlparse((base_url or "").strip())
        host = (parsed.hostname or "").lower()
        if host not in _OVERSEAS_HOSTS:
            return True, ""
        label = _OVERSEAS_HOSTS[host]
        target_url = f"https://{host}/"

    # 使用守护线程施加严格墙钟总超时，防止无代理环境下 DNS 返回多组 IPv4/IPv6 地址导致 httpx 逐个串联超时 30~50 秒
    result_box: dict[str, tuple[bool, str]] = {}

    def _probe() -> None:
        try:
            per_try = min(3.5, max(1.5, timeout))
            with httpx.Client(
                timeout=httpx.Timeout(connect=per_try, read=per_try, write=per_try, pool=per_try),
                follow_redirects=False,
                headers={"User-Agent": "Mozilla/5.0"},
            ) as client:
                resp = client.get(target_url) if is_google else client.head(target_url)
                if is_google and resp.status_code == 429:
                    result_box["res"] = (
                        False,
                        f"{label}（{host}）当前触发限流（HTTP 429），建议切换代理节点，或改用国内直连的 DeepSeek / 智谱免费模型。",
                    )
                    return
                result_box["res"] = (True, f"外网接口连通性正常（{label}）")
        except httpx.TimeoutException:
            result_box["res"] = (
                False,
                f"连接{label}（{host}）超时（{timeout:.0f}s），请先开启代理（梯子），或切换国内直连的 DeepSeek / 智谱免费模型。",
            )
        except Exception as exc:
            result_box["res"] = (
                False,
                f"无法连接{label}（{host}），请先开启代理（梯子），或切换国内直连的 DeepSeek / 智谱免费模型。（{type(exc).__name__}）",
            )

    probe_thread = threading.Thread(target=_probe, daemon=True)
    probe_thread.start()
    probe_thread.join(timeout=timeout)
    if "res" in result_box:
        return result_box["res"]
    return (
        False,
        f"连接{label}（{host}）超时（{timeout:.0f}s），请先开启代理（梯子），或切换国内直连的 DeepSeek / 智谱免费模型。",
    )


async def _ensure_core_assets() -> None:
    """仅校验核心 ONNX 版面模型、tiktoken 与 cmap，不再一次性强制拉取全部 34 套多语种字体。"""
    import httpx
    from babeldoc.assets import assets
    from tiktoken import encoding_for_model

    _ = encoding_for_model("gpt-4o")
    async with httpx.AsyncClient() as client:
        await asyncio.gather(
            assets.get_doclayout_onnx_model_path_async(client),
            assets.download_all_cmaps_async(client),
        )


def _load_worker_glossaries(args: argparse.Namespace, lang_out: str) -> list:
    from babeldoc.glossary import Glossary, GlossaryEntry

    lang_out = normalize_babeldoc_lang(lang_out)
    paths = [*args.glossary, *(p.strip() for p in args.glossaries.split(",") if p.strip())]
    glossaries = []
    for raw_path in dict.fromkeys(paths):
        path = Path(raw_path)
        entries = [
            GlossaryEntry(source=item.source, target=item.target, target_language=lang_out)
            for item in load_glossary_csv(path)
            if normalize_babeldoc_lang(item.tgt_lng).casefold() == lang_out.casefold()
        ]
        if entries:
            glossaries.append(Glossary(name=path.stem, entries=entries))
    return glossaries


async def _run(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s:%(name)s:%(message)s",
        stream=sys.stdout,
    )
    for noisy in (
        "httpx",
        "openai",
        "httpcore",
        "http11",
        "pdfminer",
        "peewee",
        "RapidOCR",
        "rapidocr",
        "babeldoc.utils.priority_thread_pool_executor",
    ):
        lg = logging.getLogger(noisy)
        lg.setLevel(logging.CRITICAL)
        lg.propagate = False

    args = _build_parser().parse_args(argv)
    input_path = Path(args.input_file)
    if not input_path.is_file():
        _emit({"type": "error", "error": f"输入文件不存在：{input_path}"})
        return 1

    lang_in = normalize_babeldoc_lang(args.lang_in)
    lang_out = normalize_babeldoc_lang(args.lang_out)

    # 对需要外网/代理的接口（Google 翻译 / Gemini / OpenAI / Anthropic 官方）先做 5 秒快速连通性预检，避免加载完模型后干等
    if args.google or any(
        h in (args.openai_base_url or "").lower()
        for h in ("generativelanguage.googleapis.com", "api.openai.com", "api.anthropic.com")
    ):
        _emit({"type": "stage", "stage": "preflight", "overall_progress": 2})
        ok_net, net_msg = _check_overseas_connectivity(
            is_google=bool(args.google),
            base_url=args.openai_base_url or "",
            timeout=5.0,
        )
        if not ok_net:
            _emit({"type": "error", "error": net_msg})
            if argv is None:
                # 预检阶段尚未打开数据库或临时文件；直接强制退出，避免残留的阻塞 socket 守护线程拖慢 Windows 进程收尾
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                except Exception:
                    pass
                os._exit(1)
            return 1
        if net_msg:
            _emit({"type": "info", "message": f"[提示] {net_msg}"})

    # 仅保留中英文内置字体族，使用日/韩/繁等其他语种时自动按需下载
    _trim_cn_en_font_families()

    _emit({"type": "stage", "stage": "warmup", "overall_progress": 5})
    await _ensure_core_assets()

    from babeldoc.docvision.doclayout import DocLayoutModel
    from babeldoc.format.pdf.high_level import async_translate
    from babeldoc.format.pdf.translation_config import (
        TranslationConfig,
        WatermarkOutputMode,
    )
    from babeldoc.translator.translator import set_translate_rate_limiter

    qps = max(1, int(args.qps))
    set_translate_rate_limiter(qps)

    skip_references = not args.translate_references
    if args.google:
        translator = create_google_translator(
            lang_in=lang_in,
            lang_out=lang_out,
            skip_references=skip_references,
        )
    else:
        if not args.openai_model:
            _emit({"type": "error", "error": "缺少 --openai-model 参数"})
            return 1
        api_key_from_env = os.environ.pop("PBT_OPENAI_API_KEY", "").strip()
        translator = create_safe_openai_translator(
            lang_in=lang_in,
            lang_out=lang_out,
            model=args.openai_model,
            base_url=args.openai_base_url or None,
            api_key=api_key_from_env or args.openai_api_key or "local-no-key",
            ignore_cache=False,
            skip_references=skip_references,
            qps=qps,
            api_protocol=args.api_protocol,
            reasoning_effort=args.reasoning_effort,
            request_timeout=args.request_timeout,
        )

    glossaries = _load_worker_glossaries(args, lang_out)

    watermark_mode = WatermarkOutputMode.NoWatermark
    if args.watermark_output_mode == "watermarked":
        watermark_mode = WatermarkOutputMode.Watermarked
    elif args.watermark_output_mode == "both":
        watermark_mode = WatermarkOutputMode.Both

    doc_layout_model = DocLayoutModel.load_available()

    # 智能扫描件检测：原生电子版零开销且不触发 ocr_workaround；
    # 双层扫描件自动启用 ocr_workaround；纯图片扫描件先运行本地 RapidOCR 再启用 ocr_workaround
    effective_input = input_path
    ocr_temp_dir: tempfile.TemporaryDirectory[str] | None = None
    use_ocr_workaround = False
    use_skip_scanned = False
    use_auto_ocr_workaround = True
    effective_split_short_lines = args.split_short_lines

    try:
        total_target_pages, full_img_pages, pure_img_pages = _inspect_pdf_scan_state(
            input_path, args.pages.strip()
        )
        if pure_img_pages:
            ocr_temp_dir = tempfile.TemporaryDirectory(prefix="pbt_ocr_", ignore_cleanup_errors=True)
            effective_input, recognized_lines = _build_rapidocr_searchable_pdf(
                input_path, pure_img_pages, Path(ocr_temp_dir.name)
            )
            if recognized_lines == 0 and len(pure_img_pages) >= total_target_pages:
                _emit(
                    {
                        "type": "error",
                        "error": "本地 RapidOCR 未能在扫描图片中识别出文字，请确认 PDF 图片清晰度。",
                    }
                )
                ocr_temp_dir.cleanup()
                return 1
            use_skip_scanned = True
            use_auto_ocr_workaround = False
            if recognized_lines == 0:
                effective_input = input_path
                _emit({"type": "info", "message": "[提示] 扫描页未识别出文字，继续翻译原 PDF 中的文字页。"})
            else:
                use_ocr_workaround = True
                effective_split_short_lines = False
        elif total_target_pages > 0 and full_img_pages >= max(1, (total_target_pages + 1) // 2):
            _emit(
                {
                    "type": "info",
                    "message": f"[提示] 检测到扫描版 PDF（{full_img_pages}/{total_target_pages} 页自带文字层），已自动启用扫描件兼容排版模式（不会影响原生电子版 PDF）...",
                }
            )
            use_ocr_workaround = True
            use_skip_scanned = True
            use_auto_ocr_workaround = False
            effective_split_short_lines = False
    except Exception as exc:
        _emit(
            {
                "type": "info",
                "message": f"[提示] 扫描件预检跳过（{exc}），继续按标准模式翻译...",
            }
        )

    # 预扫描 PDF 坐标以精准识别双栏/单栏参考文献区域与跨页重复页眉（零额外 API 费用）
    if skip_references:
        ref_index = _build_pdf_reference_index(effective_input)
        _set_active_reference_index(ref_index)
        if ref_index.ref_blob:
            _emit(
                {
                    "type": "info",
                    "message": "[提示] 已定位文档参考文献区与重复页眉，翻译时将自动跳过并保留原文...",
                }
            )
    else:
        _set_active_reference_index(None)

    translation_config = TranslationConfig(
        translator=translator,
        input_file=str(effective_input),
        lang_in=lang_in,
        lang_out=lang_out,
        doc_layout_model=doc_layout_model,
        pages=args.pages.strip() or None,
        output_dir=str(Path(args.output)),
        no_dual=args.no_dual,
        no_mono=args.no_mono,
        qps=qps,
        pool_max_workers=qps,
        split_short_lines=effective_split_short_lines,
        use_rich_pbar=False,
        disable_rich_text_translate=args.disable_rich_text_translate,
        use_alternating_pages_dual=args.use_alternating_pages_dual,
        watermark_output_mode=watermark_mode,
        custom_system_prompt=args.custom_system_prompt.strip() or None,
        glossaries=glossaries or None,
        auto_extract_glossary=not args.no_auto_extract_glossary,
        save_auto_extracted_glossary=False,
        ocr_workaround=use_ocr_workaround,
        skip_scanned_detection=use_skip_scanned,
        auto_enable_ocr_workaround=use_auto_ocr_workaround,
    )

    if hasattr(translator, "set_fatal_callback"):
        translator.set_fatal_callback(lambda _msg: translation_config.cancel_translation())

    try:
        async for event in async_translate(translation_config):
            fatal_err = getattr(translator, "_fatal_error", None)
            if fatal_err:
                _emit({"type": "error", "error": fatal_err})
                return 1
            etype = event.get("type", "")
            if etype in ("progress_start", "progress_update", "progress_end"):
                raw_stage = str(event.get("stage", ""))
                overall = float(event.get("overall_progress", 0.0) or 0.0)
                _emit(
                    {
                        "type": etype,
                        "stage": raw_stage,
                        "overall_progress": overall,
                        "stage_current": int(event.get("stage_current", 0) or 0),
                        "stage_total": int(event.get("stage_total", 0) or 0),
                        "part_index": int(event.get("part_index", 1) or 1),
                        "total_parts": int(event.get("total_parts", 1) or 1),
                    }
                )
                if etype == "progress_end" and "save" in raw_stage.lower():
                    _emit({"type": "stage", "stage": "post_save_finalize", "overall_progress": 99})
            elif etype == "finish":
                fatal_err = getattr(translator, "_fatal_error", None)
                if fatal_err:
                    _emit({"type": "error", "error": fatal_err})
                    return 1
                res = event.get("translate_result")
                dual_path = ""
                mono_path = ""
                if res is not None:
                    d = getattr(res, "no_watermark_dual_pdf_path", None) or getattr(
                        res, "dual_pdf_path", None
                    )
                    m = getattr(res, "no_watermark_mono_pdf_path", None) or getattr(
                        res, "mono_pdf_path", None
                    )
                    dual_path = str(d) if d else ""
                    mono_path = str(m) if m else ""
                total_sec = (
                    float(getattr(res, "total_seconds", 0.0) or 0.0)
                    if res is not None
                    else 0.0
                )
                _emit(
                    {
                        "type": "finish",
                        "dual_pdf": dual_path,
                        "mono_pdf": mono_path,
                        "total_seconds": round(total_sec, 1),
                    }
                )
                return 0
            elif etype == "error":
                fatal_err = getattr(translator, "_fatal_error", None)
                _emit(
                    {
                        "type": "error",
                        "error": fatal_err or str(event.get("error", "未知错误")),
                        "details": "" if fatal_err else str(event.get("details", "")),
                    }
                )
                return 1
    except asyncio.CancelledError:
        fatal_err = getattr(translator, "_fatal_error", None)
        _emit({"type": "error", "error": fatal_err or "翻译已中止"})
        return 1
    except Exception as exc:
        fatal_err = getattr(translator, "_fatal_error", None)
        _emit({"type": "error", "error": fatal_err or str(exc)})
        return 1
    finally:
        _set_active_reference_index(None)
        if ocr_temp_dir is not None:
            try:
                ocr_temp_dir.cleanup()
            except OSError:
                shutil.rmtree(ocr_temp_dir.name, ignore_errors=True)

    fatal_err = getattr(translator, "_fatal_error", None)
    if fatal_err:
        _emit({"type": "error", "error": fatal_err})
        return 1
    return 0


_DLL_DIR_HANDLES: list[object] = []


def _register_frozen_dll_dirs() -> None:
    """打包环境下提前注册 _internal 下所有 *.libs 目录，避免 multiprocessing 子进程加载 hyperscan 等扩展时找不到 delvewheel DLL。"""
    if not getattr(sys, "frozen", False) or not hasattr(os, "add_dll_directory"):
        return
    base = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    candidates = [base, *sorted(base.glob("*.libs"))]
    for directory in candidates:
        if directory.is_dir():
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(str(directory)))
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    import multiprocessing

    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    _register_frozen_dll_dirs()
    multiprocessing.freeze_support()
    return asyncio.run(_run(argv))


if __name__ == "__main__":
    raise SystemExit(main())
