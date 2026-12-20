"""PyInstaller 冻结版翻译子进程极薄启动器（优先从 _internal/app_code 加载最新业务代码）。"""

from __future__ import annotations

import multiprocessing
import sys
from pathlib import Path


def _bootstrap_app_code_path() -> None:
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        for candidate in (exe_dir / "app_code", exe_dir / "_internal" / "app_code"):
            if candidate.is_dir():
                s = str(candidate)
                if s not in sys.path:
                    sys.path.insert(0, s)
                break
    else:
        src_dir = Path(__file__).resolve().parent
        s = str(src_dir)
        if s not in sys.path:
            sys.path.insert(0, s)


def main() -> int:
    multiprocessing.freeze_support()
    _bootstrap_app_code_path()
    import engine_worker

    return engine_worker.main(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
