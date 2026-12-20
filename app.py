"""科研论文双语翻译桌面工具启动入口（支持 GUI 与 --worker 流式翻译子进程双模式）。"""

from __future__ import annotations

import ctypes
import multiprocessing
import sys
from pathlib import Path

if getattr(sys, "frozen", False):
    ROOT_DIR = Path(sys.executable).resolve().parent
    APP_CODE_DIR = ROOT_DIR / "_internal" / "app_code"
    if APP_CODE_DIR.is_dir() and str(APP_CODE_DIR) not in sys.path:
        sys.path.insert(0, str(APP_CODE_DIR))
else:
    ROOT_DIR = Path(__file__).resolve().parent
    SRC_DIR = ROOT_DIR / "src"
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))


def _set_windows_app_id() -> None:
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "local.research.paper_bilingual_translator"
            )
        except Exception:
            pass


def _load_app_icon():
    from PySide6.QtGui import QIcon

    for name in ("app_icon.ico", "app_icon.png"):
        path = ROOT_DIR / "assets" / name
        if path.is_file():
            return QIcon(str(path))
    return QIcon()


def main() -> int:
    multiprocessing.freeze_support()

    # 兼容开发模式 `--worker` 调用；使用动态导入避免 PyInstaller 将翻译内核字节码重复打入 GUI 主 exe
    if len(sys.argv) >= 2 and sys.argv[1] == "--worker":
        import importlib

        engine_worker = importlib.import_module("engine_worker")
        return engine_worker.main(sys.argv[2:])

    from PySide6.QtWidgets import QApplication
    from main_window import MainWindow, apply_light_theme

    _set_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName("科研论文双语翻译工具")
    app.setQuitOnLastWindowClosed(False)
    apply_light_theme(app)
    icon = _load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)
    window = MainWindow()
    if not icon.isNull():
        window.setWindowIcon(icon)
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
