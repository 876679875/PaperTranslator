"""科研论文双语翻译桌面工具主窗口（PySide6）。"""

from __future__ import annotations

import copy
import csv
import html
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QPoint, QSignalBlocker, Qt, QThread, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import (
    QAction,
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QKeyEvent,
    QPainter,
    QPalette,
    QPixmap,
    QPolygon,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from bridge_server import BridgeJob, BridgeJobStore, LocalBridgeServer
from config import (
    APP_VERSION,
    ASSETS_DIR,
    PROJECT_ROOT,
    REASONING_EFFORT_OPTIONS,
    ApiProfile,
    AppConfig,
    _is_loopback_url,
    detect_mendeley_dirs_with_reason,
    detect_zotero_data_dir_with_reason,
    fetch_openai_models,
    get_default_config_path,
    get_default_data_dir,
    get_default_glossary_dir,
    load_config,
    normalize_reasoning_effort,
    sanitize_error_text,
    save_config,
    test_openai_connection,
)
from glossary import GlossaryItem, list_glossary_files, load_glossary_csv, save_glossary_csv
from history import HistoryStore, TranslationHistoryItem
from library_scanner import LibraryPaper, scan_mendeley_directory, scan_zotero_library
from runner import TranslationResult, TranslationRunner
from updater import (
    UpdateCheckResult,
    UpdateInfo,
    can_auto_install,
    check_for_updates,
    download_update_asset,
    is_trusted_release_url,
    launch_installer_after_exit,
)


@dataclass
class QueueTask:
    """队列中的单篇翻译任务。"""

    task_id: str
    pdf_path: Path
    title: str
    source: str = "本地"
    status: str = "等待中"  # 等待中 | 翻译中 | 已完成 | 已跳过 | 失败 | 已中止
    dual_pdf: Path | None = None
    mono_pdf: Path | None = None
    error: str = ""
    bridge_job_id: str | None = None


class DropQueueTable(QTableWidget):
    """支持拖拽 PDF 文件与文件夹入队、Delete 键删除的表格控件。"""

    paths_dropped = Signal(list)
    delete_pressed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        if event.mimeData().hasUrls():
            paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
            if paths:
                self.paths_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            super().dropEvent(event)


LANGUAGE_OPTIONS: list[tuple[str, str]] = [
    ("英语", "en"),
    ("简体中文", "zh"),
    ("繁体中文", "zh-TW"),
    ("日语", "ja"),
    ("德语", "de"),
    ("法语", "fr"),
    ("韩语", "ko"),
    ("俄语", "ru"),
    ("西班牙语", "es"),
]


class QueueWorkerThread(QThread):
    """后台顺序执行待翻译任务，避免阻塞界面。"""

    log_line = Signal(str)
    raw_log_line = Signal(str)
    progress_updated = Signal(int, str)
    task_started = Signal(str)
    task_finished = Signal(str, object)

    def __init__(
        self,
        get_next_task,
        get_config,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._get_next_task = get_next_task
        self._get_config = get_config
        self._cancel_event = threading.Event()
        self._runner = TranslationRunner(cancel_event=self._cancel_event)

    @property
    def active_worker_pid(self) -> int:
        return self._runner.active_worker_pid

    @property
    def stop_requested(self) -> bool:
        return self._cancel_event.is_set()

    def stop_processing(self) -> None:
        self._cancel_event.set()
        self._runner.cancel()

    def run(self) -> None:
        while not self._cancel_event.is_set():
            task: QueueTask | None = self._get_next_task()
            if task is None:
                break
            try:
                self.task_started.emit(task.task_id)
                config: AppConfig = self._get_config()
                if self._cancel_event.is_set():
                    result = TranslationResult(success=False, cancelled=True, error="任务已手动中止")
                else:
                    result = self._runner.run_single(
                        source_pdf=task.pdf_path,
                        config=config,
                        on_log=self.log_line.emit,
                        on_raw_log=self.raw_log_line.emit,
                        on_progress=self.progress_updated.emit,
                    )
            except Exception as exc:
                result = TranslationResult(success=False, error=str(exc))
            self.task_finished.emit(task.task_id, result)
            if result.cancelled:
                self._cancel_event.set()
                break


_RETAINED_THREADS: list[QThread] = []


def _retain_thread_until_finished(thread: QThread) -> None:
    """在后台线程完全退出前保持 Python 引用，避免 Qt 析构运行中的 QThread 引发崩溃。"""
    if thread in _RETAINED_THREADS:
        return
    _RETAINED_THREADS.append(thread)

    def _cleanup() -> None:
        try:
            _RETAINED_THREADS.remove(thread)
        except ValueError:
            pass

    thread.finished.connect(_cleanup)
    # wait() 超时后到连接信号前，线程也可能已经退出。
    if not thread.isRunning():
        _cleanup()


def _wait_for_thread(thread: QThread, timeout_ms: int) -> None:
    if QApplication.platformName() == "offscreen":
        timeout_ms = 0
    if not thread.wait(timeout_ms):
        thread.setParent(None)
        _retain_thread_until_finished(thread)


def _quit_when_threads_finish() -> None:
    """退出前继续处理 Qt 事件，让超时的后台线程完成清理。"""
    if _RETAINED_THREADS:
        QTimer.singleShot(100, _quit_when_threads_finish)
    else:
        QApplication.quit()


class _UpdateCheckWorker(QThread):
    finished_ok = Signal(object)
    failed = Signal(str)

    def __init__(self, github_mirror: str = "", *, force_api_verify: bool = False) -> None:
        super().__init__()
        self._github_mirror = github_mirror
        self._force_api_verify = force_api_verify
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self) -> None:
        try:
            res = check_for_updates(
                github_mirror=self._github_mirror,
                force_api_verify=self._force_api_verify,
                cancel_event=self._cancel_event,
            )
            if not self._cancel_event.is_set():
                self.finished_ok.emit(res)
        except Exception as exc:
            if not self._cancel_event.is_set():
                self.failed.emit(str(exc))


class _UpdateDownloadWorker(QThread):
    progress = Signal(object, object, str)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, info: UpdateInfo, github_mirror: str = "") -> None:
        super().__init__()
        self._info = info
        self._github_mirror = github_mirror
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self) -> None:
        try:
            path = download_update_asset(
                self._info.selected_asset,
                version=self._info.version,
                github_mirror=self._github_mirror,
                progress_cb=lambda cur, tot, msg: self.progress.emit(cur, tot, msg),
                cancel_event=self._cancel_event,
            )
            if not self._cancel_event.is_set():
                self.finished_ok.emit(str(path))
        except Exception as exc:
            if not self._cancel_event.is_set():
                self.failed.emit(str(exc))


def _format_update_size(num_bytes: int, *, zero_as_unknown: bool = True) -> str:
    if num_bytes < 0 or (num_bytes == 0 and zero_as_unknown):
        return "未知大小"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_INLINE_BOLD_RE = re.compile(r"\*\*([^*\n]+)\*\*")


def _format_inline_markdown(text: str) -> str:
    """将单行文本安全转义后，把 `code` 与 **bold** 转为干净的 Qt 富文本标签。"""
    escaped = html.escape(text, quote=True)
    code_tokens: list[str] = []

    def _hold_code(match: re.Match[str]) -> str:
        idx = len(code_tokens)
        code_tokens.append(
            "<span style='font-family:Consolas,\"Cascadia Mono\",monospace;"
            "background:#e2e8f0;color:#0f172a;font-size:12px;'>"
            f"&nbsp;{match.group(1)}&nbsp;</span>"
        )
        return f"\x00CODE{idx}\x00"

    held = _INLINE_CODE_RE.sub(_hold_code, escaped)
    held = _INLINE_BOLD_RE.sub(r"<b style='color:#0f172a;'>\1</b>", held)
    for idx, token_html in enumerate(code_tokens):
        held = held.replace(f"\x00CODE{idx}\x00", token_html)
    return held


def render_release_notes_html(raw_notes: str) -> str:
    """将 Markdown 风格的更新日志渲染为结构清晰、紧凑易读的只读富文本 HTML。"""
    text = (raw_notes or "").strip() or "常规功能优化与问题修复。"
    parts: list[str] = []

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue

        m_head = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m_head:
            parts.append(
                "<div style='font-size:13.5px;font-weight:600;color:#0f172a;"
                "margin:10px 0 4px 0;'>"
                f"{_format_inline_markdown(m_head.group(2).strip())}</div>"
            )
            continue

        m_bullet = re.match(r"^(\s*)[-*•]\s+(.+)$", raw_line)
        if m_bullet:
            indent = len(m_bullet.group(1).expandtabs(2))
            item_body = _format_inline_markdown(m_bullet.group(2).strip())
            if indent >= 2:
                parts.append(
                    "<div style='margin:2px 0 3px 16px;color:#475569;font-size:12.5px;'>"
                    "<span style='color:#94a3b8;'>▪</span>&nbsp;&nbsp;"
                    f"{item_body}</div>"
                )
            else:
                top_margin = "8px" if parts else "0px"
                parts.append(
                    f"<div style='margin:{top_margin} 0 3px 0;color:#1e293b;font-size:13px;'>"
                    "<span style='color:#2563eb;font-weight:700;'>●</span>&nbsp;&nbsp;"
                    f"{item_body}</div>"
                )
            continue

        parts.append(
            f"<div style='margin:4px 0;color:#334155;font-size:13px;'>{_format_inline_markdown(stripped)}</div>"
        )

    body = "".join(parts)
    return (
        "<html><body style='margin:0;padding:0;font-family:\"Microsoft YaHei UI\","
        "\"Segoe UI\",sans-serif;font-size:13px;line-height:1.48;color:#334155;'>"
        f"{body}</body></html>"
    )


class UpdateDialog(QDialog):
    """发现新版本弹窗：展示更新日志、下载安装包并拉起静默升级。"""

    skip_requested = Signal(str)
    install_ready = Signal()

    def __init__(
        self,
        info: UpdateInfo,
        github_mirror: str = "",
        parent: QWidget | None = None,
        get_worker_pid: Callable[[], int] | None = None,
    ) -> None:
        super().__init__(parent)
        self._info = info
        self._get_worker_pid = get_worker_pid
        self._github_mirror = github_mirror
        self._dl_worker: _UpdateDownloadWorker | None = None
        self._download_generation = 0
        self._cancelled = False
        self._speed_sample_time = 0.0
        self._speed_sample_bytes = 0
        self._speed_text = ""

        self.setWindowTitle(f"发现新版本 v{info.version}")
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        asset = info.selected_asset
        pkg_label = "轻量增量安装包" if asset.kind == "patch" else "完整安装包"
        title = QLabel(
            f"科研论文双语翻译工具 已有新版本：v{APP_VERSION}  →  v{info.version}",
            self,
        )
        title.setStyleSheet("font-size: 15px; font-weight: 600; color: #0f172a;")
        layout.addWidget(title)

        sub = QLabel(
            f"更新包：{asset.name}（{pkg_label}，{_format_update_size(asset.size)}）· 升级会自动保留本地 API 配置与专业术语表",
            self,
        )
        sub.setStyleSheet("color: #475569; font-size: 12px;")
        sub.setWordWrap(True)
        layout.addWidget(sub)

        self.notes_box = QTextBrowser(self)
        self.notes_box.setReadOnly(True)
        self.notes_box.setOpenLinks(False)
        self.notes_box.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.notes_box.setMinimumHeight(200)
        self.notes_box.document().setDocumentMargin(10)
        self.notes_box.setStyleSheet(
            "QTextBrowser {"
            "  background: #f8fafc;"
            "  border: 1px solid #e2e8f0;"
            "  border-radius: 8px;"
            "  color: #334155;"
            "}"
        )
        self.notes_box.setHtml(render_release_notes_html(info.notes))
        layout.addWidget(self.notes_box)

        self.status_label = QLabel("", self)
        self.status_label.setStyleSheet("color: #1f6feb; font-size: 12px;")
        self.status_label.setVisible(False)
        layout.addWidget(self.status_label)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        layout.addWidget(self.progress_bar)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)

        self.skip_btn = QPushButton("跳过此版本", self)
        self.skip_btn.clicked.connect(self._on_skip)
        btn_row.addWidget(self.skip_btn)

        self.open_page_btn = QPushButton("打开 Release 页", self)
        self.open_page_btn.clicked.connect(self._on_open_release_page)
        btn_row.addWidget(self.open_page_btn)

        btn_row.addStretch(1)

        self.later_btn = QPushButton("稍后再说", self)
        self.later_btn.clicked.connect(self.reject)
        btn_row.addWidget(self.later_btn)

        self.action_btn = QPushButton("立即下载并安装", self)
        self.action_btn.setObjectName("primaryBtn")
        self.action_btn.clicked.connect(self._on_primary_clicked)
        btn_row.addWidget(self.action_btn)

        layout.addLayout(btn_row)

    def _on_open_release_page(self) -> None:
        if is_trusted_release_url(self._info.release_url):
            QDesktopServices.openUrl(QUrl(self._info.release_url))

    def _cancel_active_download(self) -> None:
        self._cancelled = True
        self._download_generation += 1
        worker = self._dl_worker
        if worker is not None:
            worker.cancel()
            try:
                worker.progress.disconnect()
                worker.finished_ok.disconnect()
                worker.failed.disconnect()
            except Exception:
                pass
            self._dl_worker = None

    def _on_skip(self) -> None:
        self.skip_requested.emit(self._info.version)
        self.reject()

    def _on_primary_clicked(self) -> None:
        if self._dl_worker is not None and self._dl_worker.isRunning():
            # 统一在主线程立即失效当前下载任务，彻底消除点取消后仍进入安装的竞态
            self._cancel_active_download()
            self._reset_after_error("已取消下载")
            return

        self._cancelled = False
        self._download_generation += 1
        gen = self._download_generation
        self._speed_sample_time = time.monotonic()
        self._speed_sample_bytes = 0
        self._speed_text = ""
        self.progress_bar.setVisible(True)
        self.progress_bar.setRange(0, 0)
        self.status_label.setVisible(True)
        self.status_label.setStyleSheet("color: #1f6feb; font-size: 12px;")
        self.status_label.setText("正在准备下载安装包...")
        self.action_btn.setText("取消下载")
        self.skip_btn.setEnabled(False)
        self.later_btn.setEnabled(False)

        worker = _UpdateDownloadWorker(self._info, self._github_mirror)
        self._dl_worker = worker
        # 在启动前即登记引用并在 finished 时移除，消除 isRunning/connect 时序窗口
        _RETAINED_THREADS.append(worker)
        worker.finished.connect(
            lambda w=worker: _RETAINED_THREADS.remove(w) if w in _RETAINED_THREADS else None
        )
        worker.progress.connect(
            lambda cur, tot, msg, w=worker, g=gen: self._on_download_progress(w, g, cur, tot, msg)
        )
        worker.finished_ok.connect(
            lambda p, w=worker, g=gen: self._on_download_done(w, g, p)
        )
        worker.failed.connect(
            lambda err, w=worker, g=gen: self._on_download_failed(w, g, err)
        )
        worker.start()

    def _on_download_progress(
        self,
        worker: _UpdateDownloadWorker,
        generation: int,
        current: int,
        total: int,
        message: str,
    ) -> None:
        if self._cancelled or generation != self._download_generation or worker is not self._dl_worker:
            return
        now = time.monotonic()
        if current < self._speed_sample_bytes:
            self._speed_sample_time = now
            self._speed_sample_bytes = current
            self._speed_text = ""
        else:
            dt = now - self._speed_sample_time
            if dt >= 0.45:
                delta = current - self._speed_sample_bytes
                bps = delta / dt if dt > 0 else 0.0
                if bps >= 1024 * 1024:
                    self._speed_text = f" · {bps / (1024 * 1024):.1f} MB/s"
                elif bps > 0:
                    self._speed_text = f" · {bps / 1024:.0f} KB/s"
                self._speed_sample_time = now
                self._speed_sample_bytes = current

        speed_suffix = self._speed_text if current > 0 and (total <= 0 or current < total) else ""
        if total > 0:
            self.progress_bar.setRange(0, 100)
            pct = max(0, min(100, int(current * 100 / total)))
            self.progress_bar.setValue(pct)
            self.status_label.setText(
                f"{message} {_format_update_size(current, zero_as_unknown=False)} / {_format_update_size(total)} ({pct}%){speed_suffix}"
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.status_label.setText(
                f"{message} 已下载 {_format_update_size(current, zero_as_unknown=False)}{speed_suffix}"
            )

    def _on_download_done(
        self,
        worker: _UpdateDownloadWorker,
        generation: int,
        file_path_str: str,
    ) -> None:
        if (
            self._cancelled
            or generation != self._download_generation
            or worker is not self._dl_worker
            or worker.is_cancelled()
            or not self.isVisible()
        ):
            return
        self._dl_worker = None
        installer_path = Path(file_path_str)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.status_label.setStyleSheet("color: #15803d; font-size: 12px;")

        if can_auto_install():
            try:
                self.status_label.setText("校验通过，正在退出并启动静默安装...")
                # 下载阶段已完成 SHA-256 校验，PowerShell 脚本在退出等待后紧邻运行前还会再算一次，不阻塞 GUI 主线程
                launch_installer_after_exit(
                    installer_path,
                    expected_sha256=self._info.selected_asset.sha256,
                    verify_hash_now=False,
                    worker_pid=self._get_worker_pid() if self._get_worker_pid else 0,
                )
                self.accept()
                self.install_ready.emit()
                return
            except Exception as exc:
                self._reset_after_error(f"启动安装程序失败：{exc}")
                return

        self.status_label.setText(f"已下载并校验完成：{installer_path}")
        self.action_btn.setText("立即下载并安装")
        self.action_btn.setEnabled(True)
        self.skip_btn.setEnabled(True)
        self.later_btn.setEnabled(True)
        QMessageBox.information(
            self,
            "安装包已下载",
            f"当前为源码开发模式，已将安装包下载并校验至：\n{installer_path}\n\n可手动双击运行安装。",
        )

    def _on_download_failed(
        self,
        worker: _UpdateDownloadWorker,
        generation: int,
        err: str,
    ) -> None:
        if self._cancelled or generation != self._download_generation or worker is not self._dl_worker:
            return
        self._dl_worker = None
        self._reset_after_error(err)

    def _reset_after_error(self, err: str) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.status_label.setStyleSheet("color: #b91c1c; font-size: 12px;")
        self.status_label.setText(f"更新未完成：{err}")
        self.action_btn.setText("重试下载")
        self.action_btn.setEnabled(True)
        self.skip_btn.setEnabled(True)
        self.later_btn.setEnabled(True)

    def reject(self) -> None:  # type: ignore[override]
        self._cancel_active_download()
        super().reject()

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._cancel_active_download()
        super().closeEvent(event)


def apply_light_theme(app: QApplication) -> None:
    """锁定清晰浅色配色，防止 Windows 深色主题下 Qt 6 继承白色文字或深色控件块。"""
    app.setStyle("Fusion")
    try:
        hints = app.styleHints()
        if hasattr(hints, "setColorScheme") and hasattr(Qt, "ColorScheme"):
            hints.setColorScheme(Qt.ColorScheme.Light)
    except Exception:
        pass

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#f6f8fa"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#f6f8fa"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#6e7781"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#1f6feb"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#1f2328"))
    palette.setColor(QPalette.ColorRole.Link, QColor("#0969da"))
    palette.setColor(QPalette.ColorRole.Light, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Midlight, QColor("#e5e7eb"))
    palette.setColor(QPalette.ColorRole.Mid, QColor("#9ca3af"))
    palette.setColor(QPalette.ColorRole.Dark, QColor("#6b7280"))
    palette.setColor(QPalette.ColorRole.Shadow, QColor("#4b5563"))

    disabled_text = QColor("#8c959f")
    disabled_bg = QColor("#f3f4f6")
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled_text)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, disabled_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, disabled_bg)
    app.setPalette(palette)


@contextmanager
def _atomic_output(target: Path) -> Iterator[Path]:
    """先关闭同目录临时文件句柄，允许 Windows 下的写入方重新打开并替换文件。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".tmp", delete=False) as f:
        temp_path = Path(f.name)
    try:
        yield temp_path
        os.replace(temp_path, target)
    finally:
        temp_path.unlink(missing_ok=True)


def _ensure_spin_arrow_icons() -> tuple[str, str, str, str]:
    """生成 QSpinBox 上下箭头透明 PNG 图标（正常/禁用态），避免 Qt 样式表下箭头消失且不依赖 QtSvg。"""
    specs = (
        ("spin_up_v1.png", True, "#374151"),
        ("spin_down_v1.png", False, "#374151"),
        ("spin_up_disabled_v1.png", True, "#9ca3af"),
        ("spin_down_disabled_v1.png", False, "#9ca3af"),
    )
    cache_dirs = (
        get_default_data_dir() / "ui_cache",
        Path(tempfile.gettempdir()) / "paper_translator_ui_cache",
    )
    for cache_dir in cache_dirs:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            paths: list[str] = []
            for filename, is_up, color_hex in specs:
                out_path = cache_dir / filename
                if not out_path.is_file() or QPixmap(str(out_path)).isNull():
                    pm = QPixmap(16, 16)
                    pm.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(pm)
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(color_hex))
                    if is_up:
                        poly = QPolygon([QPoint(8, 4), QPoint(13, 11), QPoint(3, 11)])
                    else:
                        poly = QPolygon([QPoint(3, 5), QPoint(13, 5), QPoint(8, 12)])
                    painter.drawPolygon(poly)
                    painter.end()
                    with _atomic_output(out_path) as temp_path:
                        if not pm.save(str(temp_path), "PNG"):
                            raise OSError(f"无法写入图标文件: {out_path}")
                paths.append(out_path.as_posix())
            return paths[0], paths[1], paths[2], paths[3]
        except OSError:
            continue
    return "", "", "", ""


def open_path_in_os(path: Path) -> None:
    """使用系统默认程序打开文件或目录。"""
    if not path.exists():
        return
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


@dataclass(frozen=True, repr=False)
class _ApiRequestContext:
    sequence: int
    revision: int
    fingerprint: tuple[str, str, str, str, str]


class MainWindow(QMainWindow):
    """论文双语翻译桌面主界面。"""

    bridge_job_received = Signal(object)
    connection_tested = Signal(object, bool, str)
    models_fetched = Signal(object, bool, list, str, bool)

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"科研论文双语翻译工具 v{APP_VERSION}")
        self.resize(1320, 900)
        for icon_name in ("app_icon.ico", "app_icon.png"):
            icon_path = ASSETS_DIR / icon_name
            if icon_path.is_file():
                self.setWindowIcon(QIcon(str(icon_path)))
                break

        self.config: AppConfig = load_config()
        self._loading_config = False
        self._active_batch_config: AppConfig | None = None
        self._models_fetch_seq: int = 0
        self._connection_test_seq = 0
        self._api_revision = 0
        self.history_store: HistoryStore | None = None
        self._history_init_error: str = ""
        try:
            self.history_store = HistoryStore()
        except (sqlite3.Error, OSError) as exc:
            self._history_init_error = str(exc)
        self.history_items: list[TranslationHistoryItem] = []
        self.tasks: list[QueueTask] = []
        self._tasks_lock = threading.Lock()
        self._worker: QueueWorkerThread | None = None

        self.zotero_papers: list[LibraryPaper] = []
        self.mendeley_papers: list[LibraryPaper] = []
        self.current_glossary_path: Path | None = None
        self._simple_logs: list[str] = []
        self._raw_logs: list[str] = []
        self._task_start_monotonic: float | None = None
        self._progress_stage_text: str = "等待开始"
        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._refresh_progress_label)

        self.bridge_store = BridgeJobStore()
        self.bridge_server: LocalBridgeServer | None = None
        self._shutting_down = False
        self._force_quit = False
        self._tray: QSystemTrayIcon | None = None
        self._update_worker: _UpdateCheckWorker | None = None
        self._update_check_silent = False
        self._update_dialog: UpdateDialog | None = None

        self.bridge_job_received.connect(self._on_bridge_job_received)
        self.connection_tested.connect(self._on_connection_tested)
        self.models_fetched.connect(self._on_models_fetched)

        self._build_ui()
        self._load_config_to_ui()
        self._setup_tray()
        self._refresh_glossary_list()
        self._refresh_history_table()
        self._start_bridge_if_enabled()

        if (
            self.config.auto_check_update
            and not os.environ.get("PYTEST_CURRENT_TEST")
            and os.environ.get("QT_QPA_PLATFORM", "").lower() != "offscreen"
        ):
            QTimer.singleShot(2500, lambda: self.check_updates(silent=True))

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)

        self.tabs.addTab(self._build_queue_tab(), "1. 翻译队列")
        self.tabs.addTab(self._build_library_tab(), "2. Zotero / Mendeley 导入")
        self.tabs.addTab(self._build_glossary_tab(), "3. 专业术语表")
        self.tabs.addTab(self._build_settings_tab(), "4. 模型接口与设置")
        self.tabs.addTab(self._build_history_tab(), "5. 翻译历史")

        corner_box = QWidget(self)
        corner_layout = QHBoxLayout(corner_box)
        corner_layout.setContentsMargins(0, 2, 8, 2)
        corner_layout.setSpacing(6)
        self.btn_check_update = QPushButton("检查更新", corner_box)
        self.btn_check_update.setToolTip(f"检查 GitHub Releases 最新版本（当前 v{APP_VERSION}）")
        self.btn_check_update.clicked.connect(lambda: self.check_updates(silent=False))
        corner_layout.addWidget(self.btn_check_update)
        self.tabs.setCornerWidget(corner_box, Qt.Corner.TopRightCorner)

        self.status_bar = QStatusBar()
        self.setStatusBar(self.status_bar)
        self.engine_status_label = QLabel("当前翻译引擎：未配置")
        self.status_bar.addWidget(self.engine_status_label)
        self.bridge_status_label = QLabel("Zotero 桥接：未启动")
        self.status_bar.addPermanentWidget(self.bridge_status_label)

        up_icon, down_icon, up_dis_icon, down_dis_icon = _ensure_spin_arrow_icons()
        spin_arrow_qss = ""
        if up_icon and down_icon:
            spin_arrow_qss = f"""
            QSpinBox::up-arrow {{
                image: url("{up_icon}");
                width: 10px;
                height: 10px;
            }}
            QSpinBox::down-arrow {{
                image: url("{down_icon}");
                width: 10px;
                height: 10px;
            }}
            QSpinBox::up-arrow:disabled {{
                image: url("{up_dis_icon}");
            }}
            QSpinBox::down-arrow:disabled {{
                image: url("{down_dis_icon}");
            }}
            """

        self.setStyleSheet(
            """
            QWidget {
                color: #1f2328;
            }
            QMainWindow, QDialog, QMessageBox {
                background-color: #f6f8fa;
                color: #1f2328;
            }
            QTabWidget::pane {
                border: 1px solid #d0d7de;
                background-color: #f6f8fa;
                top: -1px;
            }
            QTabBar::tab {
                background-color: #eaeef2;
                color: #374151;
                border: 1px solid #d0d7de;
                border-bottom: none;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
                padding: 7px 14px;
                margin-right: 2px;
            }
            QTabBar::tab:selected {
                background-color: #ffffff;
                color: #1f2328;
                font-weight: 600;
            }
            QTabBar::tab:hover:!selected {
                background-color: #e2e8f0;
            }
            QGroupBox {
                font-weight: 600;
                color: #1f2328;
                border: 1px solid #d0d7de;
                border-radius: 6px;
                margin-top: 10px;
                padding-top: 12px;
                background-color: #ffffff;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                left: 10px;
                padding: 0 4px;
                color: #1f2328;
            }
            QLabel {
                color: #1f2328;
                background-color: transparent;
            }
            QCheckBox {
                color: #1f2328;
                spacing: 6px;
            }
            QCheckBox:disabled, QLabel:disabled {
                color: #8c959f;
            }
            QLineEdit, QComboBox {
                background-color: #ffffff;
                color: #1f2328;
                border: 1px solid #c8d1da;
                border-radius: 4px;
                padding: 4px 8px;
                selection-background-color: #1f6feb;
                selection-color: #ffffff;
            }
            QSpinBox {
                background-color: #ffffff;
                color: #1f2328;
                border: 1px solid #c8d1da;
                border-radius: 4px;
                padding: 4px 24px 4px 8px;
                min-height: 22px;
                selection-background-color: #1f6feb;
                selection-color: #ffffff;
            }
            QSpinBox::up-button {
                subcontrol-origin: border;
                subcontrol-position: top right;
                width: 20px;
                border-left: 1px solid #d0d7de;
                border-bottom: 1px solid #e5e7eb;
                border-top-right-radius: 4px;
                background-color: #f6f8fa;
            }
            QSpinBox::down-button {
                subcontrol-origin: border;
                subcontrol-position: bottom right;
                width: 20px;
                border-left: 1px solid #d0d7de;
                border-bottom-right-radius: 4px;
                background-color: #f6f8fa;
            }
            QSpinBox::up-button:hover, QSpinBox::down-button:hover {
                background-color: #e8eef5;
            }
            QSpinBox::up-button:pressed, QSpinBox::down-button:pressed {
                background-color: #dbeafe;
            }
            QSpinBox::up-button:disabled, QSpinBox::down-button:disabled {
                background-color: #f3f4f6;
                border-left-color: #d8dee4;
            }
            QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
                background-color: #f3f4f6;
                color: #8c959f;
                border-color: #d8dee4;
            }"""
            + spin_arrow_qss
            + """
            QComboBox QAbstractItemView {
                background-color: #ffffff;
                color: #1f2328;
                selection-background-color: #dbeafe;
                selection-color: #1f2328;
                border: 1px solid #c8d1da;
            }
            QPushButton {
                padding: 6px 12px;
                border-radius: 5px;
                border: 1px solid #c8d1da;
                background-color: #ffffff;
                color: #1f2328;
            }
            QPushButton:hover { background-color: #eef2f6; }
            QPushButton:disabled {
                background-color: #f3f4f6;
                color: #8c959f;
                border-color: #d8dee4;
            }
            QPushButton#primaryBtn {
                background-color: #1f6feb;
                color: #ffffff;
                border: 1px solid #1f6feb;
                font-weight: 600;
            }
            QPushButton#primaryBtn:hover { background-color: #195cc7; }
            QPushButton#primaryBtn:disabled {
                background-color: #93c5fd;
                border-color: #93c5fd;
                color: #ffffff;
            }
            QPushButton#dangerBtn {
                background-color: #cf222e;
                color: #ffffff;
                border: 1px solid #cf222e;
            }
            QPushButton#dangerBtn:hover { background-color: #a40e26; }
            QTableWidget, QListWidget, QPlainTextEdit {
                background-color: #ffffff;
                color: #1f2328;
                border: 1px solid #d0d7de;
                border-radius: 5px;
                gridline-color: #e5e7eb;
                selection-background-color: #dbeafe;
                selection-color: #1f2328;
            }
            QHeaderView::section {
                background-color: #f3f4f6;
                color: #1f2328;
                padding: 5px 8px;
                border: none;
                border-right: 1px solid #d0d7de;
                border-bottom: 1px solid #d0d7de;
                font-weight: 600;
            }
            QStatusBar {
                background-color: #f6f8fa;
                color: #374151;
                border-top: 1px solid #d0d7de;
            }
            QMenu {
                background-color: #ffffff;
                color: #1f2328;
                border: 1px solid #d0d7de;
            }
            QMenu::item:selected {
                background-color: #dbeafe;
                color: #1f2328;
            }
            QProgressBar {
                background-color: #e5e7eb;
                color: #1f2328;
                border: 1px solid #d0d7de;
                border-radius: 4px;
                text-align: center;
            }
            QProgressBar::chunk {
                background-color: #1f6feb;
                border-radius: 3px;
            }
            QLabel#tipBanner {
                background-color: #eef5ff;
                border: 1px solid #b6d4fe;
                border-left: 4px solid #1f6feb;
                border-radius: 6px;
                padding: 10px 14px;
                color: #1f2937;
                font-size: 13.5px;
            }
            """
        )

    def _build_queue_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        # 顶部工具条
        top_bar = QHBoxLayout()
        btn_add_files = QPushButton("添加 PDF 文件")
        btn_add_files.clicked.connect(self._on_add_files)
        btn_add_folder = QPushButton("添加文件夹")
        btn_add_folder.clicked.connect(self._on_add_folder)
        btn_remove = QPushButton("删除选中")
        btn_remove.clicked.connect(self._on_remove_selected)
        btn_clear_all = QPushButton("清空列表")
        btn_clear_all.clicked.connect(self._on_clear_all_tasks)
        btn_retry = QPushButton("重试失败/选中")
        btn_retry.clicked.connect(self._on_retry_tasks)

        self.btn_start = QPushButton("开始翻译队列")
        self.btn_start.setObjectName("primaryBtn")
        self.btn_start.clicked.connect(self._start_queue)

        self.btn_stop = QPushButton("中止当前")
        self.btn_stop.setObjectName("dangerBtn")
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self._stop_queue)

        btn_open_source = QPushButton("打开原版 PDF")
        btn_open_source.clicked.connect(self._on_open_selected_source)
        btn_open_result = QPushButton("打开双语 PDF")
        btn_open_result.clicked.connect(self._on_open_selected_result)
        btn_open_dir = QPushButton("打开所在目录")
        btn_open_dir.clicked.connect(self._on_open_selected_dir)

        for widget in (
            btn_add_files,
            btn_add_folder,
            btn_remove,
            btn_clear_all,
            btn_retry,
        ):
            top_bar.addWidget(widget)
        top_bar.addStretch()
        for widget in (btn_open_source, btn_open_result, btn_open_dir, self.btn_stop, self.btn_start):
            top_bar.addWidget(widget)
        layout.addLayout(top_bar)

        # 参数快速栏
        opts_box = QGroupBox("翻译参数（支持直接把 PDF 或文件夹拖到下方列表）")
        opts_layout = QVBoxLayout(opts_box)

        row1 = QHBoxLayout()
        row1.addWidget(QLabel("输出目录："))
        self.edit_output_dir = QLineEdit()
        self.edit_output_dir.setPlaceholderText("留空则直接输出到原 PDF 同目录")
        btn_choose_out = QPushButton("选择...")
        btn_choose_out.clicked.connect(self._on_choose_output_dir)
        self.chk_mendeley_watch = QCheckBox("输出到 Mendeley 双语导出目录")
        self.chk_mendeley_watch.toggled.connect(self._save_ui_to_config)
        row1.addWidget(self.edit_output_dir, 1)
        row1.addWidget(btn_choose_out)
        row1.addWidget(self.chk_mendeley_watch)
        opts_layout.addLayout(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("源语言："))
        self.combo_lang_in = QComboBox()
        for label, code in LANGUAGE_OPTIONS:
            self.combo_lang_in.addItem(label, code)
        self.combo_lang_in.setMinimumWidth(96)

        row2.addWidget(self.combo_lang_in)
        row2.addWidget(QLabel("目标语言："))
        self.combo_lang_out = QComboBox()
        for label, code in LANGUAGE_OPTIONS:
            self.combo_lang_out.addItem(label, code)
        self.combo_lang_out.setMinimumWidth(96)
        row2.addWidget(self.combo_lang_out)

        row2.addWidget(QLabel("页码范围："))
        self.edit_pages = QLineEdit()
        self.edit_pages.setPlaceholderText("留空翻全文，如 1-3,5")
        self.edit_pages.setFixedWidth(150)
        row2.addWidget(self.edit_pages)

        row2.addWidget(QLabel("双语版式："))
        self.combo_dual_mode = QComboBox()
        self.combo_dual_mode.addItem("左右并排对照（推荐）", "side_by_side")
        self.combo_dual_mode.addItem("逐页交替对照", "alternating")
        row2.addWidget(self.combo_dual_mode)
        row2.addStretch()
        opts_layout.addLayout(row2)

        row3 = QHBoxLayout()
        self.chk_keep_dual = QCheckBox("输出双语版")
        self.chk_keep_mono = QCheckBox("输出纯中文版")
        self.chk_skip_existing = QCheckBox("跳过已翻译")
        self.chk_split_short_lines = QCheckBox("短行分段（修列表/参考文献粘连）")
        self.chk_split_short_lines.setToolTip(
            "开启 --split-short-lines，遇到末行较短的参考文献或列表项自动独立分段。"
        )
        self.chk_disable_rich_text = QCheckBox("防断词模式（推荐）")
        self.chk_disable_rich_text.setToolTip(
            "开启 --disable-rich-text-translate，避免英文单词被富文本标签拆碎错位（如 Sp...eed）。"
        )
        self.chk_auto_extract_glossary = QCheckBox("自动提取术语(较慢)")
        self.chk_skip_references = QCheckBox("跳过参考文献与页眉（保留原文）")
        self.chk_auto_extract_glossary.setToolTip(
            "默认关闭以大幅提速；勾选后会在翻译前先调用大模型扫描全文提取术语，耗时与费用会翻倍。"
            "关闭不影响你手动勾选的 CSV 专业术语表。"
        )
        for chk in (
            self.chk_keep_dual,
            self.chk_keep_mono,
            self.chk_skip_existing,
            self.chk_split_short_lines,
            self.chk_disable_rich_text,
            self.chk_auto_extract_glossary,
            self.chk_skip_references,
        ):
            row3.addWidget(chk)
        row3.addStretch()
        opts_layout.addLayout(row3)
        layout.addWidget(opts_box)

        # 中下分割：队列 + 日志
        splitter = QSplitter(Qt.Orientation.Vertical)

        self.queue_table = DropQueueTable()
        self.queue_table.setColumnCount(5)
        self.queue_table.setHorizontalHeaderLabels(
            ["来源", "论文文件名", "状态", "产出文件", "源文件路径"]
        )
        self.queue_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.queue_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.queue_table.setWordWrap(False)
        self.queue_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        q_header = self.queue_table.horizontalHeader()
        q_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        q_header.setStretchLastSection(True)
        q_header.setMinimumSectionSize(60)
        self.queue_table.setColumnWidth(0, 92)
        self.queue_table.setColumnWidth(1, 340)
        self.queue_table.setColumnWidth(2, 90)
        self.queue_table.setColumnWidth(3, 320)
        self.queue_table.setColumnWidth(4, 380)
        self.queue_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.queue_table.customContextMenuRequested.connect(self._on_queue_context_menu)
        self.queue_table.paths_dropped.connect(self._enqueue_dropped_paths)
        self.queue_table.delete_pressed.connect(self._on_remove_selected)
        self.queue_table.cellDoubleClicked.connect(self._on_queue_double_click)
        splitter.addWidget(self.queue_table)

        log_container = QWidget()
        log_layout = QVBoxLayout(log_container)
        log_layout.setContentsMargins(0, 0, 0, 0)
        log_header = QHBoxLayout()
        self.progress_label = QLabel("翻译进度：等待开始")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(180)
        self.chk_show_raw_log = QCheckBox("显示详细底层日志")
        self.chk_show_raw_log.toggled.connect(self._render_log_view)
        btn_clear_log = QPushButton("清空日志")
        btn_clear_log.clicked.connect(self._clear_logs)
        log_header.addWidget(self.progress_label, 1)
        log_header.addWidget(self.progress_bar)
        log_header.addWidget(self.chk_show_raw_log)
        log_header.addWidget(btn_clear_log)
        log_layout.addLayout(log_header)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(2000)
        self.log_view.setMinimumHeight(240)
        log_layout.addWidget(self.log_view)
        splitter.addWidget(log_container)
        splitter.setSizes([320, 340])

        layout.addWidget(splitter, 1)
        return page

    def _build_library_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        sub_tabs = QTabWidget()

        # --- Zotero 子页 ---
        z_page = QWidget()
        z_layout = QVBoxLayout(z_page)

        z_tip = QLabel(
            "<div style='line-height: 1.6;'>"
            "<b>方式 A（推荐）：</b>在 Zotero（支持 7～10）「工具 → 插件 → 齿轮 → Install Add-on From File」安装 "
            "<b>paper-translator-zotero7.xpi</b>，右键论文即可一键翻译并自动挂回附件。<br>"
            "<b>方式 B：</b>下方只读扫描 Zotero 文献库，按分类批量勾选加入翻译队列。"
            "</div>"
        )
        z_tip.setObjectName("tipBanner")
        z_tip.setTextFormat(Qt.TextFormat.RichText)
        z_tip.setWordWrap(True)
        z_layout.addWidget(z_tip)

        z_bar = QHBoxLayout()
        z_bar.addWidget(QLabel("Zotero 数据目录："))
        self.edit_zotero_dir = QLineEdit()
        self.edit_zotero_dir.setPlaceholderText("点击“自动检测”或手动选择包含 zotero.sqlite 的目录")
        btn_z_detect = QPushButton("自动检测")
        btn_z_detect.clicked.connect(self._on_detect_zotero_dir)
        btn_z_browse = QPushButton("选择目录")
        btn_z_browse.clicked.connect(self._on_choose_zotero_dir)
        btn_z_scan = QPushButton("扫描 Zotero 文献库")
        btn_z_scan.setObjectName("primaryBtn")
        btn_z_scan.clicked.connect(self._on_scan_zotero)
        btn_z_plugin = QPushButton("打开 Zotero 插件包目录 (.xpi)")
        btn_z_plugin.clicked.connect(self._on_open_zotero_plugin_dir)
        z_bar.addWidget(self.edit_zotero_dir, 1)
        z_bar.addWidget(btn_z_detect)
        z_bar.addWidget(btn_z_browse)
        z_bar.addWidget(btn_z_scan)
        z_bar.addWidget(btn_z_plugin)
        z_layout.addLayout(z_bar)

        z_filter_bar = QHBoxLayout()
        z_filter_bar.addWidget(QLabel("分类筛选："))
        self.combo_z_collection = QComboBox()
        self.combo_z_collection.addItem("全部分类")
        self.combo_z_collection.currentTextChanged.connect(self._render_zotero_table)
        z_filter_bar.addWidget(self.combo_z_collection)

        z_filter_bar.addWidget(QLabel("关键词："))
        self.edit_z_search = QLineEdit()
        self.edit_z_search.setPlaceholderText("按标题或文件名过滤")
        self.edit_z_search.textChanged.connect(self._render_zotero_table)
        z_filter_bar.addWidget(self.edit_z_search, 1)

        btn_z_add = QPushButton("选中论文加入翻译队列")
        btn_z_add.setObjectName("primaryBtn")
        btn_z_add.clicked.connect(self._on_add_zotero_selected)
        z_filter_bar.addWidget(btn_z_add)
        z_layout.addLayout(z_filter_bar)

        self.zotero_table = QTableWidget()
        self.zotero_table.setColumnCount(4)
        self.zotero_table.setHorizontalHeaderLabels(["分类", "文献标题", "大小(MB)", "PDF 路径"])
        self.zotero_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.zotero_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.zotero_table.setWordWrap(False)
        self.zotero_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        z_header = self.zotero_table.horizontalHeader()
        z_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        z_header.setStretchLastSection(True)
        self.zotero_table.setColumnWidth(0, 140)
        self.zotero_table.setColumnWidth(1, 380)
        self.zotero_table.setColumnWidth(2, 85)
        self.zotero_table.setColumnWidth(3, 360)
        self.zotero_table.cellDoubleClicked.connect(
            lambda r, c: self._on_library_table_double_clicked(self.zotero_table, r, c)
        )
        z_layout.addWidget(self.zotero_table, 1)

        sub_tabs.addTab(z_page, "Zotero 文献库")

        # --- Mendeley 子页 ---
        m_page = QWidget()
        m_layout = QVBoxLayout(m_page)

        m_tip = QLabel(
            "<div style='line-height: 1.6;'>"
            "<b>使用步骤：</b><br>"
            "<b>1）</b>点击「扫描 Mendeley PDF」，勾选需要翻译的文献加入队列；<br>"
            "<b>2）</b>译文默认保存至<b>「Mendeley 双语导出目录」</b>，翻完可直接打开阅读或拖入 Mendeley。"
            "</div>"
        )
        m_tip.setObjectName("tipBanner")
        m_tip.setTextFormat(Qt.TextFormat.RichText)
        m_tip.setWordWrap(True)
        m_layout.addWidget(m_tip)

        m_bar1 = QHBoxLayout()
        m_bar1.addWidget(QLabel("Mendeley 本地 PDF 目录："))
        self.edit_mendeley_src = QLineEdit()
        self.edit_mendeley_src.setPlaceholderText("点击“自动检测”或手动选择 Mendeley 本地 PDF 目录")
        btn_m_detect = QPushButton("自动检测")
        btn_m_detect.clicked.connect(self._on_detect_mendeley_dirs)
        btn_m_src = QPushButton("选择目录")
        btn_m_src.clicked.connect(self._on_choose_mendeley_src)
        btn_m_scan = QPushButton("扫描 Mendeley PDF")
        btn_m_scan.setObjectName("primaryBtn")
        btn_m_scan.clicked.connect(self._on_scan_mendeley)
        m_bar1.addWidget(self.edit_mendeley_src, 1)
        m_bar1.addWidget(btn_m_detect)
        m_bar1.addWidget(btn_m_src)
        m_bar1.addWidget(btn_m_scan)
        m_layout.addLayout(m_bar1)

        m_bar2 = QHBoxLayout()
        m_bar2.addWidget(QLabel("Mendeley 双语导出目录："))
        self.edit_mendeley_watch = QLineEdit()
        self.edit_mendeley_watch.setPlaceholderText("默认导出到“文档\\Mendeley双语译文”")
        btn_m_watch = QPushButton("选择目录")
        btn_m_watch.clicked.connect(self._on_choose_mendeley_watch)
        btn_m_open_watch = QPushButton("打开导出目录")
        btn_m_open_watch.clicked.connect(self._on_open_mendeley_export_dir)
        m_bar2.addWidget(self.edit_mendeley_watch, 1)
        m_bar2.addWidget(btn_m_watch)
        m_bar2.addWidget(btn_m_open_watch)
        m_layout.addLayout(m_bar2)

        m_filter = QHBoxLayout()
        m_filter.addWidget(QLabel("关键词："))
        self.edit_m_search = QLineEdit()
        self.edit_m_search.setPlaceholderText("按文件名过滤")
        self.edit_m_search.textChanged.connect(self._render_mendeley_table)
        m_filter.addWidget(self.edit_m_search, 1)
        btn_m_add = QPushButton("选中论文加入翻译队列")
        btn_m_add.setObjectName("primaryBtn")
        btn_m_add.clicked.connect(self._on_add_mendeley_selected)
        m_filter.addWidget(btn_m_add)
        m_layout.addLayout(m_filter)

        self.mendeley_table = QTableWidget()
        self.mendeley_table.setColumnCount(4)
        self.mendeley_table.setHorizontalHeaderLabels(["子目录", "文献标题", "修改时间", "完整路径"])
        self.mendeley_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.mendeley_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.mendeley_table.setWordWrap(False)
        self.mendeley_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        m_header = self.mendeley_table.horizontalHeader()
        m_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        m_header.setStretchLastSection(True)
        self.mendeley_table.setColumnWidth(0, 140)
        self.mendeley_table.setColumnWidth(1, 340)
        self.mendeley_table.setColumnWidth(2, 140)
        self.mendeley_table.setColumnWidth(3, 360)
        self.mendeley_table.cellDoubleClicked.connect(
            lambda r, c: self._on_library_table_double_clicked(self.mendeley_table, r, c)
        )
        m_layout.addWidget(self.mendeley_table, 1)

        sub_tabs.addTab(m_page, "Mendeley 联动")

        layout.addWidget(sub_tabs)
        return page

    def _build_glossary_tab(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)

        left_box = QGroupBox("术语表文件（勾选后翻译自动生效）")
        left_layout = QVBoxLayout(left_box)
        self.glossary_list = QListWidget()
        self.glossary_list.currentItemChanged.connect(self._on_glossary_selected)
        left_layout.addWidget(self.glossary_list, 1)

        left_btns = QHBoxLayout()
        btn_new_g = QPushButton("新建")
        btn_new_g.clicked.connect(self._on_new_glossary)
        btn_import_g = QPushButton("导入 CSV")
        btn_import_g.clicked.connect(self._on_import_glossary)
        btn_del_g = QPushButton("删除")
        btn_del_g.clicked.connect(self._on_delete_glossary)
        left_btns.addWidget(btn_new_g)
        left_btns.addWidget(btn_import_g)
        left_btns.addWidget(btn_del_g)
        left_layout.addLayout(left_btns)

        right_box = QGroupBox("术语词条编辑")
        right_layout = QVBoxLayout(right_box)
        self.glossary_table = QTableWidget()
        self.glossary_table.setColumnCount(3)
        self.glossary_table.setWordWrap(False)
        self.glossary_table.setHorizontalHeaderLabels(["英文原词", "标准译名", "目标语言"])
        g_header = self.glossary_table.horizontalHeader()
        g_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        g_header.setStretchLastSection(True)
        self.glossary_table.setColumnWidth(0, 300)
        self.glossary_table.setColumnWidth(1, 300)
        self.glossary_table.setColumnWidth(2, 130)
        right_layout.addWidget(self.glossary_table, 1)

        right_btns = QHBoxLayout()
        btn_add_row = QPushButton("新增词条")
        btn_add_row.clicked.connect(self._on_add_glossary_row)
        btn_del_row = QPushButton("删除选中行")
        btn_del_row.clicked.connect(self._on_delete_glossary_row)
        btn_export_g = QPushButton("导出 CSV")
        btn_export_g.clicked.connect(self._on_export_glossary)
        btn_save_g = QPushButton("保存当前术语表")
        btn_save_g.setObjectName("primaryBtn")
        btn_save_g.clicked.connect(self._on_save_glossary)
        right_btns.addWidget(btn_add_row)
        right_btns.addWidget(btn_del_row)
        right_btns.addStretch()
        right_btns.addWidget(btn_export_g)
        right_btns.addWidget(btn_save_g)
        right_layout.addLayout(right_btns)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left_box)
        splitter.addWidget(right_box)
        splitter.setSizes([280, 740])
        layout.addWidget(splitter)
        return page

    def _build_settings_tab(self) -> QWidget:
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        page = QWidget()
        layout = QVBoxLayout(page)

        api_box = QGroupBox("翻译引擎与接口配置（各服务商独立保存 Key、模型与思考强度，切换互不覆盖）")
        api_layout = QVBoxLayout(api_box)

        self.api_mode_hint = QLabel("")
        self.api_mode_hint.setObjectName("tipBanner")
        self.api_mode_hint.setWordWrap(True)
        self.api_mode_hint.setVisible(False)
        api_layout.addWidget(self.api_mode_hint)

        prof_bar = QHBoxLayout()
        prof_bar.addWidget(QLabel("API 服务商 / 方案："))
        self.combo_profile = QComboBox()
        self.combo_profile.currentIndexChanged.connect(self._on_profile_changed)
        btn_new_prof = QPushButton("新建方案")
        btn_new_prof.clicked.connect(self._on_new_profile)
        btn_del_prof = QPushButton("删除当前方案")
        btn_del_prof.clicked.connect(self._on_delete_profile)
        prof_bar.addWidget(self.combo_profile, 1)
        prof_bar.addWidget(btn_new_prof)
        prof_bar.addWidget(btn_del_prof)
        api_layout.addLayout(prof_bar)

        form = QFormLayout()
        self.edit_prof_url = QLineEdit()
        self.edit_prof_url.setPlaceholderText("例如：https://api.deepseek.com/v1 或自定义 OpenAI / Anthropic 兼容地址")

        model_row = QHBoxLayout()
        self.combo_prof_model = QComboBox()
        self.combo_prof_model.setEditable(True)
        self.combo_prof_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.combo_prof_model.lineEdit().setPlaceholderText("可下拉选择推荐模型、手填或点右侧自动检测")
        self.btn_detect_models = QPushButton("自动检测模型")
        self.btn_detect_models.clicked.connect(lambda: self._on_detect_models(silent=False))
        model_row.addWidget(self.combo_prof_model, 1)
        model_row.addWidget(self.btn_detect_models)

        key_row = QHBoxLayout()
        self.edit_prof_key = QLineEdit()
        self.edit_prof_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.edit_prof_key.setPlaceholderText("填写当前服务商独立的 API Key，填完回车或失焦自动检测模型")
        self.edit_prof_key.textEdited.connect(self._on_api_key_text_edited)
        self.edit_prof_key.editingFinished.connect(self._on_key_editing_finished)
        self.btn_toggle_key = QPushButton("显示")
        self.btn_toggle_key.setCheckable(True)
        self.btn_toggle_key.toggled.connect(self._on_toggle_key_visibility)
        key_row.addWidget(self.edit_prof_key, 1)
        key_row.addWidget(self.btn_toggle_key)

        self.edit_prof_env = QLineEdit()
        self.edit_prof_env.setPlaceholderText("可选，如 DEEPSEEK_API_KEY / ANTHROPIC_API_KEY")
        for edit in (self.edit_prof_url, self.edit_prof_key, self.edit_prof_env):
            edit.textChanged.connect(self._invalidate_api_requests)

        self.combo_reasoning_effort = QComboBox()
        for code, label in REASONING_EFFORT_OPTIONS:
            self.combo_reasoning_effort.addItem(label, code)
        self.combo_reasoning_effort.setToolTip(
            "控制推理模型的思考强度；不支持该参数的模型会自动兼容回退，不报 400 错误"
        )

        perf_row = QHBoxLayout()
        self.spin_qps = QSpinBox()
        self.spin_qps.setRange(1, 60)
        self.spin_qps.setValue(15)
        self.spin_qps.setMinimumWidth(82)
        self.spin_qps.setToolTip(
            "同时发起的翻译请求并发数，越大越快（默认 15；Gemini 免费层设为 1 时自动启用 15 RPM 平滑限速）"
        )
        self.spin_timeout = QSpinBox()
        self.spin_timeout.setRange(10, 300)
        self.spin_timeout.setValue(90)
        self.spin_timeout.setSuffix(" 秒")
        self.spin_timeout.setMinimumWidth(104)
        self.spin_timeout.setToolTip("单次翻译请求的读取超时时间（默认 90 秒）")
        perf_row.addWidget(QLabel("并发 QPS："))
        perf_row.addWidget(self.spin_qps)
        perf_row.addSpacing(16)
        perf_row.addWidget(QLabel("单次请求超时："))
        perf_row.addWidget(self.spin_timeout)
        perf_row.addStretch()

        form.addRow("Base URL：", self.edit_prof_url)
        form.addRow("API Key：", key_row)
        form.addRow("模型名：", model_row)
        form.addRow("思考强度：", self.combo_reasoning_effort)
        form.addRow("并发与超时：", perf_row)
        form.addRow("备用环境变量：", self.edit_prof_env)
        api_layout.addLayout(form)

        self._default_api_hint = (
            "各服务商独立保存 Key、模型与思考强度，已填 Key 会在下拉框标注 ✓ 已配 Key；支持 OpenAI 兼容与 Anthropic 原生协议。"
        )
        self.api_status_hint = QLabel(self._default_api_hint)
        self.api_status_hint.setStyleSheet("color: #57606a; font-size: 12px;")
        self.api_status_hint.setWordWrap(True)
        api_layout.addWidget(self.api_status_hint)

        api_btns = QHBoxLayout()
        self.btn_test_api = QPushButton("测试接口连通性")
        self.btn_test_api.clicked.connect(self._on_test_api)
        btn_save_cfg = QPushButton("保存全部配置")
        btn_save_cfg.setObjectName("primaryBtn")
        btn_save_cfg.clicked.connect(self._on_save_settings_clicked)
        api_btns.addWidget(self.btn_test_api)
        api_btns.addStretch()
        api_btns.addWidget(btn_save_cfg)
        api_layout.addLayout(api_btns)
        layout.addWidget(api_box)

        adv_box = QGroupBox("自定义系统提示词、桥接与托盘")
        adv_layout = QFormLayout(adv_box)
        self.edit_custom_prompt = QPlainTextEdit()
        self.edit_custom_prompt.setPlaceholderText(
            "可选：留空使用默认学术翻译提示词。如需补充学科翻译风格要求，可在此填写。"
        )
        self.edit_custom_prompt.setFixedHeight(85)

        bridge_row = QHBoxLayout()
        self.chk_bridge = QCheckBox("开启本地 HTTP 桥接（供 Zotero 7–10 插件调用）")
        self.spin_bridge_port = QSpinBox()
        self.spin_bridge_port.setRange(1024, 65535)
        self.spin_bridge_port.setValue(18890)
        self.spin_bridge_port.setMinimumWidth(96)
        btn_restart_bridge = QPushButton("应用并重启桥接")
        btn_restart_bridge.clicked.connect(self._on_restart_bridge)
        bridge_row.addWidget(self.chk_bridge)
        bridge_row.addWidget(QLabel("端口："))
        bridge_row.addWidget(self.spin_bridge_port)
        bridge_row.addWidget(btn_restart_bridge)
        bridge_row.addStretch()

        self.chk_minimize_to_tray = QCheckBox(
            "关闭窗口时最小化到系统托盘（保持后台翻译与 Zotero 插件桥接常驻）"
        )

        adv_layout.addRow("自定义提示词：", self.edit_custom_prompt)
        adv_layout.addRow("Zotero 桥接：", bridge_row)
        adv_layout.addRow("关闭行为：", self.chk_minimize_to_tray)
        layout.addWidget(adv_box)

        update_box = QGroupBox("软件更新与下载加速")
        update_layout = QFormLayout(update_box)
        update_top_row = QHBoxLayout()
        self.chk_auto_check_update = QCheckBox("启动时自动检查 GitHub 新版本")
        btn_settings_check_update = QPushButton("立即检查更新")
        btn_settings_check_update.clicked.connect(lambda: self.check_updates(silent=False))
        update_top_row.addWidget(self.chk_auto_check_update)
        update_top_row.addStretch()
        update_top_row.addWidget(btn_settings_check_update)

        self.edit_github_mirror = QLineEdit()
        self.edit_github_mirror.setPlaceholderText(
            "可选，如 https://edgeone.gh-proxy.org/（留空时自动测速择优内置国内加速节点与 GitHub 官方源）"
        )
        update_layout.addRow("自动检查：", update_top_row)
        update_layout.addRow("更新镜像源：", self.edit_github_mirror)
        layout.addWidget(update_box)

        layout.addStretch()
        scroll.setWidget(page)
        return scroll

    def _build_history_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        if self.history_store is not None:
            hist_tip_text = (
                f"翻译历史独立保存在本地数据库（{self.history_store.db_path}），在线升级不会丢失。"
                "双击「译文文件」可直接打开双语译文，双击「论文标题」可打开原版 PDF。"
            )
        else:
            hist_tip_text = f"本地翻译历史数据库初始化失败（已降级禁用）：{self._history_init_error}"
        tip = QLabel(hist_tip_text)
        tip.setObjectName("tipBanner")
        tip.setWordWrap(True)
        layout.addWidget(tip)

        filter_bar = QHBoxLayout()
        self.edit_history_search = QLineEdit()
        self.edit_history_search.setPlaceholderText("按论文标题、文件名、引擎或模型名称实时搜索...")
        self.edit_history_search.textChanged.connect(self._refresh_history_table)

        self.combo_history_status = QComboBox()
        self.combo_history_status.addItem("全部状态", "all")
        self.combo_history_status.addItem("已完成", "done")
        self.combo_history_status.addItem("已跳过", "skipped")
        self.combo_history_status.addItem("失败", "failed")
        self.combo_history_status.addItem("已中止", "cancelled")
        self.combo_history_status.currentIndexChanged.connect(self._refresh_history_table)

        btn_hist_refresh = QPushButton("刷新")
        btn_hist_refresh.clicked.connect(self._refresh_history_table)

        filter_bar.addWidget(QLabel("搜索："))
        filter_bar.addWidget(self.edit_history_search, 1)
        filter_bar.addWidget(QLabel("状态："))
        filter_bar.addWidget(self.combo_history_status)
        filter_bar.addWidget(btn_hist_refresh)
        layout.addLayout(filter_bar)

        action_bar = QHBoxLayout()
        self.history_stats_label = QLabel("共 0 条记录")
        self.history_stats_label.setStyleSheet("color: #57606a; font-size: 12px;")

        self.btn_hist_open = QPushButton("打开译文")
        self.btn_hist_open.setObjectName("primaryBtn")
        self.btn_hist_open.clicked.connect(lambda _checked=False: self._on_history_open_output())

        self.btn_hist_open_src = QPushButton("打开原文")
        self.btn_hist_open_src.clicked.connect(lambda _checked=False: self._on_history_open_source())

        self.btn_hist_dir = QPushButton("打开所在目录")
        self.btn_hist_dir.clicked.connect(lambda _checked=False: self._on_history_open_folder())

        self.btn_hist_requeue = QPushButton("重新加入队列")
        self.btn_hist_requeue.clicked.connect(lambda _checked=False: self._on_history_requeue())

        self.btn_hist_del = QPushButton("删除选中")
        self.btn_hist_del.clicked.connect(lambda _checked=False: self._on_history_delete_selected())

        self.btn_hist_clear_failed = QPushButton("清理失败记录")
        self.btn_hist_clear_failed.clicked.connect(lambda _checked=False: self._on_history_clear_failed())

        self.btn_hist_clear_all = QPushButton("清空全部")
        self.btn_hist_clear_all.clicked.connect(lambda _checked=False: self._on_history_clear_all())

        action_bar.addWidget(self.history_stats_label)
        action_bar.addStretch()
        action_bar.addWidget(self.btn_hist_open)
        action_bar.addWidget(self.btn_hist_open_src)
        action_bar.addWidget(self.btn_hist_dir)
        action_bar.addWidget(self.btn_hist_requeue)
        action_bar.addWidget(self.btn_hist_del)
        action_bar.addWidget(self.btn_hist_clear_failed)
        action_bar.addWidget(self.btn_hist_clear_all)
        layout.addLayout(action_bar)

        self.history_table = DropQueueTable()
        self.history_table.setAcceptDrops(False)
        self.history_table.setColumnCount(7)
        self.history_table.setHorizontalHeaderLabels(
            ["时间", "论文标题（双击看原文）", "来源", "翻译引擎与模型", "状态", "耗时", "译文文件 / 说明（双击看译文）"]
        )
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.history_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.history_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.history_table.customContextMenuRequested.connect(self._on_history_context_menu)
        self.history_table.cellDoubleClicked.connect(self._on_history_double_clicked)
        self.history_table.delete_pressed.connect(lambda: self._on_history_delete_selected())

        h_hdr = self.history_table.horizontalHeader()
        for col in range(7):
            h_hdr.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        h_hdr.setStretchLastSection(True)
        self.history_table.setColumnWidth(0, 145)
        self.history_table.setColumnWidth(1, 290)
        self.history_table.setColumnWidth(2, 70)
        self.history_table.setColumnWidth(3, 220)
        self.history_table.setColumnWidth(4, 75)
        self.history_table.setColumnWidth(5, 70)

        layout.addWidget(self.history_table, 1)
        return page

    # ------------------------------------------------------------------
    # 配置同步
    # ------------------------------------------------------------------
    def _set_combo_by_code(self, combo: QComboBox, code: str, fallback: str) -> None:
        idx = combo.findData(code)
        if idx < 0:
            idx = combo.findData(fallback)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _load_config_to_ui(self) -> None:
        was_loading = self._loading_config
        self._loading_config = True
        try:
            with QSignalBlocker(self.chk_mendeley_watch):
                self._populate_config_fields()
        finally:
            self._loading_config = was_loading

    def _populate_config_fields(self) -> None:
        self.edit_output_dir.setText(self.config.output_dir)
        self.chk_mendeley_watch.setChecked(self.config.use_mendeley_watch_dir)
        self._set_combo_by_code(self.combo_lang_in, self.config.lang_in, "en")
        self._set_combo_by_code(self.combo_lang_out, self.config.lang_out, "zh")
        self.edit_pages.setText(self.config.pages)
        idx = self.combo_dual_mode.findData(self.config.dual_mode)
        if idx >= 0:
            self.combo_dual_mode.setCurrentIndex(idx)
        self.chk_keep_dual.setChecked(self.config.keep_dual)
        self.chk_keep_mono.setChecked(self.config.keep_mono)
        self.chk_skip_existing.setChecked(self.config.skip_existing)
        self.chk_split_short_lines.setChecked(self.config.split_short_lines)
        self.chk_disable_rich_text.setChecked(self.config.disable_rich_text_translate)
        self.chk_auto_extract_glossary.setChecked(self.config.auto_extract_glossary)
        self.chk_skip_references.setChecked(self.config.skip_references)

        self.edit_zotero_dir.setText(self.config.zotero_data_dir)
        self.edit_mendeley_src.setText(self.config.mendeley_source_dir)
        self.edit_mendeley_watch.setText(self.config.mendeley_watch_dir)
        self.edit_custom_prompt.setPlainText(self.config.custom_prompt)
        self.chk_bridge.setChecked(self.config.bridge_enabled)
        self.spin_bridge_port.setValue(self.config.bridge_port)
        self.chk_minimize_to_tray.setChecked(self.config.minimize_to_tray)
        self.chk_auto_check_update.setChecked(self.config.auto_check_update)
        self.edit_github_mirror.setText(self.config.github_mirror)

        self._reload_profile_combo()

    @staticmethod
    def _format_profile_combo_label(prof: ApiProfile) -> str:
        if prof.engine_type != "google" and prof.has_configured_key():
            return f"{prof.name}  ✓ 已配 Key"
        return prof.name

    def _refresh_profile_combo_labels(self) -> None:
        by_id = {p.id: p for p in self.config.profiles}
        for i in range(self.combo_profile.count()):
            pid = str(self.combo_profile.itemData(i) or "")
            prof = by_id.get(pid)
            if prof is not None:
                self.combo_profile.setItemText(i, self._format_profile_combo_label(prof))

    def _reload_profile_combo(self) -> None:
        with QSignalBlocker(self.combo_profile):
            self.combo_profile.clear()
            active_idx = 0
            for i, prof in enumerate(self.config.profiles):
                self.combo_profile.addItem(self._format_profile_combo_label(prof), prof.id)
                if prof.id == self.config.active_profile_id:
                    active_idx = i
            self.combo_profile.setCurrentIndex(active_idx)
        self._load_active_profile_fields()

    def _load_active_profile_fields(self) -> None:
        prof = self.config.active_profile()
        is_keyless = prof.engine_type == "google"
        self._invalidate_api_requests()
        for edit, value in (
            (self.edit_prof_url, prof.base_url),
            (self.edit_prof_key, prof.api_key),
            (self.edit_prof_env, prof.api_key_env),
        ):
            with QSignalBlocker(edit):
                edit.setText(value)
        self.combo_prof_model.blockSignals(True)
        self.combo_prof_model.clear()
        choices: list[str] = []
        if prof.model:
            choices.append(prof.model)
        for rec in getattr(prof, "recommended_models", []) or []:
            if rec and rec not in choices:
                choices.append(rec)
        if choices:
            self.combo_prof_model.addItems(choices)
            self.combo_prof_model.setCurrentText(prof.model or choices[0])
        self.combo_prof_model.blockSignals(False)
        self.spin_qps.setValue(prof.qps)
        self.spin_timeout.setValue(max(10, min(300, int(getattr(prof, "timeout", 90) or 90))))
        r_idx = self.combo_reasoning_effort.findData(
            normalize_reasoning_effort(getattr(prof, "reasoning_effort", "default"))
        )
        self.combo_reasoning_effort.setCurrentIndex(r_idx if r_idx >= 0 else 0)

        # 免 Key 模式禁用无需填写的大模型接口字段
        for widget in (
            self.edit_prof_url,
            self.edit_prof_key,
            self.btn_toggle_key,
            self.combo_prof_model,
            self.btn_detect_models,
            self.combo_reasoning_effort,
            self.spin_timeout,
            self.edit_prof_env,
        ):
            widget.setEnabled(not is_keyless)

        if is_keyless:
            self.api_mode_hint.setText(
                "免 Key 模式可直接翻译；追求更高质量或无外网环境，推荐切换 DeepSeek、智谱 AI 或阿里云百炼。"
            )
            self.api_mode_hint.setVisible(True)
        else:
            self.api_mode_hint.setVisible(False)

        self.engine_status_label.setText(f"当前翻译引擎：{prof.name}")

    def _save_ui_to_config(self) -> AppConfig:
        if self._loading_config:
            return self.config
        prof = self.config.active_profile()
        if prof.engine_type != "google":
            prof.base_url = self.edit_prof_url.text().strip()
            prof.model = self.combo_prof_model.currentText().strip()
            prof.api_key = self.edit_prof_key.text().strip()
            prof.api_key_env = self.edit_prof_env.text().strip()
            prof.reasoning_effort = normalize_reasoning_effort(
                str(self.combo_reasoning_effort.currentData() or "default")
            )
            prof.timeout = self.spin_timeout.value()
        prof.qps = self.spin_qps.value()
        self._refresh_profile_combo_labels()
        self.engine_status_label.setText(f"当前翻译引擎：{prof.name}")

        self.config.output_dir = self.edit_output_dir.text().strip()
        self.config.use_mendeley_watch_dir = self.chk_mendeley_watch.isChecked()
        self.config.lang_in = str(self.combo_lang_in.currentData() or "en")
        self.config.lang_out = str(self.combo_lang_out.currentData() or "zh")
        self.config.pages = self.edit_pages.text().strip()
        self.config.dual_mode = str(self.combo_dual_mode.currentData() or "side_by_side")
        self.config.keep_dual = self.chk_keep_dual.isChecked()
        self.config.keep_mono = self.chk_keep_mono.isChecked()
        self.config.skip_existing = self.chk_skip_existing.isChecked()
        self.config.split_short_lines = self.chk_split_short_lines.isChecked()
        self.config.disable_rich_text_translate = self.chk_disable_rich_text.isChecked()
        self.config.auto_extract_glossary = self.chk_auto_extract_glossary.isChecked()
        self.config.skip_references = self.chk_skip_references.isChecked()

        self.config.zotero_data_dir = self.edit_zotero_dir.text().strip()
        self.config.mendeley_source_dir = self.edit_mendeley_src.text().strip()
        self.config.mendeley_watch_dir = self.edit_mendeley_watch.text().strip()
        self.config.custom_prompt = self.edit_custom_prompt.toPlainText().strip()
        self.config.bridge_enabled = self.chk_bridge.isChecked()
        self.config.bridge_port = self.spin_bridge_port.value()
        self.config.minimize_to_tray = self.chk_minimize_to_tray.isChecked()
        self.config.auto_check_update = self.chk_auto_check_update.isChecked()
        self.config.github_mirror = self.edit_github_mirror.text().strip()

        save_config(self.config)
        return self.config

    # ------------------------------------------------------------------
    # 翻译队列管理
    # ------------------------------------------------------------------
    def _append_text_smart_scroll(self, text: str) -> None:
        """追加日志：仅当滚动条已在底部时自动跟随，用户上翻看历史时不强行拉回。"""
        scrollbar = self.log_view.verticalScrollBar()
        at_bottom = scrollbar.value() >= scrollbar.maximum() - 12
        self.log_view.appendPlainText(text)
        if at_bottom:
            scrollbar.setValue(scrollbar.maximum())

    def _append_log(self, text: str) -> None:
        self._simple_logs.append(text)
        if len(self._simple_logs) > 1000:
            self._simple_logs = self._simple_logs[-1000:]
        if not self.chk_show_raw_log.isChecked():
            self._append_text_smart_scroll(text)

    def _append_raw_log(self, text: str) -> None:
        self._raw_logs.append(text)
        if len(self._raw_logs) > 2000:
            self._raw_logs = self._raw_logs[-2000:]
        if self.chk_show_raw_log.isChecked():
            self._append_text_smart_scroll(text)

    def _render_log_view(self, show_raw: bool) -> None:
        lines = self._raw_logs if show_raw else self._simple_logs
        self.log_view.setPlainText("\n".join(lines))
        scrollbar = self.log_view.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _clear_logs(self) -> None:
        self._simple_logs.clear()
        self._raw_logs.clear()
        self.log_view.clear()

    def _refresh_progress_label(self) -> None:
        if self._task_start_monotonic is not None:
            elapsed = max(0, int(time.monotonic() - self._task_start_monotonic))
            mm, ss = divmod(elapsed, 60)
            self.progress_label.setText(f"翻译进度：{self._progress_stage_text}  ·  已耗时 {mm:02d}:{ss:02d}")
        else:
            self.progress_label.setText(f"翻译进度：{self._progress_stage_text}")

    def _on_progress_updated(self, percent: int, stage: str) -> None:
        self.progress_bar.setValue(max(0, min(100, percent)))
        self._progress_stage_text = stage
        self._refresh_progress_label()

    def _enqueue_pdf(
        self,
        pdf_path: Path,
        title: str | None = None,
        source: str = "本地",
        bridge_job_id: str | None = None,
    ) -> bool:
        resolved = pdf_path.resolve()
        if not resolved.is_file() or resolved.suffix.lower() != ".pdf":
            return False

        with self._tasks_lock:
            for existing in self.tasks:
                if bridge_job_id and existing.bridge_job_id == bridge_job_id:
                    return False
                if (
                    bridge_job_id is None
                    and existing.status in ("等待中", "翻译中")
                    and existing.pdf_path == resolved
                ):
                    return False
            task = QueueTask(
                task_id=uuid.uuid4().hex[:10],
                pdf_path=resolved,
                title=title or resolved.name,
                source=source,
                bridge_job_id=bridge_job_id,
            )
            self.tasks.append(task)

        self._refresh_queue_table()
        return True

    def _enqueue_dropped_paths(self, raw_paths: list[str], file_source: str = "拖拽") -> None:
        added = 0
        for raw in raw_paths:
            p = Path(raw)
            if p.is_file() and p.suffix.lower() == ".pdf":
                if self._enqueue_pdf(p, source=file_source):
                    added += 1
            elif p.is_dir():
                for sub in sorted(p.rglob("*.pdf")):
                    low = sub.name.lower()
                    if low.endswith((".dual.pdf", ".mono.pdf", "-dual.pdf", "-mono.pdf")):
                        continue
                    if self._enqueue_pdf(sub, source="文件夹"):
                        added += 1
        self._append_log(f"[队列] 已加入 {added} 篇 PDF。")

    def _refresh_queue_table(self) -> None:
        with self._tasks_lock:
            snapshot = list(self.tasks)
        self.queue_table.setRowCount(len(snapshot))
        for row, task in enumerate(snapshot):
            out_text = ""
            if task.dual_pdf:
                out_text = task.dual_pdf.name
            elif task.mono_pdf:
                out_text = task.mono_pdf.name
            elif task.error:
                out_text = task.error

            values = [task.source, task.title, task.status, out_text, str(task.pdf_path)]
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                if col in (1, 4):
                    item.setToolTip(f"{text}\n（双击打开原版 PDF）")
                elif col == 3:
                    item.setToolTip(f"{text}\n（双击打开翻译后 PDF）")
                else:
                    item.setToolTip(text)
                self.queue_table.setItem(row, col, item)

    def _on_add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self, "选择待翻译 PDF 论文", "", "PDF 文档 (*.pdf)"
        )
        if files:
            self._enqueue_dropped_paths(files, file_source="本地文件")

    def _on_add_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择包含 PDF 的文件夹")
        if folder:
            self._enqueue_dropped_paths([folder])

    def _on_remove_selected(self) -> None:
        rows = {idx.row() for idx in self.queue_table.selectionModel().selectedRows()}
        self._remove_queue_tasks(rows)

    def _remove_queue_tasks(self, rows: set[int] | None = None) -> int:
        removed = []
        with self._tasks_lock:
            kept = []
            for row, task in enumerate(self.tasks):
                if task.status != "翻译中" and (rows is None or row in rows):
                    removed.append(task)
                else:
                    kept.append(task)
            self.tasks = kept
        for task in removed:
            if task.bridge_job_id and task.status == "等待中":
                job = self.bridge_store.get(task.bridge_job_id)
                if job and job.status in ("queued", "running"):
                    self.bridge_store.update(job.job_id, status="cancelled", message="已从队列移除")
        self._refresh_queue_table()
        return len(removed)

    def _on_clear_finished(self) -> None:
        with self._tasks_lock:
            self.tasks = [
                t for t in self.tasks if t.status not in ("已完成", "已跳过", "已中止")
            ]
        self._refresh_queue_table()

    def _on_clear_all_tasks(self) -> None:
        """清空当前队列中所有非运行中的任务。"""
        removed = self._remove_queue_tasks()
        if removed:
            self._append_log(f"[队列] 已清空 {removed} 条列表记录。")

    def _on_queue_context_menu(self, pos) -> None:
        idx = self.queue_table.indexAt(pos)
        if idx.isValid() and not self.queue_table.selectionModel().isRowSelected(idx.row()):
            self.queue_table.selectRow(idx.row())
        menu = QMenu(self)
        act_src = menu.addAction("打开原版 PDF")
        act_dst = menu.addAction("打开双语 PDF")
        act_dir = menu.addAction("打开所在目录")
        menu.addSeparator()
        act_retry = menu.addAction("重试选中任务")
        act_del = menu.addAction("删除选中")
        act_clear = menu.addAction("清空当前列表")

        chosen = menu.exec(self.queue_table.viewport().mapToGlobal(pos))
        if chosen == act_src:
            self._on_open_selected_source()
        elif chosen == act_dst:
            self._on_open_selected_result()
        elif chosen == act_dir:
            self._on_open_selected_dir()
        elif chosen == act_retry:
            self._on_retry_tasks()
        elif chosen == act_del:
            self._on_remove_selected()
        elif chosen == act_clear:
            self._on_clear_all_tasks()

    def _reset_retryable_tasks(self, selected_only: bool = False) -> int:
        """将失败/中止（或用户选中的非运行）任务重置为等待中，便于直接再次开始。"""
        selected_rows = (
            {idx.row() for idx in self.queue_table.selectionModel().selectedRows()}
            if selected_only
            else set()
        )
        reset_count = 0
        with self._tasks_lock:
            for row_idx, task in enumerate(self.tasks):
                if task.status == "翻译中":
                    continue
                should_reset = (
                    (row_idx in selected_rows)
                    if selected_only and selected_rows
                    else (task.status in ("失败", "已中止"))
                )
                if should_reset:
                    task.status = "等待中"
                    task.error = ""
                    task.dual_pdf = None
                    task.mono_pdf = None
                    reset_count += 1
        if reset_count:
            self._refresh_queue_table()
        return reset_count

    def _on_retry_tasks(self) -> None:
        has_selection = bool(self.queue_table.selectionModel().selectedRows())
        count = self._reset_retryable_tasks(selected_only=has_selection)
        if count == 0 and has_selection:
            count = self._reset_retryable_tasks(selected_only=False)
        if count == 0:
            QMessageBox.information(self, "提示", "没有可重试的失败或选中任务。")
            return
        self._append_log(f"[队列] 已重置 {count} 篇任务为等待中，准备重新翻译。")
        self._start_queue()

    def _on_choose_output_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择翻译输出目录")
        if folder:
            self.edit_output_dir.setText(folder)
            self._save_ui_to_config()

    def _selected_task(self) -> QueueTask | None:
        rows = self.queue_table.selectionModel().selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        with self._tasks_lock:
            if 0 <= idx < len(self.tasks):
                return self.tasks[idx]
        return None

    def _on_open_selected_source(self) -> None:
        task = self._selected_task()
        if not task:
            return
        if task.pdf_path.is_file():
            open_path_in_os(task.pdf_path)
        else:
            QMessageBox.warning(self, "文件不存在", f"找不到原版 PDF：{task.pdf_path}")

    def _on_open_selected_result(self) -> None:
        task = self._selected_task()
        if not task:
            return
        target = task.dual_pdf or task.mono_pdf
        if target and target.is_file():
            open_path_in_os(target)
        else:
            QMessageBox.information(self, "提示", "该条目尚未生成可打开的翻译 PDF。")

    def _on_open_selected_dir(self) -> None:
        task = self._selected_task()
        if not task:
            return
        target = task.dual_pdf or task.mono_pdf or task.pdf_path
        open_path_in_os(target.parent)

    def _resolve_double_click_target(self, task: QueueTask, col: int) -> Path | None:
        """按双击的列决定打开原版 PDF 还是翻译后 PDF。"""
        if col in (1, 4):
            return task.pdf_path if task.pdf_path.is_file() else None
        if col == 3:
            target = task.dual_pdf or task.mono_pdf
            return target if (target and target.is_file()) else None
        target = task.dual_pdf or task.mono_pdf
        if target and target.is_file():
            return target
        return task.pdf_path if task.pdf_path.is_file() else None

    def _on_queue_double_click(self, row: int, col: int) -> None:
        with self._tasks_lock:
            task = self.tasks[row] if 0 <= row < len(self.tasks) else None
        if not task:
            return
        target = self._resolve_double_click_target(task, col)
        if target is not None:
            open_path_in_os(target)
        elif col == 3:
            QMessageBox.information(self, "提示", "该条目尚未生成翻译后 PDF；双击“论文文件名”或“源文件路径”可打开原版 PDF。")

    def _has_pending_task(self) -> bool:
        with self._tasks_lock:
            return any(task.status == "等待中" for task in self.tasks)

    def _claim_next_pending_task(self) -> QueueTask | None:
        with self._tasks_lock:
            for task in self.tasks:
                if task.status == "等待中":
                    task.status = "翻译中"
                    return task
        return None

    def _start_queue(self) -> None:
        # 即使线程已退出，也要先等 GUI 消费本批次的结果和 finished 信号。
        if self._shutting_down or self._worker is not None:
            return
        cfg = self._save_ui_to_config()
        if not cfg.keep_dual and not cfg.keep_mono:
            QMessageBox.warning(self, "参数错误", "请至少勾选“双语版”或“纯中文版”之一。")
            return

        # 启动前先校验模型与 API Key（免 Key 模式直接放行）
        prof = cfg.active_profile()
        if prof.engine_type != "google":
            base_url = prof.base_url.strip()
            is_local = _is_loopback_url(base_url)
            if not prof.model.strip():
                QMessageBox.warning(self, "缺少模型名", "请先在“4. 模型接口与设置”中选择或自动检测模型名。")
                self.tabs.setCurrentIndex(3)
                return
            if not prof.resolved_api_key() and not is_local:
                reply = QMessageBox.question(
                    self,
                    "缺少 API Key",
                    f"当前方案“{prof.name}”尚未填写 API Key。\n是否现在跳转到“4. 模型接口与设置”填写，或改用免 Key 的 Google 免费翻译？",
                )
                if reply == QMessageBox.StandardButton.Yes:
                    self.tabs.setCurrentIndex(3)
                return

        # 如果没有等待中任务，但有失败或已中止任务，自动重置并重新开始
        if not self._has_pending_task():
            retried = self._reset_retryable_tasks(selected_only=False)
            if retried > 0:
                self._append_log(f"[队列] 已自动重置 {retried} 篇失败/中止任务，重新开始翻译。")
            else:
                QMessageBox.information(self, "提示", "当前队列没有待翻译的 PDF。")
                return

        # 冻结整批翻译使用的独立配置快照，防止运行期间编辑 UI 导致新 Key 配旧 Base URL 或历史模型错位
        batch_cfg_snapshot = copy.deepcopy(cfg)
        self._active_batch_config = batch_cfg_snapshot

        self.btn_start.setEnabled(False)
        self.btn_stop.setEnabled(True)
        self._worker = QueueWorkerThread(
            get_next_task=self._claim_next_pending_task,
            get_config=lambda snap=batch_cfg_snapshot: snap,
            parent=self,
        )
        self._worker.log_line.connect(self._append_log)
        self._worker.raw_log_line.connect(self._append_raw_log)
        self._worker.progress_updated.connect(self._on_progress_updated)
        self._worker.task_started.connect(self._on_task_started)
        self._worker.task_finished.connect(self._on_task_finished)
        self._worker.finished.connect(self._on_queue_thread_finished)
        self._worker.finished.connect(self._worker.deleteLater)
        self._worker.start()

    def _stop_queue(self) -> None:
        if self._worker is not None:
            self._append_log("[用户] 正在中止当前翻译任务...")
            self._worker.stop_processing()

    def _on_task_started(self, task_id: str) -> None:
        self._task_start_monotonic = time.monotonic()
        self._progress_stage_text = "正在启动翻译..."
        self._elapsed_timer.start()
        self._refresh_progress_label()
        with self._tasks_lock:
            for task in self.tasks:
                if task.task_id == task_id:
                    if task.bridge_job_id:
                        self.bridge_store.update(
                            task.bridge_job_id, status="running", message="pdf2zh-next 正在处理"
                        )
                    break
        self._refresh_queue_table()

    def _on_task_finished(self, task_id: str, result: TranslationResult) -> None:
        self._elapsed_timer.stop()
        elapsed_fallback = (
            max(0.0, time.monotonic() - self._task_start_monotonic)
            if self._task_start_monotonic is not None
            else 0.0
        )
        self._task_start_monotonic = None
        self._refresh_progress_label()
        history_payload: dict | None = None
        with self._tasks_lock:
            target_task = next((t for t in self.tasks if t.task_id == task_id), None)
            if target_task:
                target_task.dual_pdf = result.dual_pdf
                target_task.mono_pdf = result.mono_pdf
                if result.cancelled:
                    target_task.status = "已中止"
                    hist_status = "cancelled"
                elif result.skipped:
                    target_task.status = "已跳过"
                    hist_status = "skipped"
                elif result.success:
                    target_task.status = "已完成"
                    hist_status = "done"
                else:
                    target_task.status = "失败"
                    hist_status = "failed"

                used_cfg = self._active_batch_config or self.config
                prof = used_cfg.active_profile()
                safe_error = sanitize_error_text(result.error, prof.resolved_api_key())
                target_task.error = safe_error
                history_payload = {
                    "title": target_task.title,
                    "source": target_task.source,
                    "source_pdf": str(target_task.pdf_path),
                    "dual_pdf": str(result.dual_pdf) if result.dual_pdf else "",
                    "mono_pdf": str(result.mono_pdf) if result.mono_pdf else "",
                    "engine_name": prof.name,
                    "model_name": "google-free" if prof.engine_type == "google" else prof.model,
                    "lang_pair": f"{used_cfg.lang_in} -> {used_cfg.lang_out}",
                    "status": hist_status,
                    "duration_sec": result.duration_sec if result.duration_sec > 0 else elapsed_fallback,
                    "error": safe_error,
                }

                if target_task.bridge_job_id:
                    # 已跳过表示复用现有译文，插件仍需按成功处理。
                    status = "done" if hist_status == "skipped" else hist_status
                    self.bridge_store.update(
                        target_task.bridge_job_id,
                        status=status,
                        message={"done": "翻译完成", "failed": "翻译失败", "cancelled": "已中止"}[status],
                        dual_pdf=history_payload["dual_pdf"] if status == "done" else "",
                        mono_pdf=history_payload["mono_pdf"] if status == "done" else "",
                        attach_mono=status == "done" and used_cfg.keep_mono,
                        error=safe_error,
                    )
        if history_payload is not None and self.history_store is not None:
            try:
                self.history_store.add(**history_payload)
                self._refresh_history_table()
            except (sqlite3.Error, OSError) as exc:
                self._append_log(f"[历史] 写入翻译历史失败：{exc}")
        self._refresh_queue_table()

    @Slot()
    def _on_queue_thread_finished(self) -> None:
        self._on_worker_finished(self.sender())

    def _on_worker_finished(self, worker: QueueWorkerThread) -> None:
        if worker is not self._worker:
            return
        self._worker = None
        self._active_batch_config = None
        self._elapsed_timer.stop()
        self._task_start_monotonic = None
        self._refresh_progress_label()
        self.btn_start.setEnabled(True)
        self.btn_stop.setEnabled(False)
        self._append_log("[队列] 当前批次处理结束。")
        if not self._shutting_down and not worker.stop_requested and self._has_pending_task():
            QTimer.singleShot(0, self._start_queue)

    # ------------------------------------------------------------------
    # Zotero 桥接服务
    # ------------------------------------------------------------------
    def _start_bridge_if_enabled(self) -> None:
        self._stop_bridge()
        if not self.config.bridge_enabled:
            self.bridge_status_label.setText("Zotero 桥接：已关闭")
            return
        try:
            self.bridge_server = LocalBridgeServer(
                port=self.config.bridge_port,
                store=self.bridge_store,
                on_new_job=lambda job: self.bridge_job_received.emit(job),
            )
            self.bridge_server.start()
            self.bridge_status_label.setText(
                f"Zotero 桥接已启动：127.0.0.1:{self.config.bridge_port}"
            )
        except OSError as exc:
            self.bridge_status_label.setText(f"Zotero 桥接启动失败：{exc}")
            self._append_log(f"[桥接] 端口 {self.config.bridge_port} 启动失败：{exc}")

    def _stop_bridge(self) -> None:
        if self.bridge_server is not None:
            self.bridge_server.stop()
            self.bridge_server = None

    def _on_bridge_job_received(self, job: BridgeJob) -> None:
        if self._shutting_down:
            self.bridge_store.update(job.job_id, status="cancelled", message="程序正在退出")
            return
        self._append_log(f"[Zotero] 收到插件提交任务：{job.title}")
        try:
            added = self._enqueue_pdf(
                pdf_path=Path(job.pdf_path),
                title=job.title,
                source="Zotero插件",
                bridge_job_id=job.job_id,
            )
        except (OSError, RuntimeError, ValueError):
            added = False
        if not added:
            with self._tasks_lock:
                if any(t.bridge_job_id == job.job_id for t in self.tasks):
                    return
            self.bridge_store.update(job.job_id, status="failed", message="PDF 文件无效或已移走，无法入队")
            return
        # 自动启动队列，让 Zotero 右键真正做到一键完成
        if self._worker is None:
            self._start_queue()

    def _on_restart_bridge(self) -> None:
        self._save_ui_to_config()
        self._start_bridge_if_enabled()

    # ------------------------------------------------------------------
    # Zotero / Mendeley 只读导入
    # ------------------------------------------------------------------
    def _on_choose_zotero_dir(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择 Zotero 数据目录（包含 zotero.sqlite）")
        if folder:
            self.edit_zotero_dir.setText(folder)
            self._save_ui_to_config()

    def _on_detect_zotero_dir(self) -> None:
        detected, reason = detect_zotero_data_dir_with_reason()
        if detected:
            self.edit_zotero_dir.setText(detected)
            self._save_ui_to_config()
            self._append_log(f"[Zotero] {reason}")
            QMessageBox.information(self, "自动检测成功", reason)
        else:
            QMessageBox.warning(self, "未检测到 Zotero 目录", reason)

    def _on_open_zotero_plugin_dir(self) -> None:
        plugin_dir = PROJECT_ROOT / "zotero-plugin"
        if plugin_dir.is_dir():
            open_path_in_os(plugin_dir)

    def _on_scan_zotero(self) -> None:
        z_dir = Path(self.edit_zotero_dir.text().strip())
        try:
            collections, papers = scan_zotero_library(z_dir)
        except Exception as exc:
            QMessageBox.warning(self, "扫描失败", str(exc))
            return
        self.zotero_papers = papers
        self.combo_z_collection.blockSignals(True)
        self.combo_z_collection.clear()
        self.combo_z_collection.addItem("全部分类")
        for col in collections:
            self.combo_z_collection.addItem(col)
        self.combo_z_collection.blockSignals(False)
        self._render_zotero_table()
        self._append_log(f"[Zotero] 只读扫描完成，共找到 {len(papers)} 篇原版 PDF。")

    def _render_zotero_table(self) -> None:
        col_filter = self.combo_z_collection.currentText()
        kw = self.edit_z_search.text().strip().lower()
        filtered = [
            p
            for p in self.zotero_papers
            if (col_filter == "全部分类" or col_filter in (p.collections or p.collection.split(" / ")))
            and (not kw or kw in p.title.lower() or kw in p.pdf_path.name.lower())
        ]
        self.zotero_table.setRowCount(len(filtered))
        for row, paper in enumerate(filtered):
            items = [
                paper.collection,
                paper.title,
                f"{paper.size_mb:.2f}",
                str(paper.pdf_path),
            ]
            for c, val in enumerate(items):
                cell = QTableWidgetItem(val)
                cell.setToolTip(f"{val}\n（双击打开原版 PDF）")
                cell.setData(Qt.ItemDataRole.UserRole, paper)
                self.zotero_table.setItem(row, c, cell)

    def _on_library_table_double_clicked(self, table: QTableWidget, row: int, _col: int) -> None:
        cell = table.item(row, 0)
        if not cell:
            return
        paper: LibraryPaper | None = cell.data(Qt.ItemDataRole.UserRole)
        if not paper:
            return
        if paper.pdf_path.suffix.lower() != ".pdf" or not paper.pdf_path.is_file():
            QMessageBox.warning(self, "无法打开", f"请选择存在的 PDF 文件：\n{paper.pdf_path}")
            return
        open_path_in_os(paper.pdf_path)

    def _on_add_zotero_selected(self) -> None:
        rows = {idx.row() for idx in self.zotero_table.selectionModel().selectedRows()}
        added = 0
        for row in sorted(rows):
            cell = self.zotero_table.item(row, 0)
            if not cell:
                continue
            paper: LibraryPaper = cell.data(Qt.ItemDataRole.UserRole)
            if self._enqueue_pdf(paper.pdf_path, title=paper.title, source="Zotero库"):
                added += 1
        if added:
            self.tabs.setCurrentIndex(0)
            self._append_log(f"[Zotero] 已将 {added} 篇论文加入翻译队列。")

    def _on_choose_mendeley_src(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择 Mendeley 本地 PDF 目录")
        if folder:
            self.edit_mendeley_src.setText(folder)
            self._save_ui_to_config()

    def _on_detect_mendeley_dirs(self) -> None:
        src_dir, watch_dir, reason = detect_mendeley_dirs_with_reason()
        if src_dir:
            self.edit_mendeley_src.setText(src_dir)
        if watch_dir:
            self.edit_mendeley_watch.setText(watch_dir)
        if src_dir or watch_dir:
            self._save_ui_to_config()
            self._append_log(f"[Mendeley] {reason}")
            QMessageBox.information(self, "自动检测完成", reason)
        else:
            QMessageBox.warning(self, "未检测到 Mendeley 目录", reason)

    def _on_choose_mendeley_watch(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择 Mendeley 双语导出目录")
        if folder:
            self.edit_mendeley_watch.setText(folder)
            self._save_ui_to_config()

    def _on_open_mendeley_export_dir(self) -> None:
        raw = self.edit_mendeley_watch.text().strip()
        if not raw:
            QMessageBox.information(self, "提示", "请先设置 Mendeley 双语导出目录。")
            return
        export_dir = Path(raw)
        export_dir.mkdir(parents=True, exist_ok=True)
        open_path_in_os(export_dir)

    def _on_scan_mendeley(self) -> None:
        m_dir = Path(self.edit_mendeley_src.text().strip())
        try:
            papers = scan_mendeley_directory(m_dir)
        except Exception as exc:
            QMessageBox.warning(self, "扫描失败", str(exc))
            return
        self.mendeley_papers = papers
        self._render_mendeley_table()
        self._append_log(f"[Mendeley] 扫描完成，共找到 {len(papers)} 篇 PDF。")

    def _render_mendeley_table(self) -> None:
        kw = self.edit_m_search.text().strip().lower()
        filtered = [
            p
            for p in self.mendeley_papers
            if not kw or kw in p.title.lower() or kw in p.pdf_path.name.lower()
        ]
        self.mendeley_table.setRowCount(len(filtered))
        for row, paper in enumerate(filtered):
            items = [paper.collection, paper.title, paper.modified_at, str(paper.pdf_path)]
            for c, val in enumerate(items):
                cell = QTableWidgetItem(val)
                cell.setToolTip(f"{val}\n（双击打开原版 PDF）")
                cell.setData(Qt.ItemDataRole.UserRole, paper)
                self.mendeley_table.setItem(row, c, cell)

    def _on_add_mendeley_selected(self) -> None:
        rows = {idx.row() for idx in self.mendeley_table.selectionModel().selectedRows()}
        added = 0
        for row in sorted(rows):
            cell = self.mendeley_table.item(row, 0)
            if not cell:
                continue
            paper: LibraryPaper = cell.data(Qt.ItemDataRole.UserRole)
            if self._enqueue_pdf(paper.pdf_path, title=paper.title, source="Mendeley"):
                added += 1
        if added:
            self.tabs.setCurrentIndex(0)
            self._append_log(f"[Mendeley] 已将 {added} 篇论文加入翻译队列。")

    # ------------------------------------------------------------------
    # 术语表管理
    # ------------------------------------------------------------------
    def _create_glossary_lang_combo(self, lang_code: str = "zh") -> QComboBox:
        combo = QComboBox()
        for label, code in LANGUAGE_OPTIONS:
            combo.addItem(label, code)
        self._set_combo_by_code(combo, lang_code or "zh", "zh")
        return combo

    def _refresh_glossary_list(self) -> None:
        files = list_glossary_files(get_default_glossary_dir())
        selected_set = {str(Path(p).resolve()) for p in self.config.selected_glossaries}

        self.glossary_list.blockSignals(True)
        self.glossary_list.clear()
        self._glossary_checkboxes: list[tuple[QCheckBox, str]] = []
        for path in files:
            resolved = str(path.resolve())
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, resolved)

            row_widget = QWidget()
            row_layout = QHBoxLayout(row_widget)
            row_layout.setContentsMargins(6, 4, 6, 4)
            row_layout.setSpacing(6)
            chk = QCheckBox()
            chk.setChecked(resolved in selected_set)
            chk.toggled.connect(self._on_glossary_check_changed)
            lbl = QLabel(path.name)
            lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row_layout.addWidget(chk)
            row_layout.addWidget(lbl, 1)

            item.setSizeHint(row_widget.sizeHint())
            self.glossary_list.addItem(item)
            self.glossary_list.setItemWidget(item, row_widget)
            self._glossary_checkboxes.append((chk, resolved))
        self.glossary_list.blockSignals(False)

        if self.glossary_list.count() > 0:
            self.glossary_list.setCurrentRow(0)
        else:
            self._on_glossary_selected(None, None)

    def _on_glossary_check_changed(self, _checked: bool = False) -> None:
        checked_paths = [
            path_str for chk, path_str in self._glossary_checkboxes if chk.isChecked()
        ]
        self.config.selected_glossaries = checked_paths
        save_config(self.config)

    def _on_glossary_selected(self, current: QListWidgetItem | None, _prev) -> None:
        if current is None:
            self.current_glossary_path = None
            self.glossary_table.setRowCount(0)
            return
        path = Path(str(current.data(Qt.ItemDataRole.UserRole)))
        try:
            self._check_glossary_path(path)
            entries = load_glossary_csv(path)
        except (OSError, RuntimeError, ValueError, csv.Error) as exc:
            self.current_glossary_path = None
            self.glossary_table.setRowCount(0)
            self._append_log(f"[术语表] 无法读取 {path.name}：{exc}")
            return
        self.current_glossary_path = path
        self.glossary_table.setRowCount(len(entries))
        for row, entry in enumerate(entries):
            self.glossary_table.setItem(row, 0, QTableWidgetItem(entry.source))
            self.glossary_table.setItem(row, 1, QTableWidgetItem(entry.target))
            self.glossary_table.setCellWidget(
                row, 2, self._create_glossary_lang_combo(entry.tgt_lng)
            )

    @staticmethod
    def _validate_safe_glossary_filename(raw_name: str) -> str | None:
        """校验单一合法的 CSV 文件名，禁止目录分隔符、路径穿越及 Windows 保留设备名。"""
        name = (raw_name or "").strip()
        if not name:
            return None
        if any(ch in name for ch in ("/", "\\", ":", "*", "?", '"', "<", ">", "|")) or ".." in name:
            return None
        if not name.lower().endswith(".csv"):
            name += ".csv"
        stem = Path(name).stem.strip().rstrip(".").upper()
        reserved = {
            "CON", "PRN", "AUX", "NUL",
            *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10)),
        }
        if not stem or stem in reserved or name.endswith((" ", ".")):
            return None
        return name

    @staticmethod
    def _check_glossary_path(path: Path) -> None:
        root = get_default_glossary_dir().resolve()
        if path.is_symlink() or path.suffix.lower() != ".csv" or not path.resolve().is_relative_to(root):
            raise ValueError("路径不在当前术语表目录内或为符号链接，已拒绝操作。")

    def _write_local_glossary(self, path: Path, entries: list[GlossaryItem]) -> bool:
        try:
            self._check_glossary_path(path)
            with _atomic_output(path) as temp_path:
                save_glossary_csv(temp_path, entries)
            return True
        except (OSError, RuntimeError, ValueError, csv.Error) as exc:
            QMessageBox.warning(self, "术语表写入失败", str(exc))
            return False

    def _on_new_glossary(self) -> None:
        name, ok = QInputDialog.getText(self, "新建术语表", "请输入术语表名称（如：氢内燃机专业术语）：")
        if not ok or not name.strip():
            return
        safe_name = self._validate_safe_glossary_filename(name)
        if not safe_name:
            QMessageBox.warning(self, "名称无效", "术语表名称不能包含路径分隔符或特殊非法字符。")
            return
        target = get_default_glossary_dir() / safe_name
        if target.exists():
            reply = QMessageBox.question(
                self, "术语表已存在", f"术语表 {safe_name} 已存在，是否清空并覆盖？"
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        if self._write_local_glossary(target, []):
            self._refresh_glossary_list()

    def _on_import_glossary(self) -> None:
        src_file, _ = QFileDialog.getOpenFileName(self, "导入外部 CSV 术语表", "", "CSV 文件 (*.csv)")
        if not src_file:
            return
        src = Path(src_file)
        safe_name = self._validate_safe_glossary_filename(src.name)
        if not safe_name:
            QMessageBox.warning(self, "文件名无效", f"无法导入非法文件名：{src.name}")
            return
        dst = get_default_glossary_dir() / safe_name
        try:
            entries = load_glossary_csv(src)
        except (OSError, RuntimeError, ValueError, csv.Error) as exc:
            QMessageBox.warning(self, "导入失败", f"无法读取术语表：{exc}")
            return
        if not entries:
            QMessageBox.warning(self, "导入失败", "未找到有效词条，请检查 CSV 的原词和译文列。")
            return
        if dst.exists():
            reply = QMessageBox.question(
                self, "确认覆盖", f"本地已存在同名术语表 {safe_name}，是否覆盖？"
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        if self._write_local_glossary(dst, entries):
            self._refresh_glossary_list()

    def _on_delete_glossary(self) -> None:
        path = self.current_glossary_path
        if path is None:
            return
        reply = QMessageBox.question(
            self, "确认删除", f"确定删除术语表 {path.name}？"
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        try:
            self._check_glossary_path(path)
            path.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "删除失败", str(exc))
            return
        self._refresh_glossary_list()

    def _on_add_glossary_row(self) -> None:
        row = self.glossary_table.rowCount()
        self.glossary_table.insertRow(row)
        self.glossary_table.setItem(row, 0, QTableWidgetItem(""))
        self.glossary_table.setItem(row, 1, QTableWidgetItem(""))
        self.glossary_table.setCellWidget(
            row, 2, self._create_glossary_lang_combo(self.config.lang_out or "zh")
        )
        self.glossary_table.editItem(self.glossary_table.item(row, 0))

    def _on_delete_glossary_row(self) -> None:
        rows = sorted(
            {idx.row() for idx in self.glossary_table.selectionModel().selectedRows()},
            reverse=True,
        )
        for r in rows:
            self.glossary_table.removeRow(r)

    def _collect_glossary_entries(self) -> list[GlossaryItem]:
        entries: list[GlossaryItem] = []
        for row in range(self.glossary_table.rowCount()):
            src = (self.glossary_table.item(row, 0).text() if self.glossary_table.item(row, 0) else "").strip()
            tgt = (self.glossary_table.item(row, 1).text() if self.glossary_table.item(row, 1) else "").strip()
            combo = self.glossary_table.cellWidget(row, 2)
            if isinstance(combo, QComboBox):
                lng = str(combo.currentData() or "zh").strip()
            else:
                cell = self.glossary_table.item(row, 2)
                lng = (cell.text() if cell else "zh").strip()
            if src and tgt:
                entries.append(GlossaryItem(source=src, target=tgt, tgt_lng=lng or "zh"))
        return entries

    def _on_save_glossary(self) -> None:
        path = self.current_glossary_path
        if path is None:
            return
        if self._write_local_glossary(path, self._collect_glossary_entries()):
            QMessageBox.information(self, "已保存", f"术语表已保存：{path.name}")

    def _on_export_glossary(self) -> None:
        if self.current_glossary_path is None:
            return
        dst, _ = QFileDialog.getSaveFileName(
            self, "导出术语表", self.current_glossary_path.name, "CSV 文件 (*.csv)"
        )
        if dst:
            save_glossary_csv(Path(dst), self._collect_glossary_entries())

    # ------------------------------------------------------------------
    # API 配置管理
    # ------------------------------------------------------------------
    def _on_profile_changed(self, index: int) -> None:
        if index < 0:
            return
        self._save_ui_to_config()
        prof_id = str(self.combo_profile.itemData(index))
        self.config.active_profile_id = prof_id
        self._load_active_profile_fields()
        save_config(self.config)

    def _on_new_profile(self) -> None:
        name, ok = QInputDialog.getText(self, "新建接口方案", "输入新方案名称：")
        if not ok or not name.strip():
            return
        new_prof = ApiProfile(
            id=f"custom_{uuid.uuid4().hex[:6]}",
            name=name.strip(),
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            qps=15,
        )
        self.config.profiles.append(new_prof)
        self.config.active_profile_id = new_prof.id
        save_config(self.config)
        self._reload_profile_combo()

    def _on_delete_profile(self) -> None:
        if len(self.config.profiles) <= 1:
            QMessageBox.warning(self, "提示", "至少需要保留一套接口方案。")
            return
        cur_id = self.config.active_profile_id
        self.config.profiles = [p for p in self.config.profiles if p.id != cur_id]
        self.config.active_profile_id = self.config.profiles[0].id
        save_config(self.config)
        self._reload_profile_combo()

    def _on_toggle_key_visibility(self, checked: bool) -> None:
        self.edit_prof_key.setEchoMode(
            QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password
        )
        self.btn_toggle_key.setText("隐藏" if checked else "显示")

    def _on_api_key_text_edited(self, text: str) -> None:
        # 仅更新下拉框当前项的视觉标记，不直接改写共享运行配置，避免运行中队列将新 Key 发往旧地址
        idx = self.combo_profile.currentIndex()
        if idx < 0:
            return
        prof = self.config.active_profile()
        if prof.engine_type == "google":
            return
        has_key = bool(text.strip()) or bool(prof.api_key_env.strip() and os.environ.get(prof.api_key_env.strip(), "").strip())
        label = f"{prof.name}  ✓ 已配 Key" if has_key else prof.name
        self.combo_profile.setItemText(idx, label)

    def _on_key_editing_finished(self) -> None:
        # 填完 API Key 后静默自动拉取一次可用模型列表
        if self.edit_prof_key.text().strip() and self.edit_prof_url.text().strip():
            self._on_detect_models(silent=True)

    def _reset_model_button(self) -> None:
        self.btn_detect_models.setEnabled(self.config.active_profile().engine_type != "google")
        self.btn_detect_models.setText("自动检测模型")

    def _reset_test_button(self) -> None:
        self.btn_test_api.setEnabled(True)
        self.btn_test_api.setText("测试接口连通性")

    def _invalidate_api_requests(self) -> None:
        # 即使切回原方案或撤销文本编辑，也不能接受之前的响应。
        self._api_revision += 1
        self._reset_model_button()
        self._reset_test_button()
        self.api_status_hint.setStyleSheet("color: #57606a; font-size: 12px;")
        self.api_status_hint.setText(self._default_api_hint)

    def _api_request_context(self, sequence: int) -> _ApiRequestContext:
        prof = self.config.active_profile()
        return _ApiRequestContext(
            sequence, self._api_revision,
            (prof.id, prof.base_url, prof.api_key, prof.api_key_env, prof.engine_type),
        )

    def _start_api_request(
        self, profile: ApiProfile, request: Callable[[], None], failed: Callable[[str], None]
    ) -> None:
        def report_error(exc: Exception) -> None:
            if not self._shutting_down:
                failed(sanitize_error_text(str(exc), profile.resolved_api_key()))

        def worker() -> None:
            try:
                request()
            except Exception as exc:
                report_error(exc)

        try:
            threading.Thread(target=worker, daemon=True).start()
        except Exception as exc:
            report_error(exc)

    def _on_detect_models(self, silent: bool = False) -> None:
        self._save_ui_to_config()
        profile_snapshot = copy.deepcopy(self.config.active_profile())
        self._models_fetch_seq += 1
        context = self._api_request_context(self._models_fetch_seq)
        self.btn_detect_models.setEnabled(False)
        self.btn_detect_models.setText("检测中...")
        if not silent:
            self.api_status_hint.setStyleSheet("color: #1f6feb; font-size: 12px;")
            self.api_status_hint.setText("正在向服务商拉取可用模型列表...")

        def request() -> None:
            ok, models, msg = fetch_openai_models(profile_snapshot)
            self.models_fetched.emit(context, ok, models, msg, silent)

        self._start_api_request(
            profile_snapshot, request, lambda msg: self.models_fetched.emit(context, False, [], msg, silent)
        )

    def _on_models_fetched(
        self, context: _ApiRequestContext, ok: bool, models: list, msg: str, silent: bool
    ) -> None:
        if self._shutting_down or context.sequence != self._models_fetch_seq:
            return
        self._reset_model_button()
        if context != self._api_request_context(self._models_fetch_seq):
            return
        if ok and models:
            current = self.combo_prof_model.currentText().strip()
            self.combo_prof_model.blockSignals(True)
            self.combo_prof_model.clear()
            for model_id in models:
                self.combo_prof_model.addItem(model_id)
            if current in models:
                self.combo_prof_model.setCurrentText(current)
            else:
                preferred = next(
                    (
                        m
                        for m in models
                        if any(
                            k in m.lower()
                            for k in (
                                "deepseek-chat",
                                "deepseek-flash",
                                "claude-haiku-5",
                                "gemini-3.8-flash",
                                "gemini-3.5-flash-lite",
                                "qwen-plus",
                                "qwen3.8-flash",
                                "kimi-k3",
                                "glm-5.3-flash",
                                "glm-4-flash",
                                "doubao-seed-2",
                                "hy4-flash",
                                "gpt-6-luna",
                                "gpt-4o-mini",
                                "gpt-4o",
                            )
                        )
                    ),
                    models[0],
                )
                self.combo_prof_model.setCurrentText(preferred)
            self.combo_prof_model.blockSignals(False)
            self._save_ui_to_config()
            self._append_log(f"[模型检测] {msg}")
            self.api_status_hint.setStyleSheet("color: #15803d; font-size: 12px;")
            self.api_status_hint.setText(f"{msg}，当前选中：{self.combo_prof_model.currentText()}")
            if not silent:
                QMessageBox.information(self, "模型检测成功", f"{msg}，已在下拉框中列出。")
        else:
            self._append_log(f"[模型检测] {msg}")
            if not silent:
                self.api_status_hint.setStyleSheet("color: #b91c1c; font-size: 12px;")
                self.api_status_hint.setText(msg)
                QMessageBox.warning(self, "模型检测失败", msg)

    def _on_test_api(self) -> None:
        self._save_ui_to_config()
        profile_snapshot = copy.deepcopy(self.config.active_profile())
        self._connection_test_seq += 1
        context = self._api_request_context(self._connection_test_seq)
        self.btn_test_api.setEnabled(False)
        self.btn_test_api.setText("测试中...")
        self.api_status_hint.setStyleSheet("color: #1f6feb; font-size: 12px;")
        self.api_status_hint.setText("正在验证 API Key、余额与模型连通性...")

        def request() -> None:
            ok, msg = test_openai_connection(profile_snapshot)
            self.connection_tested.emit(context, ok, msg)

        self._start_api_request(
            profile_snapshot, request, lambda msg: self.connection_tested.emit(context, False, msg)
        )

    def _on_connection_tested(self, context: _ApiRequestContext, ok: bool, msg: str) -> None:
        if self._shutting_down or context.sequence != self._connection_test_seq:
            return
        self._reset_test_button()
        if context != self._api_request_context(self._connection_test_seq):
            return
        if ok:
            self.api_status_hint.setStyleSheet("color: #15803d; font-size: 12px;")
            self.api_status_hint.setText(msg)
            QMessageBox.information(self, "连通性测试通过", msg)
        else:
            self.api_status_hint.setStyleSheet("color: #b91c1c; font-size: 12px;")
            self.api_status_hint.setText(f"测试失败：{msg}")
            QMessageBox.warning(self, "连通性测试失败", msg)

    # ------------------------------------------------------------------
    # 翻译历史记录管理
    # ------------------------------------------------------------------
    def _refresh_history_table(self) -> None:
        if not hasattr(self, "history_table") or self.history_store is None:
            return
        # 刷新前按记录 ID 保存当前选择，防止新记录插入重排后选中行发生偏移
        prev_selected_ids = {it.id for it in self._selected_history_items()}
        search_kw = self.edit_history_search.text().strip() if hasattr(self, "edit_history_search") else ""
        status_filter = (
            str(self.combo_history_status.currentData() or "all")
            if hasattr(self, "combo_history_status")
            else "all"
        )
        try:
            items = self.history_store.list_items(search=search_kw, status_filter=status_filter, limit=500)
            stats = self.history_store.stats()
        except (sqlite3.Error, OSError) as exc:
            self.history_stats_label.setText(f"读取翻译历史失败：{exc}")
            return
        self.history_items = items
        self.history_stats_label.setText(
            f"共 {stats['total']} 条记录 · 成功 {stats['done']} · 跳过 {stats['skipped']} · 失败/中止 {stats['failed']}（当前显示 {len(items)} 条）"
        )

        status_label_map = {
            "done": ("已完成", "#15803d"),
            "skipped": ("已跳过", "#0369a1"),
            "failed": ("失败", "#b91c1c"),
            "cancelled": ("已中止", "#9a3412"),
        }

        self.history_table.clearSelection()
        self.history_table.setRowCount(len(items))
        for row, item in enumerate(items):
            ts_cell = QTableWidgetItem(item.created_at)
            ts_cell.setData(Qt.ItemDataRole.UserRole, item.id)

            title_cell = QTableWidgetItem(item.title)
            title_cell.setToolTip(f"原 PDF：{item.source_pdf}")

            src_cell = QTableWidgetItem(item.source)

            eng_text = f"{item.engine_name} · {item.model_name}" if item.model_name else item.engine_name
            eng_cell = QTableWidgetItem(eng_text)
            eng_cell.setToolTip(f"{eng_text}（{item.lang_pair}）")

            st_text, st_color = status_label_map.get(item.status, (item.status, "#334155"))
            st_cell = QTableWidgetItem(st_text)
            st_cell.setForeground(QColor(st_color))

            dur_text = f"{item.duration_sec:.1f}s" if item.duration_sec > 0 else "-"
            dur_cell = QTableWidgetItem(dur_text)

            out_str = item.primary_output_pdf
            if out_str:
                out_p = Path(out_str)
                if out_p.is_file():
                    out_cell = QTableWidgetItem(out_p.name)
                    out_cell.setForeground(QColor("#0969da"))
                    out_cell.setToolTip(f"双击打开：{out_str}")
                else:
                    out_cell = QTableWidgetItem(f"{out_p.name}（文件已移走）")
                    out_cell.setForeground(QColor("#8c959f"))
                    out_cell.setToolTip(f"文件不存在：{out_str}")
            elif item.error:
                out_cell = QTableWidgetItem(item.error)
                out_cell.setForeground(QColor("#b91c1c"))
                out_cell.setToolTip(item.error)
            else:
                out_cell = QTableWidgetItem("-")

            self.history_table.setItem(row, 0, ts_cell)
            self.history_table.setItem(row, 1, title_cell)
            self.history_table.setItem(row, 2, src_cell)
            self.history_table.setItem(row, 3, eng_cell)
            self.history_table.setItem(row, 4, st_cell)
            self.history_table.setItem(row, 5, dur_cell)
            self.history_table.setItem(row, 6, out_cell)

        if prev_selected_ids:
            sel_model = self.history_table.selectionModel()
            if sel_model is not None:
                from PySide6.QtCore import QItemSelectionModel

                for row, item in enumerate(items):
                    if item.id in prev_selected_ids:
                        sel_model.select(
                            self.history_table.model().index(row, 0),
                            QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
                        )

    def _selected_history_items(self) -> list[TranslationHistoryItem]:
        if not hasattr(self, "history_table"):
            return []
        sel_model = self.history_table.selectionModel()
        if sel_model is None:
            return []
        rows = sorted({idx.row() for idx in sel_model.selectedRows()})
        return [self.history_items[r] for r in rows if 0 <= r < len(self.history_items)]

    def _on_history_double_clicked(self, row: int, col: int) -> None:
        if not (0 <= row < len(self.history_items)):
            return
        item = self.history_items[row]
        if col == 1:
            src_p = Path(item.source_pdf)
            if src_p.is_file():
                open_path_in_os(src_p)
            else:
                QMessageBox.information(self, "提示", f"原 PDF 文件不存在或已移动：\n{item.source_pdf}")
            return
        out_str = item.primary_output_pdf
        if out_str and Path(out_str).is_file():
            open_path_in_os(Path(out_str))
        elif item.source_pdf and Path(item.source_pdf).is_file():
            open_path_in_os(Path(item.source_pdf))
        else:
            QMessageBox.information(self, "提示", "该记录对应的译文和原文件均不在原路径。")

    def _on_history_open_output(self, *, items: list[TranslationHistoryItem] | None = None) -> None:
        selected = items if items is not None else self._selected_history_items()
        if not selected:
            QMessageBox.information(self, "提示", "请先选中一条历史记录。")
            return
        item = selected[0]
        out_str = item.primary_output_pdf
        if out_str and Path(out_str).is_file():
            open_path_in_os(Path(out_str))
        else:
            QMessageBox.warning(self, "文件不存在", f"译文文件不存在或已被移动：\n{out_str or '（无输出文件）'}")

    def _on_history_open_source(self, *, items: list[TranslationHistoryItem] | None = None) -> None:
        selected = items if items is not None else self._selected_history_items()
        if not selected:
            QMessageBox.information(self, "提示", "请先选中一条历史记录。")
            return
        item = selected[0]
        if item.source_pdf and Path(item.source_pdf).is_file():
            open_path_in_os(Path(item.source_pdf))
        else:
            QMessageBox.warning(self, "文件不存在", f"原 PDF 文件不存在或已被移动：\n{item.source_pdf or '（无原文件路径）'}")

    def _on_history_open_folder(self, *, items: list[TranslationHistoryItem] | None = None) -> None:
        selected = items if items is not None else self._selected_history_items()
        if not selected:
            QMessageBox.information(self, "提示", "请先选中一条历史记录。")
            return
        item = selected[0]
        for cand in (item.primary_output_pdf, item.source_pdf):
            if cand:
                parent = Path(cand).parent
                if parent.is_dir():
                    open_path_in_os(parent)
                    return
        QMessageBox.warning(self, "目录不存在", "未找到原文件或译文所在目录。")

    def _on_history_requeue(self, *, items: list[TranslationHistoryItem] | None = None) -> None:
        selected = items if items is not None else self._selected_history_items()
        if not selected:
            QMessageBox.information(self, "提示", "请先选中要重新翻译的历史记录。")
            return
        valid_items = [it for it in selected if it.source_pdf and Path(it.source_pdf).is_file()]
        if not valid_items:
            QMessageBox.warning(self, "源文件缺失", "所选记录的原 PDF 文件已不存在，无法重新入队。")
            return
        added = 0
        for it in valid_items:
            if self._enqueue_pdf(Path(it.source_pdf), title=it.title, source="历史重翻"):
                added += 1
        self.tabs.setCurrentIndex(0)
        if added > 0:
            self.status_bar.showMessage(f"已将 {added} 篇论文重新加入翻译队列", 4000)
        else:
            self.status_bar.showMessage("所选论文已在当前等待队列中", 4000)

    def _on_history_delete_selected(self, *, target_ids: list[int] | None = None) -> None:
        if self.history_store is None:
            return
        ids = target_ids if target_ids is not None else [it.id for it in self._selected_history_items()]
        if not ids:
            return
        self.history_store.delete_many(ids)
        self._refresh_history_table()
        self.status_bar.showMessage(f"已删除 {len(ids)} 条翻译历史（不删除磁盘上的 PDF 文件）", 4000)

    def _on_history_clear_failed(self) -> None:
        if self.history_store is None:
            return
        removed = self.history_store.clear_failed()
        self._refresh_history_table()
        self.status_bar.showMessage(f"已清理 {removed} 条失败/中止记录", 4000)

    def _on_history_clear_all(self) -> None:
        if self.history_store is None:
            return
        reply = QMessageBox.question(
            self,
            "清空翻译历史",
            "确定清空全部翻译历史记录吗？（仅清除列表记录，不会删除已生成的 PDF 文件）",
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        self.history_store.clear_all()
        self._refresh_history_table()

    def _on_history_context_menu(self, pos) -> None:
        if self.history_store is None:
            return
        # 弹出菜单时锁定目标记录 ID，防止菜单打开期间新任务完成刷新表格导致误操作其他记录
        captured_ids = [it.id for it in self._selected_history_items()]
        if not captured_ids:
            return
        menu = QMenu(self)
        act_open_out = menu.addAction("打开双语/单语译文")
        act_open_src = menu.addAction("打开原版 PDF")
        act_open_dir = menu.addAction("打开所在目录")
        menu.addSeparator()
        act_requeue = menu.addAction("重新加入翻译队列")
        act_del = menu.addAction("删除选中记录")
        chosen = menu.exec(self.history_table.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        target_items = self.history_store.get_by_ids(captured_ids)
        if not target_items:
            return
        if chosen == act_open_out:
            self._on_history_open_output(items=target_items)
        elif chosen == act_open_src:
            self._on_history_open_source(items=target_items)
        elif chosen == act_open_dir:
            self._on_history_open_folder(items=target_items)
        elif chosen == act_requeue:
            self._on_history_requeue(items=target_items)
        elif chosen == act_del:
            self._on_history_delete_selected(target_ids=captured_ids)

    def _on_save_settings_clicked(self) -> None:
        self._save_ui_to_config()
        QMessageBox.information(self, "已保存", f"配置已保存到：\n{get_default_config_path()}")

    # ------------------------------------------------------------------
    # 在线检查更新与静默升级
    # ------------------------------------------------------------------
    def check_updates(self, silent: bool = False) -> None:
        """检查 GitHub Releases 最新版本。"""
        if self._shutting_down or self._update_dialog is not None:
            return
        if self._update_worker is not None and self._update_worker.isRunning():
            if not silent:
                self.status_bar.showMessage("正在检查更新，请稍候...", 3000)
            return
        if not silent:
            self._save_ui_to_config()
            self.btn_check_update.setEnabled(False)
            self.btn_check_update.setText("检查中...")
            self.status_bar.showMessage("正在检查在线更新...", 5000)
        self._update_check_silent = silent
        worker = _UpdateCheckWorker(
            github_mirror=self.config.github_mirror,
            force_api_verify=not silent,
        )
        self._update_worker = worker
        _RETAINED_THREADS.append(worker)
        worker.finished.connect(
            lambda w=worker: _RETAINED_THREADS.remove(w) if w in _RETAINED_THREADS else None
        )
        worker.finished_ok.connect(self._on_update_checked)
        worker.failed.connect(self._on_update_check_failed)
        worker.start()

    def _on_update_checked(self, result: UpdateCheckResult) -> None:
        if self._shutting_down:
            return
        self.btn_check_update.setEnabled(True)
        self.btn_check_update.setText("检查更新")
        silent = self._update_check_silent

        if not result.has_update or result.latest is None:
            if not silent:
                self.status_bar.showMessage(f"当前已是最新版本 v{APP_VERSION}", 4000)
                QMessageBox.information(
                    self,
                    "检查更新",
                    f"当前 科研论文双语翻译工具 v{APP_VERSION} 已是最新版本。",
                )
            return

        info = result.latest
        if silent and self.config.skipped_update_version == info.version:
            return

        if self._update_dialog is not None:
            return

        self.status_bar.showMessage(f"发现新版本 v{info.version}", 6000)
        dlg = UpdateDialog(
            info,
            github_mirror=self.config.github_mirror,
            parent=self,
            get_worker_pid=lambda: self._worker.active_worker_pid if self._worker else 0,
        )
        self._update_dialog = dlg
        try:
            dlg.skip_requested.connect(self._on_skip_update_version)
            dlg.install_ready.connect(self._quit_for_update)
            dlg.exec()
        finally:
            self._update_dialog = None
            dlg.deleteLater()

    def _on_skip_update_version(self, version: str) -> None:
        self.config.skipped_update_version = version
        save_config(self.config)
        self.status_bar.showMessage(f"已跳过版本 v{version} 提醒（仍可随时手动检查更新）", 4000)

    def _on_update_check_failed(self, err: str) -> None:
        if self._shutting_down:
            return
        self.btn_check_update.setEnabled(True)
        self.btn_check_update.setText("检查更新")
        if self._update_check_silent:
            return
        self.status_bar.showMessage(f"检查更新失败：{err}", 6000)
        QMessageBox.warning(
            self,
            "检查更新失败",
            f"无法获取最新版本信息：\n{err}\n\n请检查网络连接，或稍后重试。",
        )

    # ------------------------------------------------------------------
    # 系统托盘与退出生命周期
    # ------------------------------------------------------------------
    def _setup_tray(self) -> None:
        if (
            os.environ.get("PYTEST_CURRENT_TEST")
            or os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen"
            or not QSystemTrayIcon.isSystemTrayAvailable()
        ):
            self._tray = None
            return

        icon = self.windowIcon()
        if icon.isNull():
            app = QApplication.instance()
            if app is not None:
                icon = app.windowIcon()
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip(f"科研论文双语翻译工具 v{APP_VERSION}")

        menu = QMenu(self)
        act_show = QAction("打开主界面", self)
        act_show.triggered.connect(self.show_and_raise)
        menu.addAction(act_show)

        act_update = QAction("检查更新", self)
        act_update.triggered.connect(self._on_tray_check_updates)
        menu.addAction(act_update)

        menu.addSeparator()
        act_quit = QAction("退出软件", self)
        act_quit.triggered.connect(self.quit_application)
        menu.addAction(act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        self._tray = tray

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_and_raise()

    def _on_tray_check_updates(self) -> None:
        self.show_and_raise()
        self.check_updates(silent=False)

    def show_and_raise(self) -> None:
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def quit_application(self) -> None:
        """显式退出整个应用（绕过最小化到托盘拦截）。"""
        self._force_quit = True
        if self._tray is not None:
            self._tray.hide()
        self.close()

    def _quit_for_update(self) -> None:
        """收到安装器拉起通知后立即优雅释放桥接与翻译子进程并退出主进程，供静默安装覆盖文件。"""
        self.quit_application()

    def closeEvent(self, event) -> None:
        if (
            not self._force_quit
            and not self._shutting_down
            and self.chk_minimize_to_tray.isChecked()
            and self._tray is not None
            and self._tray.isVisible()
        ):
            self._save_ui_to_config()
            event.ignore()
            self.hide()
            return

        if not self._shutting_down:
            self._shutting_down = True
            self._save_ui_to_config()
            if self._tray is not None:
                self._tray.hide()
            if self._update_dialog is not None and self._update_dialog.isVisible():
                self._update_dialog.reject()
            if self._worker is not None and self._worker.isRunning():
                self._worker.stop_processing()
                _wait_for_thread(self._worker, 5000)
            if self._update_worker is not None and self._update_worker.isRunning():
                self._update_worker.cancel()
                _wait_for_thread(self._update_worker, 1500)
            self._update_worker = None
            self._stop_bridge()
            # 桌面入口关闭了 quitOnLastWindowClosed，等已排队的任务结果回写后再退出。
            if QApplication.platformName() != "offscreen" or QThread.currentThread().loopLevel() > 0:
                QTimer.singleShot(0, _quit_when_threads_finish)
        super().closeEvent(event)
