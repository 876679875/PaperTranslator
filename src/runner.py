"""pdf2zh-next 命令行拼装、子进程执行、输出识别与日志脱敏。"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from config import (
    AppConfig,
    BUNDLED_CACHE_DIR,
    PROJECT_ROOT,
    _is_loopback_url,
    get_default_engine_home_dir,
    is_anthropic_endpoint,
    normalize_reasoning_effort,
)
from glossary import normalize_babeldoc_lang


ENGINE_WORKER_SCRIPT = Path(__file__).resolve().parent / "engine_worker.py"
ENGINE_HOME_DIR = get_default_engine_home_dir()  # 仅供旧调用方导入
EVENT_PREFIX = "@@PBT_EVENT@@"


def seed_bundled_babeldoc_cache(
    bundled_cache_dir: Path | None = None,
    target_cache_dir: Path | None = None,
) -> int:
    """将随安装包附带的只读 babeldoc 预置缓存（模型/字体/cmap/tiktoken）跨源按需补齐到可写用户目录。

    - 遍历全部候选源（新 bundled_cache 与旧免安装 data/engine_home），不会因为任一源已存在 models 而提前中止；
    - 仅补充缺失或 0 字节损坏文件，使用临时文件 + os.replace 原子写入，绝不覆写正常缓存或运行期数据库。
    """
    src_candidates: list[Path] = []
    if bundled_cache_dir is not None:
        src_candidates.append(bundled_cache_dir)
    else:
        src_candidates.append(BUNDLED_CACHE_DIR)
        # 隔离运行时不探测真实用户的旧缓存。显式指定目标的迁移仍支持旧安装目录。
        if target_cache_dir is not None or not os.environ.get("PBT_DATA_DIR", "").strip():
            src_candidates.append(PROJECT_ROOT / "data" / "engine_home" / ".cache" / "babeldoc")

    dst_root = target_cache_dir or (get_default_engine_home_dir() / ".cache" / "babeldoc")
    dst_root.mkdir(parents=True, exist_ok=True)
    try:
        dst_resolved = dst_root.resolve()
    except OSError:
        dst_resolved = dst_root

    copied = 0
    for src_root in src_candidates:
        if not src_root.is_dir():
            continue
        try:
            if src_root.resolve() == dst_resolved:
                continue
        except OSError:
            pass

        for sub in ("models", "cmap", "tiktoken", "fonts"):
            src_sub = src_root / sub
            if not src_sub.is_dir():
                continue
            for file_path in src_sub.rglob("*"):
                if not file_path.is_file():
                    continue
                try:
                    if file_path.stat().st_size <= 0:
                        continue
                except OSError:
                    continue
                rel = file_path.relative_to(src_root)
                dst_file = dst_root / rel
                if dst_file.exists():
                    try:
                        if dst_file.stat().st_size > 0:
                            continue
                    except OSError:
                        pass
                tmp_file = dst_file.with_name(f".{dst_file.name}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(file_path, tmp_file)
                    os.replace(tmp_file, dst_file)
                    copied += 1
                except OSError:
                    try:
                        tmp_file.unlink(missing_ok=True)
                    except OSError:
                        pass
    return copied

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_PCT_RE = re.compile(r"(\d{1,3})\s*%")
_FRAC_RE = re.compile(r"\((\d+)\s*/\s*(\d+)\)")

# 将 babeldoc 实时流阶段名翻译为易懂中文
_STREAM_STAGE_ZH: list[tuple[tuple[str, ...], str]] = [
    (("preflight",), "正在检测外网接口连通性"),
    (("warmup",), "正在校验本地版面模型与中英字体缓存"),
    (("rapidocr",), "正在使用本地 RapidOCR 离线识别扫描件文字"),
    (("detectscanned", "scanned"), "正在检测是否为扫描版 PDF"),
    (("load", "init", "prepare"), "正在加载版面与公式识别模型"),
    (("translate",), "正在调用大模型翻译正文"),
    (("term", "glossary"), "正在提取并匹配专业术语表"),
    (("layout", "docvision"), "正在识别页面版面与图表区域"),
    (("formula",), "正在识别与保护数学公式"),
    (("paragraph", "parse"), "正在拆分段落并提取正文"),
    (("typeset", "render", "font", "subset", "drawing"), "正在重排中文版面与嵌入字体"),
    (("post_save_finalize", "finalize"), "正在进行最终 PDF 压缩与字体整理，请稍候"),
    (("save", "merge", "dual", "mono", "export"), "正在写入双语 PDF 文件"),
]

# 将 pdf2zh_next / babeldoc 英文底层日志映射为通俗中文阶段提示与参考进度（兜底用）
_STAGE_RULES: list[tuple[tuple[str, ...], str, int]] = [
    (("warmup babeldoc", "downloading all assets", "download assets"), "正在校验本地版面模型与中文字体缓存...", 8),
    (("loading onnx model", "doclayout"), "正在加载版面与公式识别模型...", 15),
    (("start to translate",), "开始解析 PDF 页面结构...", 18),
    (("parse page layout", "detect layout", "layout"), "正在识别页面版面与图表区域...", 30),
    (("parse paragraphs", "paragraph"), "正在拆分段落并保护数学公式...", 42),
    (("extract term", "glossary", "auto extract"), "正在提取并匹配专业术语表...", 52),
    (("translate paragraphs", "translating", "llm"), "正在调用大模型翻译正文...", 68),
    (("typeset", "rendering", "save pdf", "saving", "dual", "mono"), "正在重排中英文版面并生成双语 PDF...", 88),
    (("finish translate", "translation complete", "completed"), "翻译与版面重排完成", 98),
]


def translate_stage_name(stage: str) -> str:
    """将 babeldoc 英文阶段名映射为简洁中文。"""
    low = stage.strip().lower()
    for keywords, zh in _STREAM_STAGE_ZH:
        if any(k in low for k in keywords):
            return zh
    return stage.strip() or "正在处理"


def parse_worker_event_line(raw_line: str) -> dict | None:
    """解析 engine_worker.py 输出的结构化进度事件。"""
    if not raw_line.startswith(EVENT_PREFIX):
        return None
    try:
        data = json.loads(raw_line[len(EVENT_PREFIX) :])
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def translate_error_message(raw_error: str) -> str:
    """将常见的英文引擎/接口报错转成清晰易懂的中文说明。"""
    text = (raw_error or "").strip()
    if not text:
        return "未知错误"
    low = text.lower()
    if "scanned pdf detected" in low:
        return "检测到扫描版 PDF（未能提取可翻译文字层），请确认文件清晰度或先用 OCR 工具识别"
    if "authenticationerror" in low or "incorrect api key" in low or "invalid api key" in low or "error code: 401" in low or "http 401" in low:
        return "API Key 无效或已过期，请检查“4. 模型接口与设置”中的密钥"
    if "ratelimiterror" in low or "too many requests" in low or "error code: 429" in low or "http 429" in low or "resource_exhausted" in low:
        return "触发接口限流（429）或当日额度已用尽，请调低并发 QPS、稍后重试或切换其他模型"
    if "insufficient" in low or "error code: 402" in low or "http 402" in low or "quota" in low:
        return "接口账户余额不足或额度耗尽，请充值或切换免费方案"
    if "apiconnectionerror" in low or "connection error" in low or "connecttimeout" in low or "failed to establish" in low:
        return "无法连接到翻译接口，请检查网络连接或系统代理设置"
    if "apitimeouterror" in low or "readtimeout" in low or "timed out" in low:
        return "翻译接口响应超时，请稍后重试或适当调低并发 QPS"
    if "model_not_found" in low or "does not exist" in low or "not found for api version" in low:
        return f"所选模型不存在或当前接口不支持，请点“自动检测模型”重新选择（原文：{text[:120]}）"
    return text


def format_engine_log_line(raw_line: str) -> tuple[str | None, int | None, bool]:
    """将引擎原始日志转成易懂中文。

    返回 (友好中文文本或None, 百分比进度或None, 是否属于报错行)。
    """
    cleaned = _ANSI_RE.sub("", raw_line).strip()
    if not cleaned:
        return None, None, False

    lower = cleaned.lower()

    # 忽略已知无害弃用警告、内部回退拆分日志、RapidOCR 信息行与重复错误包装行
    if any(
        noise in lower
        for noise in (
            "table_model is deprecated",
            "rapidocr table-text detection",
            "[rapidocr]",
            "priority_thread_pool_executor",
            "progress_monitor handle translate_error",
            "babeldoc.format.pdf.high_level:translate error:",
            "_splitbatchimmediately",
            "_skipreferencekeeporiginal",
            "_emptyortruncatedtranslationerror",
            "_outputtruncatederror",
            "_fatalapierror",
        )
    ):
        return None, None, False

    # 明确错误优先保留并中文化，避免吞掉真实报错
    error_markers = (
        "error:",
        "traceback (most recent call last)",
        "exception",
        "authenticationerror",
        "ratelimiterror",
        "insufficient",
        "api key",
        "connection error",
        "timeout",
        "scanned pdf detected",
    )
    if any(m in lower for m in error_markers) and "available provider" not in lower:
        zh_err = translate_error_message(cleaned)
        return f"[异常] {zh_err}", None, True

    pct: int | None = None
    m_pct = _PCT_RE.search(cleaned)
    if m_pct:
        val = int(m_pct.group(1))
        if 0 <= val <= 100:
            pct = val
    else:
        m_frac = _FRAC_RE.search(cleaned)
        if m_frac:
            cur, total = int(m_frac.group(1)), int(m_frac.group(2))
            if total > 0 and cur <= total:
                pct = max(1, min(99, int(cur * 100 / total)))

    for keywords, zh_text, default_pct in _STAGE_RULES:
        if any(k in lower for k in keywords):
            if pct is not None:
                return f"{zh_text} ({pct}%)", max(default_pct, pct), False
            return zh_text, default_pct, False

    if pct is not None:
        return f"处理进度：{pct}%", pct, False

    return None, None, False


@dataclass
class TranslationResult:
    """单篇 PDF 翻译结果。"""

    success: bool
    cancelled: bool = False
    skipped: bool = False
    dual_pdf: Path | None = None
    mono_pdf: Path | None = None
    return_code: int = 0
    error: str = ""
    duration_sec: float = 0.0


def resolve_python_console_executable() -> str:
    """获取带 stdout 管道支持的 python.exe（主界面用 pythonw.exe 启动时自动切换为同目录 python.exe）。"""
    exe = Path(sys.executable).resolve()
    if exe.name.lower() == "pythonw.exe":
        console_py = exe.with_name("python.exe")
        if console_py.is_file():
            return str(console_py)
    return str(exe)


def resolve_pdf2zh_executable() -> str:
    """优先查找当前虚拟环境内的 pdf2zh_next 可执行文件。"""
    scripts_dir = Path(sys.executable).resolve().parent
    for name in ("pdf2zh_next.exe", "pdf2zh_next"):
        candidate = scripts_dir / name
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("pdf2zh_next")
    if found:
        return found
    return "pdf2zh_next"


def _find_outputs(
    source_pdf: Path,
    output_dir: Path,
    lang_out: str,
    before: dict[Path, float] | None = None,
) -> tuple[Path | None, Path | None]:
    """仅识别当前源文件的引擎后缀，优先使用语言一致的结果，兼容旧版无语言标记文件。"""
    if not output_dir.is_dir():
        return None, None
    pattern = re.compile(
        re.escape(source_pdf.stem)
        + r"(?:[.-]debug)?(?:[.-]no_watermark)?"
        + r"(?:[.-](?P<lang>[a-z]{2,3}(?:[-_][a-z0-9]{2,8})*))?"
        + r"[.-](?P<kind>dual|mono)\.pdf",
        re.IGNORECASE,
    )
    desired = normalize_babeldoc_lang(lang_out).casefold() if lang_out.strip() else ""
    source = source_pdf.resolve()
    best: dict[str, tuple[bool, float, Path]] = {}
    for path in output_dir.glob("*.pdf"):
        match = pattern.fullmatch(path.name)
        if not match or not path.is_file():
            continue
        lang = match["lang"]
        if desired and lang and normalize_babeldoc_lang(lang).casefold() != desired:
            continue
        resolved = path.resolve()
        mtime = path.stat().st_mtime
        if resolved == source or (before is not None and before.get(resolved) == mtime):
            continue
        kind = match["kind"].lower()
        rank = (bool(desired and lang), mtime, path)
        if kind not in best or rank > best[kind]:
            best[kind] = rank
    return (
        best["dual"][2] if "dual" in best else None,
        best["mono"][2] if "mono" in best else None,
    )


def find_existing_outputs(
    source_pdf: Path, output_dir: Path, lang_out: str = ""
) -> tuple[Path | None, Path | None]:
    return _find_outputs(source_pdf, output_dir, lang_out)


def snapshot_pdf_mtimes(output_dir: Path) -> dict[Path, float]:
    """记录翻译前输出目录内 PDF 文件修改时间，用于精准定位新产出文件。"""
    if not output_dir.is_dir():
        return {}
    return {p.resolve(): p.stat().st_mtime for p in output_dir.glob("*.pdf")}


def detect_new_outputs(
    source_pdf: Path,
    output_dir: Path,
    before_snapshot: dict[Path, float],
    lang_out: str = "",
) -> tuple[Path | None, Path | None]:
    return _find_outputs(source_pdf, output_dir, lang_out, before_snapshot)


def build_pdf2zh_command(
    source_pdf: Path,
    output_dir: Path,
    config: AppConfig,
    executable: str | None = None,
) -> list[str]:
    """保留旧版 CLI 接口；实际执行器只使用不含密钥的 worker 参数。"""
    args, key = _build_worker_args_and_secret(source_pdf, output_dir, config)
    cmd = [executable or resolve_pdf2zh_executable(), args[0]]
    if key:
        cmd.extend(["--openai-api-key", key])
    cmd.extend(args[1:])
    return cmd


def _build_worker_args_and_secret(
    source_pdf: Path, output_dir: Path, config: AppConfig
) -> tuple[list[str], str]:
    """单独返回密钥，任何参数值（包括形似选项的值）都不参与密钥提取。"""
    profile = config.active_profile()

    if not config.keep_dual and not config.keep_mono:
        raise ValueError("双语版与纯中文版不能同时关闭，至少需要保留一种输出。")

    cmd = [str(source_pdf)]
    secret = ""

    if profile.engine_type == "google":
        cmd.append("--google")
    else:
        api_key = profile.resolved_api_key()
        base_url = profile.base_url.strip()
        model = profile.model.strip()
        if not model:
            raise ValueError("当前 API 配置缺少模型名。")
        if not api_key and not _is_loopback_url(base_url):
            raise ValueError("当前 API 配置缺少 API Key，请先在接口配置中填写。")
        secret = api_key or "local-no-key"
        cmd.extend(["--openai", "--openai-model", model])
        if base_url:
            cmd.extend(["--openai-base-url", base_url])
        if is_anthropic_endpoint(base_url, profile.engine_type):
            cmd.extend(["--api-protocol", "anthropic"])
        effort = normalize_reasoning_effort(getattr(profile, "reasoning_effort", "default"))
        if effort != "default":
            cmd.extend(["--reasoning-effort", effort])
        req_timeout = max(10, min(300, int(getattr(profile, "timeout", 90) or 90)))
        if req_timeout != 90:
            cmd.extend(["--request-timeout", str(req_timeout)])

    cmd.extend(
        [
            "--lang-in",
            config.lang_in.strip() or "en",
            "--lang-out",
            config.lang_out.strip() or "zh",
            "--output",
            str(output_dir),
            "--qps",
            str(max(1, int(profile.qps))),
            "--watermark-output-mode",
            "no_watermark",
        ]
    )

    if config.pages.strip():
        cmd.extend(["--pages", config.pages.strip()])

    if not config.keep_dual:
        cmd.append("--no-dual")
    if not config.keep_mono:
        cmd.append("--no-mono")

    if config.keep_dual and config.dual_mode == "alternating":
        cmd.append("--use-alternating-pages-dual")

    if profile.engine_type == "google" or not config.auto_extract_glossary:
        cmd.append("--no-auto-extract-glossary")

    if config.split_short_lines:
        cmd.append("--split-short-lines")

    if config.disable_rich_text_translate:
        cmd.append("--disable-rich-text-translate")

    if not config.skip_references:
        cmd.append("--translate-references")

    for path in config.selected_glossaries:
        if Path(path).is_file():
            cmd.extend(["--glossary", str(Path(path))])

    if profile.engine_type != "google" and config.custom_prompt.strip():
        cmd.extend(["--custom-system-prompt", config.custom_prompt.strip()])

    return cmd, secret


def redact_command_for_log(cmd: list[str]) -> str:
    """日志打印前对命令行里的 API Key 脱敏。"""
    masked: list[str] = []
    hide_next = False
    for token in cmd:
        if hide_next:
            masked.append("***")
            hide_next = False
            continue
        if token in ("--openai-api-key", "--deepseek-api-key", "--deepl-auth-key"):
            masked.append(token)
            hide_next = True
            continue
        masked.append(token)
    return " ".join(f'"{t}"' if " " in t else t for t in masked)


class TranslationRunner:
    """可控中止的单任务执行器，将子进程输出实时回调给界面。"""

    def __init__(self, cancel_event: threading.Event | None = None) -> None:
        self._cancel_event = cancel_event
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._cancel_requested = False

    @property
    def active_worker_pid(self) -> int:
        """供升级程序等待当前仍存活的翻译子进程。"""
        with self._lock:
            proc = self._proc
            return proc.pid if proc is not None and proc.poll() is None else 0

    def _kill_process_tree(self, target: subprocess.Popen[str]) -> None:
        if target.poll() is None:
            still_alive = True
            try:
                import psutil

                parent = psutil.Process(target.pid)
                children = parent.children(recursive=True)
                for child in children:
                    try:
                        child.kill()
                    except psutil.Error:
                        pass
                try:
                    parent.kill()
                except psutil.Error:
                    pass
                _gone, alive = psutil.wait_procs(children + [parent], timeout=1.5)
                still_alive = bool(alive) or (target.poll() is None)
            except Exception:
                still_alive = target.poll() is None

            if still_alive:
                if sys.platform == "win32":
                    try:
                        subprocess.run(
                            ["taskkill", "/F", "/T", "/PID", str(target.pid)],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                            timeout=3,
                            check=False,
                        )
                    except Exception:
                        pass
                try:
                    target.kill()
                except Exception:
                    pass

        if target.stdout is not None:
            try:
                target.stdout.close()
            except Exception:
                pass

    def cancel(self) -> None:
        """立即中止当前翻译进程及其所有子进程（解决 Windows 孙进程占着管道不退出的问题）。"""
        with self._lock:
            self._cancel_requested = True
            proc = self._proc
        if proc is None:
            return
        threading.Thread(target=self._kill_process_tree, args=(proc,), daemon=True).start()

    def run_single(
        self,
        source_pdf: Path,
        config: AppConfig,
        on_log: Callable[[str], None] | None = None,
        on_raw_log: Callable[[str], None] | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> TranslationResult:
        """同步执行单篇 PDF 翻译（应在后台线程中调用）。"""
        emit = on_log or (lambda _msg: None)
        emit_raw = on_raw_log or (lambda _msg: None)
        emit_progress = on_progress or (lambda _pct, _stage: None)
        with self._lock:
            self._cancel_requested = False

        batch_events = [ev for ev in (self._cancel_event, cancel_event) if ev is not None]

        def cancelled() -> bool:
            return self._cancel_requested or any(ev.is_set() for ev in batch_events)

        def cancelled_result() -> TranslationResult:
            emit("已中止当前论文翻译。")
            emit_progress(0, "已中止")
            return TranslationResult(success=False, cancelled=True, error="任务已手动中止")

        if cancelled():
            return cancelled_result()
        if not source_pdf.is_file():
            return TranslationResult(success=False, error=f"源文件不存在：{source_pdf}")

        output_dir = config.effective_output_dir(source_pdf)
        output_dir.mkdir(parents=True, exist_ok=True)

        if config.skip_existing and (config.keep_dual or config.keep_mono):
            existing_dual, existing_mono = find_existing_outputs(source_pdf, output_dir, config.lang_out)
            has_needed = (not config.keep_dual or existing_dual is not None) and (
                not config.keep_mono or existing_mono is not None
            )
            if cancelled():
                return cancelled_result()
            if has_needed:
                emit(f"已跳过《{source_pdf.name}》：目标目录中已有翻译结果。")
                emit_progress(100, "已跳过（已有结果）")
                return TranslationResult(
                    success=True,
                    skipped=True,
                    dual_pdf=existing_dual,
                    mono_pdf=existing_mono,
                )

        try:
            worker_args, secret_api_key = _build_worker_args_and_secret(source_pdf, output_dir, config)
        except ValueError as exc:
            return TranslationResult(success=False, error=str(exc))

        # 通过内置流式执行器调用（打包后优先调用 _internal/pbt_worker.exe，保持外层目录清爽）
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            internal_worker = exe_dir / "_internal" / "pbt_worker.exe"
            worker_exe = internal_worker if internal_worker.is_file() else (exe_dir / "pbt_worker.exe")
            worker_cmd = [str(worker_exe), *worker_args]
        else:
            worker_cmd = [
                resolve_python_console_executable(),
                "-u",
                str(ENGINE_WORKER_SCRIPT),
                *worker_args,
            ]

        before_snapshot = snapshot_pdf_mtimes(output_dir)
        profile = config.active_profile()
        engine_desc = "Google 免费翻译" if profile.engine_type == "google" else profile.model
        emit(f"开始翻译《{source_pdf.name}》（使用引擎：{engine_desc}）")
        emit_raw(f"[命令] {redact_command_for_log(worker_cmd)}")
        emit_progress(3, "正在启动翻译引擎...")

        # 绑定独立缓存目录（安装版位于 %LOCALAPPDATA%\PaperTranslator\engine_home，开发版位于 data/engine_home）
        if cancelled():
            return cancelled_result()
        engine_home = get_default_engine_home_dir()
        (engine_home / ".cache" / "babeldoc").mkdir(parents=True, exist_ok=True)
        (engine_home / ".config" / "pdf2zh").mkdir(parents=True, exist_ok=True)
        seed_bundled_babeldoc_cache()

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["COLUMNS"] = "240"
        env["TERM"] = "dumb"
        env["USERPROFILE"] = str(engine_home)
        env["HOME"] = str(engine_home)
        env.pop("PBT_OPENAI_API_KEY", None)
        if secret_api_key:
            env["PBT_OPENAI_API_KEY"] = secret_api_key

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        if cancelled():
            return cancelled_result()

        try:
            proc = subprocess.Popen(
                worker_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
            )
        except OSError as exc:
            return TranslationResult(success=False, error=f"无法启动翻译进程：{exc}")

        with self._lock:
            self._proc = proc

        # worker 可能长时间没有输出。外部事件也要能唤醒阻塞在 readline 的线程。
        done = threading.Event()

        def watch_batch() -> None:
            while not done.wait(0.1):
                if any(ev.is_set() for ev in batch_events):
                    self._kill_process_tree(proc)
                    return

        last_lines: list[str] = []
        last_stage_logged = ""
        last_milestone_bucket = 0
        current_pct = 3
        reported_dual: Path | None = None
        reported_mono: Path | None = None
        reported_error = ""
        reported_seconds = 0.0

        try:
            assert proc.stdout is not None
            if cancelled():
                self._kill_process_tree(proc)
            elif batch_events:
                threading.Thread(target=watch_batch, daemon=True).start()
            try:
                for raw_line in proc.stdout:
                    if cancelled():
                        self._kill_process_tree(proc)
                        break
                    line = raw_line.rstrip()
                    if not line:
                        continue

                    evt = parse_worker_event_line(line)
                    if evt is not None:
                        try:
                            etype = evt.get("type", "")
                            if etype == "stage":
                                zh_stage = translate_stage_name(str(evt.get("stage", "")))
                                pct = int(float(evt.get("overall_progress", current_pct)))
                                current_pct = max(current_pct, min(99, pct))
                                emit(f"{zh_stage}...")
                                emit_progress(current_pct, f"{zh_stage}...")
                            elif etype in ("progress_start", "progress_update", "progress_end"):
                                raw_stage = str(evt.get("stage", ""))
                                zh_stage = translate_stage_name(raw_stage)
                                cur = int(evt.get("stage_current", 0) or 0)
                                total = int(evt.get("stage_total", 0) or 0)
                                overall = int(round(float(evt.get("overall_progress", current_pct) or 0)))
                                current_pct = max(current_pct, min(99, overall))
                                detail = f"{zh_stage}（{cur}/{total}）" if total > 0 else zh_stage
                                emit_progress(current_pct, detail)

                                if zh_stage != last_stage_logged:
                                    start_text = (
                                        f"[{current_pct}%] {zh_stage}（共 {total} 项）"
                                        if total > 0
                                        else f"[{current_pct}%] {zh_stage}"
                                    )
                                    emit(start_text)
                                    last_stage_logged = zh_stage
                                    last_milestone_bucket = 0
                                elif etype == "progress_end" and total > 0:
                                    emit(f"[{current_pct}%] 已完成：{zh_stage}（{total}/{total}）")
                                    last_milestone_bucket = 4
                                elif total >= 40 and cur > 0:
                                    bucket = int((cur * 4) / total)
                                    if 1 <= bucket <= 3 and bucket > last_milestone_bucket:
                                        emit(f"[{current_pct}%] {zh_stage}（{cur}/{total}）")
                                        last_milestone_bucket = bucket
                            elif etype == "info":
                                msg = str(evt.get("message", "")).strip()
                                if msg:
                                    emit(msg)
                            elif etype == "finish":
                                if evt.get("dual_pdf"):
                                    reported_dual = Path(str(evt["dual_pdf"]))
                                if evt.get("mono_pdf"):
                                    reported_mono = Path(str(evt["mono_pdf"]))
                                reported_seconds = float(evt.get("total_seconds", 0.0) or 0.0)
                            elif etype == "error":
                                err_text = translate_error_message(str(evt.get("error", "未知错误")))
                                details = str(evt.get("details", "")).strip()
                                if details and details.lower() not in err_text.lower() and "scanned pdf" not in details.lower():
                                    reported_error = f"{err_text}（{details}）"
                                else:
                                    reported_error = err_text
                                emit(f"[翻译报错] {reported_error}")
                        except (ValueError, TypeError, OverflowError):
                            # 非法数值只影响当前事件，继续排空输出管道。
                            pass
                        continue

                    emit_raw(line)
                    last_lines.append(line)
                    if len(last_lines) > 20:
                        last_lines.pop(0)

                    friendly, pct, is_err = format_engine_log_line(line)
                    if is_err and friendly:
                        emit(friendly)
                    elif friendly and friendly != last_stage_logged and pct is not None and pct > current_pct:
                        current_pct = pct
                        emit(f"[{current_pct}%] {friendly}")
                        emit_progress(current_pct, friendly)
                        last_stage_logged = friendly
            except Exception as exc:
                if not cancelled():
                    reported_error = f"读取翻译进程输出失败：{exc}"
                    self._kill_process_tree(proc)
            try:
                rc = proc.wait(timeout=2 if cancelled() or reported_error else 15)
            except subprocess.TimeoutExpired:
                self._kill_process_tree(proc)
                reported_error = reported_error or "翻译进程退出超时"
                try:
                    rc = proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    rc = -1
        finally:
            done.set()
            with self._lock:
                self._proc = None
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except (OSError, ValueError):
                    pass  # 取消线程可能已关闭管道

        if cancelled():
            return cancelled_result()

        if rc != 0 or reported_error:
            err_msg = reported_error or f"退出码 {rc}：{' | '.join(last_lines[-3:])}"
            emit(f"翻译失败：{err_msg}")
            emit_progress(0, "翻译失败")
            return TranslationResult(
                success=False,
                return_code=rc,
                error=err_msg,
            )

        def reported_file(path: Path | None) -> Path | None:
            if path and path.suffix.lower() == ".pdf" and path.is_file() and path.resolve() != source_pdf.resolve():
                return path
            return None

        dual_pdf = reported_file(reported_dual)
        mono_pdf = reported_file(reported_mono)
        if (config.keep_dual and not dual_pdf) or (config.keep_mono and not mono_pdf):
            new_dual, new_mono = detect_new_outputs(source_pdf, output_dir, before_snapshot, config.lang_out)
            dual_pdf = dual_pdf or new_dual
            mono_pdf = mono_pdf or new_mono

        missing = []
        if config.keep_dual and not dual_pdf:
            missing.append("双语版")
        if config.keep_mono and not mono_pdf:
            missing.append("单语版")
        if missing:
            error = f"翻译进程已结束，但未检测到新生成的{'、'.join(missing)} PDF。"
            emit(error)
            emit_progress(0, "缺少产出文件")
            return TranslationResult(success=False, error=error)

        out_name = (dual_pdf or mono_pdf).name
        cost_text = f"（耗时 {reported_seconds:.1f} 秒）" if reported_seconds > 0 else ""
        emit(f"翻译完成{cost_text}！已生成：{out_name}")
        emit_progress(100, f"已完成：{out_name}")
        return TranslationResult(
            success=True,
            dual_pdf=dual_pdf,
            mono_pdf=mono_pdf,
            return_code=0,
            duration_sec=reported_seconds,
        )
