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
    DATA_DIR,
    PROJECT_ROOT,
    _is_loopback_url,
    is_anthropic_endpoint,
    normalize_reasoning_effort,
)


ENGINE_WORKER_SCRIPT = Path(__file__).resolve().parent / "engine_worker.py"
ENGINE_HOME_DIR = DATA_DIR / "engine_home"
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
        legacy_src = PROJECT_ROOT / "data" / "engine_home" / ".cache" / "babeldoc"
        src_candidates.append(legacy_src)

    dst_root = target_cache_dir or (ENGINE_HOME_DIR / ".cache" / "babeldoc")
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


def find_existing_outputs(source_pdf: Path, output_dir: Path) -> tuple[Path | None, Path | None]:
    """在输出目录中查找该 PDF 对应的已有双语版和单语版文件。"""
    if not output_dir.is_dir():
        return None, None

    stem = source_pdf.stem.lower()
    dual_candidates: list[Path] = []
    mono_candidates: list[Path] = []
    for path in output_dir.glob("*.pdf"):
        if path.resolve() == source_pdf.resolve():
            continue
        name_lower = path.name.lower()
        if not name_lower.startswith(stem):
            continue
        if ".dual." in name_lower or name_lower.endswith(("-dual.pdf", ".dual.pdf")):
            dual_candidates.append(path)
        elif ".mono." in name_lower or name_lower.endswith(("-mono.pdf", ".mono.pdf")):
            mono_candidates.append(path)

    dual_pdf = max(dual_candidates, key=lambda p: p.stat().st_mtime) if dual_candidates else None
    mono_pdf = max(mono_candidates, key=lambda p: p.stat().st_mtime) if mono_candidates else None
    return dual_pdf, mono_pdf


def snapshot_pdf_mtimes(output_dir: Path) -> dict[Path, float]:
    """记录翻译前输出目录内 PDF 文件修改时间，用于精准定位新产出文件。"""
    if not output_dir.is_dir():
        return {}
    return {p.resolve(): p.stat().st_mtime for p in output_dir.glob("*.pdf")}


def detect_new_outputs(
    source_pdf: Path,
    output_dir: Path,
    before_snapshot: dict[Path, float],
) -> tuple[Path | None, Path | None]:
    """结合翻译前后快照，找出本次生成的双语版与中文单语版 PDF。"""
    if not output_dir.is_dir():
        return None, None

    changed: list[Path] = []
    source_resolved = source_pdf.resolve()
    for path in output_dir.glob("*.pdf"):
        resolved = path.resolve()
        if resolved == source_resolved:
            continue
        mtime = path.stat().st_mtime
        if resolved not in before_snapshot or mtime > before_snapshot[resolved] + 1e-6:
            changed.append(path)

    dual_pdf = None
    mono_pdf = None
    for path in sorted(changed, key=lambda p: p.stat().st_mtime, reverse=True):
        name_lower = path.name.lower()
        if dual_pdf is None and (".dual." in name_lower or name_lower.endswith("-dual.pdf")):
            dual_pdf = path
        elif mono_pdf is None and (".mono." in name_lower or name_lower.endswith("-mono.pdf")):
            mono_pdf = path

    if dual_pdf is None and mono_pdf is None:
        return find_existing_outputs(source_pdf, output_dir)
    return dual_pdf, mono_pdf


def build_pdf2zh_command(
    source_pdf: Path,
    output_dir: Path,
    config: AppConfig,
    executable: str | None = None,
) -> list[str]:
    """根据当前应用配置拼装翻译执行器命令行参数（支持 OpenAI 兼容与免 Key Bing）。"""
    profile = config.active_profile()

    if not config.keep_dual and not config.keep_mono:
        raise ValueError("双语版与纯中文版不能同时关闭，至少需要保留一种输出。")

    exe = executable or resolve_pdf2zh_executable()
    cmd: list[str] = [exe, str(source_pdf)]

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
        cmd.extend(
            [
                "--openai",
                "--openai-model",
                model,
                "--openai-api-key",
                api_key or "local-no-key",
            ]
        )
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

    valid_glossaries = [
        str(Path(p))
        for p in config.selected_glossaries
        if Path(p).is_file()
    ]
    if valid_glossaries:
        cmd.extend(["--glossaries", ",".join(valid_glossaries)])

    if profile.engine_type != "google" and config.custom_prompt.strip():
        cmd.extend(["--custom-system-prompt", config.custom_prompt.strip()])

    return cmd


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

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._cancel_requested = False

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
    ) -> TranslationResult:
        """同步执行单篇 PDF 翻译（应在后台线程中调用）。"""
        emit = on_log or (lambda _msg: None)
        emit_raw = on_raw_log or (lambda _msg: None)
        emit_progress = on_progress or (lambda _pct, _stage: None)
        with self._lock:
            self._cancel_requested = False

        if not source_pdf.is_file():
            return TranslationResult(success=False, error=f"源文件不存在：{source_pdf}")

        output_dir = config.effective_output_dir(source_pdf)
        output_dir.mkdir(parents=True, exist_ok=True)

        if config.skip_existing:
            existing_dual, existing_mono = find_existing_outputs(source_pdf, output_dir)
            has_needed = (not config.keep_dual or existing_dual is not None) and (
                not config.keep_mono or existing_mono is not None
            )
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
            cli_cmd = build_pdf2zh_command(source_pdf, output_dir, config)
        except ValueError as exc:
            return TranslationResult(success=False, error=str(exc))

        # 将真实 API Key 从命令行参数剥离，改经子进程专用环境变量传递，避免操作系统进程列表暴露密钥
        secret_api_key = ""
        sanitized_args: list[str] = []
        idx_arg = 1
        while idx_arg < len(cli_cmd):
            tok = cli_cmd[idx_arg]
            if tok == "--openai-api-key" and idx_arg + 1 < len(cli_cmd):
                secret_api_key = cli_cmd[idx_arg + 1]
                idx_arg += 2
                continue
            sanitized_args.append(tok)
            idx_arg += 1

        # 通过内置流式执行器调用（打包后优先调用 _internal/pbt_worker.exe，保持外层目录清爽）
        if getattr(sys, "frozen", False):
            exe_dir = Path(sys.executable).resolve().parent
            internal_worker = exe_dir / "_internal" / "pbt_worker.exe"
            worker_exe = internal_worker if internal_worker.is_file() else (exe_dir / "pbt_worker.exe")
            worker_cmd = [str(worker_exe), *sanitized_args]
        else:
            worker_cmd = [
                resolve_python_console_executable(),
                "-u",
                str(ENGINE_WORKER_SCRIPT),
                *sanitized_args,
            ]

        before_snapshot = snapshot_pdf_mtimes(output_dir)
        profile = config.active_profile()
        engine_desc = "Google 免费翻译" if profile.engine_type == "google" else profile.model
        emit(f"开始翻译《{source_pdf.name}》（使用引擎：{engine_desc}）")
        emit_raw(f"[命令] {redact_command_for_log(worker_cmd)}")
        emit_progress(3, "正在启动翻译引擎...")

        # 绑定独立缓存目录（安装版位于 %LOCALAPPDATA%\PaperTranslator\engine_home，开发版位于 data/engine_home）
        ENGINE_HOME_DIR.mkdir(parents=True, exist_ok=True)
        (ENGINE_HOME_DIR / ".cache" / "babeldoc").mkdir(parents=True, exist_ok=True)
        (ENGINE_HOME_DIR / ".config" / "pdf2zh").mkdir(parents=True, exist_ok=True)
        seed_bundled_babeldoc_cache()

        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["COLUMNS"] = "240"
        env["TERM"] = "dumb"
        env["USERPROFILE"] = str(ENGINE_HOME_DIR)
        env["HOME"] = str(ENGINE_HOME_DIR)
        if secret_api_key:
            env["PBT_OPENAI_API_KEY"] = secret_api_key

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        with self._lock:
            if self._cancel_requested:
                emit("已中止当前论文翻译。")
                emit_progress(0, "已中止")
                return TranslationResult(success=False, cancelled=True, error="任务已手动中止")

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

        abort_immediately = False
        with self._lock:
            if self._cancel_requested:
                abort_immediately = True
            else:
                self._proc = proc
        if abort_immediately:
            self._kill_process_tree(proc)
            try:
                proc.wait(timeout=2)
            except Exception:
                pass
            emit("已中止当前论文翻译。")
            emit_progress(0, "已中止")
            return TranslationResult(success=False, cancelled=True, error="任务已手动中止")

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
            try:
                for raw_line in proc.stdout:
                    line = raw_line.rstrip()
                    if not line:
                        continue

                    evt = parse_worker_event_line(line)
                    if evt is not None:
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
            except (ValueError, OSError):
                # 强杀进程并关闭 stdout 管道时会触发读取中断，属正常中止路径
                pass
            rc = proc.wait()
        finally:
            with self._lock:
                cancelled = self._cancel_requested
                self._proc = None

        if cancelled:
            emit("已中止当前论文翻译。")
            emit_progress(0, "已中止")
            return TranslationResult(success=False, cancelled=True, error="任务已手动中止")

        if rc != 0 or reported_error:
            err_msg = reported_error or f"退出码 {rc}：{' | '.join(last_lines[-3:])}"
            emit(f"翻译失败：{err_msg}")
            emit_progress(0, "翻译失败")
            return TranslationResult(
                success=False,
                return_code=rc,
                error=err_msg,
            )

        dual_pdf = reported_dual if (reported_dual and reported_dual.is_file()) else None
        mono_pdf = reported_mono if (reported_mono and reported_mono.is_file()) else None
        if dual_pdf is None and mono_pdf is None:
            dual_pdf, mono_pdf = detect_new_outputs(source_pdf, output_dir, before_snapshot)

        if dual_pdf is None and mono_pdf is None:
            emit("翻译进程已结束，但未在输出目录找到新生成的 PDF。")
            emit_progress(0, "未找到产出文件")
            return TranslationResult(
                success=False,
                error="翻译进程已结束，但未在输出目录检测到生成的 PDF 文件。",
            )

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
