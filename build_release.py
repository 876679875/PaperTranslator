"""一键打包脚本：校验版本一致性、自动预热离线模型与字体、构建 PyInstaller 双入口产物、编译 Inno Setup 完整/增量安装包并生成校验清单。"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
SRC_DIR = ROOT_DIR / "src"
sys.path.insert(0, str(SRC_DIR))

from config import APP_VERSION, GITHUB_REPO, RUNTIME_REVISION  # noqa: E402
from engine_worker import BUNDLED_CN_EN_FONTS  # noqa: E402
from updater import is_valid_version  # noqa: E402

APP_NAME = "科研论文双语翻译工具"
DIST_ROOT = ROOT_DIR / "dist"
BUILD_ROOT = ROOT_DIR / "build"
APP_DIST_DIR = DIST_ROOT / APP_NAME
RELEASE_OUT_DIR = ROOT_DIR / "release_out"

REQUIRED_RAPIDOCR_MODELS = (
    "PP-OCRv6_det_small.onnx",
    "PP-OCRv6_rec_small.onnx",
    "ch_ppocr_mobile_v2.0_cls_mobile.onnx",
)

EXCLUDE_MODULES = [
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2",
    "PySide6.QtNetwork",
    "PySide6.QtSql",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtTest",
    "PySide6.QtXml",
    "PySide6.QtConcurrent",
    "PySide6.QtDBus",
    "PySide6.QtPrintSupport",
    "PySide6.QtWebSockets",
    "PySide6.QtWebChannel",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtUiTools",
    "tkinter",
    "matplotlib",
    "pytest",
    "pyzipper",
    "Cryptodome",
    "IPython",
    "jupyter",
    "notebook",
    "torch",
    "torchvision",
    "paddle",
    "paddlepaddle",
    "tensorrt",
    "rapidocr.inference_engine.pytorch",
    "rapidocr.inference_engine.paddle",
    "rapidocr.inference_engine.tensorrt",
]

# GUI 主进程无需打包的翻译内核与重型科学计算包（仅打入 _internal/pbt_worker.exe，避免双份 ~25 MB PYZ 冗余）
GUI_ONLY_EXCLUDES = [
    "babeldoc",
    "rapidocr",
    "engine_worker",
    "cv2",
    "scipy",
    "sklearn",
    "skimage",
    "onnx",
    "onnxruntime",
    "openai",
    "httpx",
    "httpcore",
    "tiktoken",
    "tiktoken_ext",
    "shapely",
    "pyclipper",
    "omegaconf",
    "numpy",
    "PIL",
    "lxml",
    "cryptography",
    "rich",
    "peewee",
    "yaml",
]

# 打包后可安全删除的未用 Qt 与 OpenCV 视频编解码二进制（PDF 翻译无需 FFmpeg 视频库，省 ~39 MB）
PRUNE_QT_GLOBS = [
    "Qt6Quick*.dll",
    "Qt6Qml*.dll",
    "Qt6Network*.dll",
    "Qt6OpenGL*.dll",
    "Qt6Sql*.dll",
    "Qt6Svg*.dll",
    "Qt6Pdf*.dll",
    "Qt6VirtualKeyboard*.dll",
    "Qt6ShaderTools*.dll",
    "opengl32sw.dll",
    "d3dcompiler_47.dll",
]

PRUNE_INTERNAL_GLOBS = [
    "cv2/opencv_videoio_ffmpeg*.dll",
]


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _dir_size_mb(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return round(total / (1024 * 1024), 1)


def find_iscc() -> Path | None:
    found = shutil.which("ISCC") or shutil.which("iscc")
    if found:
        return Path(found)
    candidates = [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Inno Setup 6" / "ISCC.exe")
    for p in candidates:
        if p.exists():
            return p
    return None


def verify_version_consistency(target_version: str) -> None:
    """强制校验 --version、src/config.py、pyproject.toml 与 version_info.txt 四处版本完全一致。"""
    if not is_valid_version(target_version):
        raise ValueError(f"版本号必须严格符合 X.Y.Z 格式，收到：{target_version!r}")

    if APP_VERSION != target_version:
        raise RuntimeError(
            f"版本不一致：目标版本为 {target_version}，但 src/config.py 中 APP_VERSION 为 {APP_VERSION}"
        )

    pyproject_text = (ROOT_DIR / "pyproject.toml").read_text(encoding="utf-8")
    m_py = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', pyproject_text)
    if not m_py or m_py.group(1) != target_version:
        actual = m_py.group(1) if m_py else "<未找到>"
        raise RuntimeError(
            f"版本不一致：目标版本为 {target_version}，但 pyproject.toml 中为 {actual}"
        )

    ver_info_path = ROOT_DIR / "version_info.txt"
    if not ver_info_path.is_file():
        raise FileNotFoundError(f"缺少 Windows 版本信息文件：{ver_info_path}")
    ver_info_text = ver_info_path.read_text(encoding="utf-8")
    parts = tuple(int(x) for x in target_version.split(".")) + (0,)
    expected_tuple = f"({parts[0]}, {parts[1]}, {parts[2]}, {parts[3]})"
    expected_str = f"{target_version}.0"
    if f"filevers={expected_tuple}" not in ver_info_text or f"prodvers={expected_tuple}" not in ver_info_text:
        raise RuntimeError(f"version_info.txt 中的 filevers/prodvers 未同步为 {expected_tuple}")
    if (
        f"StringStruct('FileVersion', '{expected_str}')" not in ver_info_text
        or f"StringStruct('ProductVersion', '{expected_str}')" not in ver_info_text
    ):
        raise RuntimeError(f"version_info.txt 中的 FileVersion/ProductVersion 未同步为 {expected_str}")


def extract_changelog_notes(version: str, readme_path: Path | None = None) -> str:
    """从 README.md 的「## 更新日志」中自动提取指定版本（### vX.Y.Z）的详细更新说明。"""
    target_file = readme_path or (ROOT_DIR / "README.md")
    if not target_file.is_file():
        return ""
    text = target_file.read_text(encoding="utf-8")
    ver = version.strip().lstrip("vV")
    pattern = re.compile(
        rf"(?ms)^###\s+v?{re.escape(ver)}\s*$\n(.*?)(?=^###\s+|^##\s+|^---\s*$|\Z)"
    )
    match = pattern.search(text)
    if not match:
        return ""
    return match.group(1).strip()


def _find_rapidocr_models_dir() -> Path:
    import rapidocr

    return Path(rapidocr.__file__).resolve().parent / "models"


def _is_rapidocr_models_complete(models_dir: Path) -> bool:
    for name in REQUIRED_RAPIDOCR_MODELS:
        p = models_dir / name
        if not p.is_file() or p.stat().st_size <= 0:
            return False
    return True


def _is_babeldoc_cache_complete(cache_dir: Path) -> bool:
    models_dir = cache_dir / "models"
    models_ok = models_dir.is_dir() and any(
        f.is_file() and f.stat().st_size > 0 for f in models_dir.rglob("*.onnx")
    )
    cmap_dir = cache_dir / "cmap"
    cmap_ok = cmap_dir.is_dir() and any(
        f.is_file() and f.stat().st_size > 0 for f in cmap_dir.rglob("*")
    )
    tiktoken_dir = cache_dir / "tiktoken"
    tiktoken_ok = tiktoken_dir.is_dir() and any(
        f.is_file() and f.stat().st_size > 0 for f in tiktoken_dir.rglob("*")
    )
    fonts_dir = cache_dir / "fonts"
    fonts_ok = fonts_dir.is_dir() and all(
        (fonts_dir / f).is_file() and (fonts_dir / f).stat().st_size > 0 for f in BUNDLED_CN_EN_FONTS
    )
    return models_ok and cmap_ok and tiktoken_ok and fonts_ok


def ensure_offline_assets(allow_download: bool) -> None:
    """校验离线 RapidOCR 模型与精简版 babeldoc 缓存完整；在 CI 中加 --download-assets 时自动拉取。"""
    rapid_dir = _find_rapidocr_models_dir()
    if not _is_rapidocr_models_complete(rapid_dir):
        if not allow_download:
            raise FileNotFoundError(
                f"离线 RapidOCR 模型不完整（缺少 {REQUIRED_RAPIDOCR_MODELS}）：{rapid_dir}（可加 --download-assets 自动拉取）"
            )
        print("[assets] 正在自动拉取 RapidOCR 离线 ONNX 模型...")
        from rapidocr import RapidOCR

        _ = RapidOCR()
        if not _is_rapidocr_models_complete(rapid_dir):
            missing = [n for n in REQUIRED_RAPIDOCR_MODELS if not (rapid_dir / n).is_file()]
            raise RuntimeError(f"RapidOCR 模型拉取后仍缺少：{missing}")

    engine_home = ROOT_DIR / "data" / "engine_home"
    babeldoc_cache = engine_home / ".cache" / "babeldoc"
    if not _is_babeldoc_cache_complete(babeldoc_cache):
        if not allow_download:
            raise FileNotFoundError(
                f"本地 babeldoc 预置缓存不完整：{babeldoc_cache}（可加 --download-assets 自动拉取）"
            )
        print("[assets] 正在自动预热 babeldoc 版面模型、cmap、tiktoken 与 15 个常用中英文字体...")
        babeldoc_cache.mkdir(parents=True, exist_ok=True)
        warmup_code = """
import asyncio, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd() / "src"))
import httpx
from babeldoc.assets import assets
from tiktoken import encoding_for_model
from engine_worker import BUNDLED_CN_EN_FONTS

async def main():
    _ = encoding_for_model("gpt-4o")
    async with httpx.AsyncClient(timeout=120.0) as client:
        await asyncio.gather(
            assets.get_doclayout_onnx_model_path_async(client),
            assets.download_all_cmaps_async(client),
        )
        fastest, meta = await assets.get_fastest_upstream_for_font(client)
        if not fastest or not meta:
            raise RuntimeError("无法获取 babeldoc 字体源")
        for font_name in sorted(BUNDLED_CN_EN_FONTS):
            print(f"[assets] ensuring font: {font_name}", flush=True)
            await assets.get_font_and_metadata_async(
                font_name,
                client=client,
                fastest_upstream=fastest,
                font_metadata=meta,
            )

asyncio.run(main())
"""
        env = os.environ.copy()
        env["USERPROFILE"] = str(engine_home)
        env["HOME"] = str(engine_home)
        env["PYTHONUTF8"] = "1"
        subprocess.run(
            [sys.executable, "-c", warmup_code],
            cwd=str(ROOT_DIR),
            env=env,
            check=True,
        )
        if not _is_babeldoc_cache_complete(babeldoc_cache):
            raise RuntimeError(f"babeldoc 缓存预热完成后仍不完整：{babeldoc_cache}")


def _write_worker_version_info(target_version: str) -> Path:
    """为 pbt_worker.exe 生成独立 Windows 版本资源，保持版本号同步并区分文件名与描述。"""
    parts = tuple(int(x) for x in target_version.split(".")) + (0,)
    ver_str = f"{target_version}.0"
    out_path = BUILD_ROOT / "worker_version_info.txt"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={parts},
    prodvers={parts},
    mask=0x3F,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo(
      [
        StringTable(
          '080404B0',
          [
            StringStruct('CompanyName', 'PaperTranslator'),
            StringStruct('FileDescription', 'PaperTranslator 翻译核心子进程'),
            StringStruct('FileVersion', '{ver_str}'),
            StringStruct('InternalName', 'pbt_worker'),
            StringStruct('OriginalFilename', 'pbt_worker.exe'),
            StringStruct('ProductName', '科研论文双语翻译工具'),
            StringStruct('ProductVersion', '{ver_str}'),
          ]
        )
      ]
    ),
    VarFileInfo([VarStruct('Translation', [2052, 1200])])
  ]
)
"""
    out_path.write_text(content, encoding="utf-8")
    return out_path


# 外置到 _internal/app_code/ 的纯业务模块（常规增量更新只替换此目录，无需重写 30 MB 第三方库 PYZ）
APP_CODE_MODULES: tuple[str, ...] = (
    "bridge_server",
    "config",
    "engine_worker",
    "glossary",
    "history",
    "library_scanner",
    "main_window",
    "runner",
    "updater",
)
STARTER_GLOSSARY_NAME = "通用科研术语表.csv"


def _copy_starter_glossary(destination: Path) -> None:
    # 即使复用 dist，也绝不采信可写数据目录中的同名 CSV。
    template = ROOT_DIR / "assets" / "default_glossaries" / STARTER_GLOSSARY_NAME
    glossary_dir = destination / "data" / "glossaries"
    glossary_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(template, glossary_dir / STARTER_GLOSSARY_NAME)


def _build_metadata(code_dir: Path) -> dict:
    return {
        "version": APP_VERSION,
        "runtime_revision": RUNTIME_REVISION,
        "module_hashes": {name: compute_sha256(code_dir / f"{name}.py") for name in APP_CODE_MODULES},
    }


def _runtime_metadata() -> str:
    return f"[Runtime]\nRuntimeRevision={RUNTIME_REVISION}\nAppVersion={APP_VERSION}\n"


def _write_build_metadata(internal_dir: Path) -> None:
    metadata = _build_metadata(internal_dir / "app_code")
    (internal_dir / "runtime_meta.ini").write_text(_runtime_metadata(), encoding="ascii")
    (internal_dir / "build_meta.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )


def verify_reusable_dist(dist_app_dir: Path) -> None:
    """复用前同时校验构建记录、当前源码和实际待分发的业务代码。"""
    internal = dist_app_dir / "_internal"
    try:
        recorded = json.loads((internal / "build_meta.json").read_text(encoding="utf-8"))
        runtime = (internal / "runtime_meta.ini").read_text(encoding="ascii")
        expected = _build_metadata(SRC_DIR)
        actual = _build_metadata(internal / "app_code")
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"无法校验复用产物，请移除 --skip-pyinstaller 重新构建：{exc}") from exc
    if (
        recorded != expected
        or type(recorded["runtime_revision"]) is not int
        or actual != expected
        or runtime != _runtime_metadata()
    ):
        raise RuntimeError("构建元数据、版本或模块哈希不一致，请移除 --skip-pyinstaller 重新构建")


def _write_spec_file(version: str) -> Path:
    spec_path = ROOT_DIR / f"{APP_NAME}.spec"
    excludes_repr = repr(EXCLUDE_MODULES)
    gui_excludes_repr = repr(EXCLUDE_MODULES + GUI_ONLY_EXCLUDES)
    icon_repr = repr(str(ROOT_DIR / "assets" / "app_icon.ico"))
    version_file_repr = repr(str(ROOT_DIR / "version_info.txt"))
    worker_version_file_repr = repr(str(_write_worker_version_info(version)))
    src_repr = repr(str(SRC_DIR))
    app_script_repr = repr(str(ROOT_DIR / "app.py"))
    worker_script_repr = repr(str(SRC_DIR / "worker_entry.py"))
    app_code_mods_repr = repr(set(APP_CODE_MODULES))

    spec_content = f'''# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_dynamic_libs, collect_submodules

babeldoc_datas, babeldoc_bins, babeldoc_hidden = collect_all("babeldoc")
rapidocr_datas = collect_data_files("rapidocr")
rapidocr_hidden = [
    m for m in collect_submodules("rapidocr")
    if not any(skip in m for skip in (".pytorch", ".paddle", ".tensorrt"))
]
extra_bins = []
for pkg in ("onnxruntime", "rtree", "freetype", "hyperscan", "shapely"):
    extra_bins += collect_dynamic_libs(pkg)

gui_hidden = [
    "main_window",
    "config",
    "glossary",
    "history",
    "runner",
    "library_scanner",
    "bridge_server",
    "updater",
    "fitz",
    "pymupdf",
]

worker_hidden = (
    babeldoc_hidden
    + rapidocr_hidden
    + [
        "tiktoken_ext",
        "tiktoken_ext.openai_public",
        "pyclipper",
        "shapely",
        "omegaconf",
        "colorlog",
        "engine_worker",
    ]
)

gui_a = Analysis(
    [{app_script_repr}],
    pathex=[{src_repr}],
    binaries=[],
    datas=[],
    hiddenimports=gui_hidden,
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes={gui_excludes_repr},
    noarchive=False,
)

worker_a = Analysis(
    [{worker_script_repr}],
    pathex=[{src_repr}],
    binaries=babeldoc_bins + extra_bins,
    datas=babeldoc_datas + rapidocr_datas,
    hiddenimports=worker_hidden,
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes={excludes_repr} + ["PySide6", "shiboken6"],
    noarchive=False,
)

MERGE((gui_a, "gui", "{APP_NAME}"), (worker_a, "worker", "pbt_worker"))

# 从 PYZ 归档中剔除纯业务模块，确保运行期 100% 从 _internal/app_code/ 加载最新增量代码
_APP_CODE_MODS = {app_code_mods_repr}
gui_a.pure = [item for item in gui_a.pure if item[0] not in _APP_CODE_MODS]
worker_a.pure = [item for item in worker_a.pure if item[0] not in _APP_CODE_MODS]

gui_pyz = PYZ(gui_a.pure)
gui_exe = EXE(
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name="{APP_NAME}",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon={icon_repr},
    version={version_file_repr},
)

worker_pyz = PYZ(worker_a.pure)
worker_exe = EXE(
    worker_pyz,
    worker_a.scripts,
    [],
    exclude_binaries=True,
    name="pbt_worker",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    contents_directory=".",
    icon={icon_repr},
    version={worker_version_file_repr},
)

coll = COLLECT(
    gui_exe,
    gui_a.binaries,
    gui_a.datas,
    worker_exe,
    worker_a.binaries,
    worker_a.datas,
    strip=False,
    upx=False,
    name="{APP_NAME}",
)
'''
    spec_path.write_text(spec_content, encoding="utf-8")
    return spec_path


def run_pyinstaller(version: str) -> None:
    if (APP_DIST_DIR / "data" / "config.json").exists():
        raise RuntimeError(
            f"检测到 {APP_DIST_DIR / 'data' / 'config.json'} 存在个人配置！为防止覆盖清空或隐私泄露，已中止打包，请先手动移走。"
        )
    if APP_DIST_DIR.exists():
        shutil.rmtree(APP_DIST_DIR)
    if BUILD_ROOT.exists():
        shutil.rmtree(BUILD_ROOT)

    spec_path = _write_spec_file(version)
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        str(spec_path),
    ]

    print("[1/4] 正在运行 PyInstaller 双入口共享依赖打包...")
    subprocess.run(cmd, cwd=ROOT_DIR, check=True)


def prune_qt_binaries() -> None:
    print("[2/4] 正在裁剪未使用的 Qt 组件、多语种包与 OpenCV 视频编解码库...")
    internal_dir = APP_DIST_DIR / "_internal"
    pyside_dir = internal_dir / "PySide6"
    if pyside_dir.is_dir():
        for pattern in PRUNE_QT_GLOBS:
            for file_path in pyside_dir.rglob(pattern):
                try:
                    file_path.unlink()
                except OSError:
                    pass

        for unused_dir_name in ("qml", "metatypes", "typesystems", "include", "glue"):
            target = pyside_dir / unused_dir_name
            if target.is_dir():
                shutil.rmtree(target, ignore_errors=True)

        trans_dir = pyside_dir / "translations"
        if trans_dir.is_dir():
            for qm in trans_dir.glob("*.qm"):
                if qm.name.lower() not in ("qtbase_zh_cn.qm", "qt_zh_cn.qm"):
                    qm.unlink(missing_ok=True)

    # 移除 PDF 翻译不使用的 OpenCV FFmpeg 视频编解码库（约 39 MB）
    for rel_glob in PRUNE_INTERNAL_GLOBS:
        for file_path in internal_dir.glob(rel_glob):
            try:
                file_path.unlink()
            except OSError:
                pass


def copy_runtime_resources() -> None:
    print("[3/4] 正在写入图标、Zotero 插件、示例术语表与只读中英字体预置缓存...")

    # 0. 将 pbt_worker.exe 收进 _internal/ 目录，外层目录仅保留主程序，避免误点
    root_worker = APP_DIST_DIR / "pbt_worker.exe"
    internal_worker = APP_DIST_DIR / "_internal" / "pbt_worker.exe"
    if root_worker.is_file():
        if internal_worker.exists():
            internal_worker.unlink()
        shutil.move(str(root_worker), str(internal_worker))

    # 0.2 写入外置纯业务代码目录 _internal/app_code/（常规增量更新只需更新此目录，包体约 1.2 MB）
    import py_compile

    app_code_dir = APP_DIST_DIR / "_internal" / "app_code"
    if app_code_dir.exists():
        shutil.rmtree(app_code_dir)
    app_code_dir.mkdir(parents=True, exist_ok=True)
    for mod_name in APP_CODE_MODULES:
        src_py = SRC_DIR / f"{mod_name}.py"
        if not src_py.is_file():
            raise FileNotFoundError(f"缺少必需的业务源码模块：{src_py}")
        dst_py = app_code_dir / f"{mod_name}.py"
        shutil.copy2(src_py, dst_py)
        py_compile.compile(str(dst_py), doraise=True)
    # 清理 py_compile 产生的 __pycache__，保持分发目录干净且跨 Python 补丁版本无多余字节码
    shutil.rmtree(app_code_dir / "__pycache__", ignore_errors=True)

    # 0.5 补齐 delvewheel 的 hyperscan.libs 与 shapely.libs（防止 PyInstaller DLL 去重导致扩展加载失败）
    import site

    for lib_dir_name in ("hyperscan.libs", "shapely.libs"):
        for sp_raw in site.getsitepackages():
            src_libs = Path(sp_raw) / lib_dir_name
            if src_libs.is_dir():
                dst_libs = APP_DIST_DIR / "_internal" / lib_dir_name
                dst_libs.mkdir(parents=True, exist_ok=True)
                for dll in src_libs.glob("*.dll"):
                    shutil.copy2(dll, dst_libs / dll.name)
                break

    # 1. 图标
    dst_assets = APP_DIST_DIR / "assets"
    dst_assets.mkdir(parents=True, exist_ok=True)
    for name in ("app_icon.ico", "app_icon.png"):
        src = ROOT_DIR / "assets" / name
        if src.is_file():
            shutil.copy2(src, dst_assets / name)

    # 2. Zotero 7-10 插件包（构建前从源码重新生成，确保 XPI 与源码一致）
    build_xpi_script = ROOT_DIR / "zotero-plugin" / "build_xpi.py"
    if build_xpi_script.is_file():
        subprocess.run([sys.executable, str(build_xpi_script)], cwd=ROOT_DIR, check=True)
    dst_zotero = APP_DIST_DIR / "zotero-plugin"
    dst_zotero.mkdir(parents=True, exist_ok=True)
    xpi = ROOT_DIR / "zotero-plugin" / "paper-translator-zotero7.xpi"
    if not xpi.is_file():
        raise FileNotFoundError(f"缺少必需的 Zotero 7 插件包：{xpi}")
    shutil.copy2(xpi, dst_zotero / xpi.name)

    # 3. 仅从仓库的只读模板生成示例术语表
    _copy_starter_glossary(APP_DIST_DIR)

    # 4. 只读预置 babeldoc 缓存（独立存放于 bundled_cache/babeldoc，与用户可写目录解耦）
    src_cache = ROOT_DIR / "data" / "engine_home" / ".cache" / "babeldoc"
    dst_cache = APP_DIST_DIR / "bundled_cache" / "babeldoc"
    if src_cache.is_dir():
        for sub in ("models", "cmap", "tiktoken"):
            if (src_cache / sub).is_dir():
                shutil.copytree(src_cache / sub, dst_cache / sub, dirs_exist_ok=True)
        src_fonts = src_cache / "fonts"
        dst_fonts = dst_cache / "fonts"
        dst_fonts.mkdir(parents=True, exist_ok=True)
        copied_fonts = 0
        if src_fonts.is_dir():
            for font_name in sorted(BUNDLED_CN_EN_FONTS):
                font_file = src_fonts / font_name
                if font_file.is_file():
                    shutil.copy2(font_file, dst_fonts / font_name)
                    copied_fonts += 1
        print(f"    已内置常用中英字体：{copied_fonts}/{len(BUNDLED_CN_EN_FONTS)} 个（其他语种按需自动下载）")

    # 5. 使用说明
    readme = ROOT_DIR / "README.md"
    if readme.is_file():
        shutil.copy2(readme, APP_DIST_DIR / "使用说明.md")

    # 6. 安全红线断言：发现个人 config.json 直接中止而不是静默删除
    leaked_cfg = APP_DIST_DIR / "data" / "config.json"
    if leaked_cfg.exists():
        raise RuntimeError(f"安全阻断：打包目录中检测到私有配置文件 {leaked_cfg}，已中止！")
    _write_build_metadata(APP_DIST_DIR / "_internal")


def assert_staging_clean(staging_dir: Path) -> None:
    """对最终白名单 staging 目录执行零隐私审计，防止任何个人配置、日志、数据库或用户术语表混入分发包。"""
    forbidden_names = {
        "config.json",
        "cache.v1.db",
        "cache.v1.db-shm",
        "cache.v1.db-wal",
    }
    forbidden_dirs = {"logs", "updates", "engine_home"}
    for path in staging_dir.rglob("*"):
        rel = path.relative_to(staging_dir)
        parts_lower = [p.lower() for p in rel.parts]
        if any(d in parts_lower for d in forbidden_dirs):
            raise RuntimeError(f"隐私安全阻断：分发目录包含禁止目录项 {rel}")
        if path.is_file():
            low_name = path.name.lower()
            if (
                low_name in forbidden_names
                or low_name.startswith("history.db")
                or low_name.endswith(".log")
                or ".corrupt" in low_name
            ):
                raise RuntimeError(f"隐私安全阻断：分发目录包含敏感文件 {rel}")
            if (
                len(rel.parts) >= 3
                and rel.parts[0].lower() == "data"
                and rel.parts[1].lower() == "glossaries"
                and path.name != STARTER_GLOSSARY_NAME
            ):
                raise RuntimeError(f"隐私安全阻断：检测到非官方白名单术语表 {rel}")


def stage_clean_dist(dist_app_dir: Path, staging_dir: Path) -> None:
    """使用严格白名单方式复制干净的程序文件，严格隔离任何用户私有配置、日志与自建术语表。"""
    if (dist_app_dir / "data" / "config.json").exists():
        raise RuntimeError(
            f"检测到 {dist_app_dir / 'data' / 'config.json'} 存在个人配置！为防止隐私泄露已终止打包。"
        )
    exe_src = dist_app_dir / f"{APP_NAME}.exe"
    internal_src = dist_app_dir / "_internal"
    worker_src = internal_src / "pbt_worker.exe"
    required = [exe_src, worker_src]
    required.extend(internal_src / "app_code" / f"{name}.py" for name in APP_CODE_MODULES)
    for path in required:
        if not path.is_file():
            raise FileNotFoundError(f"打包产物不完整，缺少必需文件：{path}")

    staging_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exe_src, staging_dir / exe_src.name)
    shutil.copytree(internal_src, staging_dir / "_internal")

    for dir_name in ("assets", "zotero-plugin", "bundled_cache"):
        src_d = dist_app_dir / dir_name
        if src_d.is_dir():
            shutil.copytree(src_d, staging_dir / dir_name)

    _copy_starter_glossary(staging_dir)

    manual_src = dist_app_dir / "使用说明.md"
    if manual_src.is_file():
        shutil.copy2(manual_src, staging_dir / manual_src.name)

    assert_staging_clean(staging_dir)


def build_manifest(
    *,
    version: str,
    repo: str,
    runtime_revision: int,
    notes: str,
    setup_exe: Path,
    update_exe: Path,
) -> dict:
    tag = f"v{version}"
    base_dl = f"https://github.com/{repo}/releases/download/{tag}"
    return {
        "version": version,
        "tag": tag,
        "runtime_revision": runtime_revision,
        "release_url": f"https://github.com/{repo}/releases/tag/{tag}",
        "notes": notes.strip() or f"科研论文双语翻译工具 v{version} 正式发布。",
        "installer": {
            "name": setup_exe.name,
            "url": f"{base_dl}/{setup_exe.name}",
            "sha256": compute_sha256(setup_exe),
            "size": setup_exe.stat().st_size,
        },
        "patch": {
            "name": update_exe.name,
            "url": f"{base_dl}/{update_exe.name}",
            "sha256": compute_sha256(update_exe),
            "size": update_exe.stat().st_size,
        },
    }


def create_portable_archive(
    version: str,
    password: str = "",
    *,
    dist_app_dir: Path = APP_DIST_DIR,
    out_dir: Path = DIST_ROOT,
) -> Path:
    """强制经由干净白名单 staging 目录生成免安装 ZIP 包，杜绝跳过 PyInstaller 时混入个人配置或日志。"""
    print("[4/4] 正在通过白名单暂存目录生成免安装压缩包...")
    out_dir.mkdir(parents=True, exist_ok=True)
    release_zip = out_dir / f"{APP_NAME}_v{version}_免安装版.zip"
    if release_zip.exists():
        release_zip.unlink()

    pwd = password.strip()
    with tempfile.TemporaryDirectory(prefix="paper_translator_zip_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        staging_dir = tmp_root / APP_NAME
        stage_clean_dist(dist_app_dir, staging_dir)

        if pwd:
            import pyzipper

            with pyzipper.AESZipFile(
                release_zip,
                "w",
                compression=pyzipper.ZIP_DEFLATED,
                compresslevel=6,
                encryption=pyzipper.WZ_AES,
            ) as zf:
                zf.setpassword(pwd.encode("utf-8"))
                for file_path in staging_dir.rglob("*"):
                    if file_path.is_file():
                        rel = file_path.relative_to(tmp_root)
                        zf.write(file_path, arcname=str(rel))
            return release_zip

        with zipfile.ZipFile(release_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in staging_dir.rglob("*"):
                if file_path.is_file():
                    rel = file_path.relative_to(tmp_root)
                    zf.write(file_path, arcname=str(rel))
        return release_zip


def main() -> int:
    parser = argparse.ArgumentParser(description="构建科研论文双语翻译工具 Windows 安装包与更新清单")
    parser.add_argument("--version", default=APP_VERSION, help="发布版本号（须与源码版本一致，如 1.5.0）")
    parser.add_argument("--notes", default="", help="本次更新说明")
    parser.add_argument("--notes-file", default="", help="从 UTF-8 文本文件读取多行更新说明")
    parser.add_argument("--download-assets", action="store_true", help="离线模型或中英字体缓存缺失时自动拉取")
    parser.add_argument("--skip-pyinstaller", action="store_true", help="跳过 PyInstaller，直接复用 dist 产物")
    parser.add_argument("--update-manifest", action="store_true", help="同步覆写仓库根目录 latest.json")
    parser.add_argument("--print-notes", action="store_true", help="仅从 README.md 提取并打印该版本的更新日志")
    parser.add_argument("--write-notes-file", default="", help="将从 README.md 提取的更新日志写入指定 UTF-8 文件")
    parser.add_argument("--portable-zip", action="store_true", help="仅构建免安装 ZIP 包（不调用 Inno Setup）")
    parser.add_argument(
        "--password",
        default=os.environ.get("PBT_ARCHIVE_PASSWORD", ""),
        help="配合 --portable-zip 使用：为 ZIP 设置 AES-256 密码（也可由环境变量 PBT_ARCHIVE_PASSWORD 传入）",
    )
    args = parser.parse_args()

    version = args.version.strip().lstrip("vV")
    if args.write_notes_file:
        extracted = extract_changelog_notes(version) or f"科研论文双语翻译工具 v{version} Windows 安装包正式发布。"
        out_notes = Path(args.write_notes_file)
        out_notes.parent.mkdir(parents=True, exist_ok=True)
        out_notes.write_text(extracted, encoding="utf-8")
        return 0
    if args.print_notes:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        extracted = extract_changelog_notes(version)
        print(extracted or f"科研论文双语翻译工具 v{version} Windows 安装包正式发布。")
        return 0

    verify_version_consistency(version)
    if args.skip_pyinstaller:
        verify_reusable_dist(APP_DIST_DIR)
    else:
        ensure_offline_assets(allow_download=args.download_assets)
        run_pyinstaller(version)
        prune_qt_binaries()
        copy_runtime_resources()

    if args.portable_zip:
        archive = create_portable_archive(version=version, password=args.password)
        unpacked_mb = _dir_size_mb(APP_DIST_DIR)
        archive_mb = round(archive.stat().st_size / (1024 * 1024), 1)
        print("\n=== 免安装版打包完成 ===")
        print(f"免安装目录：{APP_DIST_DIR}（解压体积：{unpacked_mb} MB）")
        print(f"分发压缩包：{archive}（压缩体积：{archive_mb} MB，加密：{'是 (AES-256)' if args.password.strip() else '否'}）")
        return 0

    iscc = find_iscc()
    if iscc is None:
        raise FileNotFoundError(
            "未检测到 Inno Setup 6（ISCC.exe）。可运行 `winget install JRSoftware.InnoSetup` 安装后再试，或加 --portable-zip 打免安装版。"
        )

    notes = args.notes
    if args.notes_file:
        notes = Path(args.notes_file).read_text(encoding="utf-8")
    if not notes.strip():
        notes = extract_changelog_notes(version)

    RELEASE_OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("[4/4] 正在调用 Inno Setup 6 编译完整安装包与轻量增量更新包...")

    with tempfile.TemporaryDirectory(prefix="paper_translator_stage_") as tmp_dir:
        staging_dir = Path(tmp_dir) / APP_NAME
        stage_clean_dist(APP_DIST_DIR, staging_dir)

        common_defs = [
            f"/DMyAppVersion={version}",
            f"/DMyRuntimeRevision={RUNTIME_REVISION}",
            f"/DSourceDistDir={staging_dir}",
            f"/DOutputDir={RELEASE_OUT_DIR}",
        ]
        subprocess.run(
            [str(iscc), *common_defs, str(ROOT_DIR / "installer" / "paper_translator.iss")],
            cwd=ROOT_DIR,
            check=True,
        )
        subprocess.run(
            [str(iscc), *common_defs, str(ROOT_DIR / "installer" / "paper_translator_patch.iss")],
            cwd=ROOT_DIR,
            check=True,
        )

    setup_exe = RELEASE_OUT_DIR / f"PaperTranslator-v{version}-Setup.exe"
    update_exe = RELEASE_OUT_DIR / f"PaperTranslator-v{version}-Update.exe"
    if not setup_exe.exists() or not update_exe.exists():
        raise FileNotFoundError("Inno Setup 未生成预期的 Setup.exe / Update.exe")

    manifest = build_manifest(
        version=version,
        repo=GITHUB_REPO,
        runtime_revision=RUNTIME_REVISION,
        notes=notes,
        setup_exe=setup_exe,
        update_exe=update_exe,
    )

    sums_lines = [
        f"{manifest['installer']['sha256']}  {setup_exe.name}",
        f"{manifest['patch']['sha256']}  {update_exe.name}",
    ]
    (RELEASE_OUT_DIR / "SHA256SUMS.txt").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    (RELEASE_OUT_DIR / "latest.json").write_text(manifest_text, encoding="utf-8")
    if args.update_manifest:
        (ROOT_DIR / "latest.json").write_text(manifest_text, encoding="utf-8")

    print("\n=== 安装包构建完成 ===")
    print(f"  Setup : {setup_exe} ({setup_exe.stat().st_size / 1024 / 1024:.1f} MB)")
    print(f"  Update: {update_exe} ({update_exe.stat().st_size / 1024 / 1024:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
