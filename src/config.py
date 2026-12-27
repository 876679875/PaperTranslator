"""本地配置、模型列表自动检测与 Zotero / Mendeley 目录自动探测。"""

from __future__ import annotations

import configparser
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def get_app_root_dir() -> Path:
    """兼容源码运行与 PyInstaller 打包后的 exe 目录定位（含 _internal/pbt_worker.exe 子进程）。"""
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        if exe_dir.name.lower() == "_internal" and (exe_dir.parent / "_internal").is_dir():
            return exe_dir.parent
        return exe_dir
    return Path(__file__).resolve().parent.parent


_resolve_project_root = get_app_root_dir
_CACHED_DATA_DIR: Path | None = None


def _atomic_copy_file(src: Path, dst: Path) -> bool:
    """使用临时文件 + os.replace 原子复制单文件，防止中断留下损坏目标。"""
    if dst.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _rewrite_migrated_glossary_paths(cfg_path: Path, old_glossary_dir: Path, new_glossary_dir: Path) -> None:
    """将迁移配置中指向旧版内置术语表目录的绝对路径重写到新目录，保留外部自定义路径。"""
    if not cfg_path.is_file():
        return
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        selected = raw.get("selected_glossaries")
        if not isinstance(selected, list) or not selected:
            return
        old_root = old_glossary_dir.resolve()
        changed = False
        rewritten: list[str] = []
        for entry in selected:
            if not isinstance(entry, str) or not entry.strip():
                continue
            p = Path(entry)
            try:
                resolved_p = p.resolve()
            except OSError:
                resolved_p = p
            if resolved_p.is_relative_to(old_root):
                rel = resolved_p.relative_to(old_root)
                new_p = new_glossary_dir / rel
                rewritten.append(str(new_p))
                changed = True
            else:
                rewritten.append(entry)
        if changed:
            raw["selected_glossaries"] = rewritten
            tmp = cfg_path.with_name(f".{cfg_path.name}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, cfg_path)
    except (OSError, json.JSONDecodeError, ValueError):
        pass


def _migrate_legacy_data_if_needed(src_dir: Path, dst_dir: Path) -> None:
    """将旧版免安装目录下的用户配置与术语表逐文件原子迁移到用户数据目录（不覆写已有文件、不删除源文件）。"""
    if not src_dir.is_dir():
        return
    try:
        if src_dir.resolve() == dst_dir.resolve():
            return
    except OSError:
        return

    src_glossaries = src_dir / "glossaries"
    dst_glossaries = dst_dir / "glossaries"
    if src_glossaries.is_dir():
        try:
            dst_glossaries.mkdir(parents=True, exist_ok=True)
            for item in src_glossaries.glob("*.csv"):
                if item.is_file():
                    _atomic_copy_file(item, dst_glossaries / item.name)
        except OSError:
            pass

    src_cfg = src_dir / "config.json"
    dst_cfg = dst_dir / "config.json"
    if src_cfg.is_file() and not dst_cfg.exists():
        if _atomic_copy_file(src_cfg, dst_cfg):
            _rewrite_migrated_glossary_paths(dst_cfg, src_glossaries, dst_glossaries)


def _ensure_writable_dir(target: Path) -> bool:
    try:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / f".write_test_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        probe.write_bytes(b"ok")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def get_default_data_dir() -> Path:
    """返回应用本地可写数据目录（进程内首次探测后缓存，避免运行期间目录漂移）。

    支持 PBT_DATA_DIR 环境变量覆盖（用于单测隔离）；打包安装版固定存放在
    %LOCALAPPDATA%\\PaperTranslator，适配只读 Program Files 目录。
    """
    global _CACHED_DATA_DIR
    env_override = os.environ.get("PBT_DATA_DIR", "").strip()
    if env_override:
        p = Path(env_override)
        p.mkdir(parents=True, exist_ok=True)
        return p

    if _CACHED_DATA_DIR is not None:
        return _CACHED_DATA_DIR

    local_app_data = os.environ.get("LOCALAPPDATA")
    user_candidates = [
        Path(local_app_data) / "PaperTranslator" if local_app_data else Path.home() / ".paper_translator",
        Path.home() / ".paper_translator",
    ]

    if getattr(sys, "frozen", False):
        for user_dir in user_candidates:
            if _ensure_writable_dir(user_dir):
                _migrate_legacy_data_if_needed(get_app_root_dir() / "data", user_dir)
                _CACHED_DATA_DIR = user_dir
                return user_dir
        fallback = user_candidates[0]
        fallback.mkdir(parents=True, exist_ok=True)
        _CACHED_DATA_DIR = fallback
        return fallback

    base = get_app_root_dir() / "data"
    if _ensure_writable_dir(base):
        _CACHED_DATA_DIR = base
        return base

    for fallback in user_candidates:
        if _ensure_writable_dir(fallback):
            _CACHED_DATA_DIR = fallback
            return fallback
    fallback = user_candidates[0]
    fallback.mkdir(parents=True, exist_ok=True)
    _CACHED_DATA_DIR = fallback
    return fallback


APP_VERSION = "1.5.6"
GITHUB_REPO = "876679875/PaperTranslator"
# 仅在打包底层依赖（PySide6 / babeldoc / rapidocr / 预置模型缓存 / 增量布局）变化时递增，用于区分轻量增量更新与完整安装包升级
RUNTIME_REVISION = 3

REASONING_EFFORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("default", "默认（由模型自动决定）"),
    ("none", "关闭思考（速度最快，论文翻译推荐）"),
    ("low", "低（轻度推理校对）"),
    ("medium", "中（长难句均衡）"),
    ("high", "高（深度推理精译）"),
)
_VALID_REASONING_EFFORTS = {code for code, _ in REASONING_EFFORT_OPTIONS}
_ANTHROPIC_VERSION = "2023-06-01"

PROJECT_ROOT = get_app_root_dir()
ASSETS_DIR = PROJECT_ROOT / "assets"
BUNDLED_CACHE_DIR = PROJECT_ROOT / "bundled_cache" / "babeldoc"
DATA_DIR = get_default_data_dir()
GLOSSARY_DIR = DATA_DIR / "glossaries"
DEFAULT_CONFIG_PATH = DATA_DIR / "config.json"


def get_default_glossary_dir() -> Path:
    return get_default_data_dir() / "glossaries"


def get_default_engine_home_dir() -> Path:
    return get_default_data_dir() / "engine_home"


def normalize_reasoning_effort(effort: str) -> str:
    clean = (effort or "default").strip().lower()
    return clean if clean in _VALID_REASONING_EFFORTS else "default"


def is_anthropic_endpoint(base_url: str, engine_type: str = "") -> bool:
    """判断接口是否采用 Anthropic 原生 Messages API 协议。"""
    if (engine_type or "").strip().lower() == "anthropic":
        return True
    low = (base_url or "").strip().lower()
    return "anthropic.com" in low


@dataclass
class ApiProfile:
    """单套翻译接口配置（支持 OpenAI 兼容、Anthropic 原生与免 Key Google；密钥仅存本地，绝不硬编码）。"""

    id: str
    name: str
    base_url: str
    model: str
    api_key: str = ""
    api_key_env: str = ""
    qps: int = 15
    engine_type: str = "openai"  # "openai" | "anthropic" | "google"
    reasoning_effort: str = "default"  # default | none | low | medium | high
    timeout: int = 90
    recommended_models: list[str] = field(default_factory=list)

    def resolved_api_key(self) -> str:
        """优先返回已填写密钥，否则尝试读取环境变量。"""
        if self.api_key.strip():
            return self.api_key.strip()
        if self.api_key_env.strip():
            return os.environ.get(self.api_key_env.strip(), "").strip()
        return ""

    def has_configured_key(self) -> bool:
        """当前方案是否已配置有效 API Key（或环境变量密钥）。"""
        return bool(self.resolved_api_key())


def default_api_profiles() -> list[ApiProfile]:
    """内置免 Key 免费翻译、国内外主流大模型（对齐 FormulaOCR 预设并适配文本翻译）与本机 Ollama 预设。"""
    return [
        ApiProfile(
            id="google_free",
            name="Google 免费翻译（免 Key，开箱即用）",
            base_url="",
            model="google-free",
            api_key="",
            api_key_env="",
            qps=2,
            engine_type="google",
            timeout=60,
            recommended_models=["google-free"],
        ),
        ApiProfile(
            id="deepseek",
            name="DeepSeek（推荐首选）",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key_env="DEEPSEEK_API_KEY",
            qps=15,
            engine_type="openai",
            timeout=90,
            recommended_models=["deepseek-chat", "deepseek-flash", "deepseek-v4-pro", "deepseek-reasoner"],
        ),
        ApiProfile(
            id="claude",
            name="Anthropic Claude",
            base_url="https://api.anthropic.com/v1",
            model="claude-haiku-5-5",
            api_key_env="ANTHROPIC_API_KEY",
            qps=8,
            engine_type="anthropic",
            timeout=90,
            recommended_models=["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
        ),
        ApiProfile(
            id="gemini_free",
            name="Google Gemini（免费低速版）",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-3.5-flash-lite",
            api_key_env="GEMINI_API_KEY",
            qps=1,
            engine_type="openai",
            timeout=90,
            recommended_models=["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-2.5-flash"],
        ),
        ApiProfile(
            id="gemini_paid",
            name="Google Gemini（付费高速版）",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-3.8-flash",
            api_key_env="GEMINI_API_KEY",
            qps=15,
            engine_type="openai",
            timeout=90,
            recommended_models=["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-2.5-flash"],
        ),
        ApiProfile(
            id="openai",
            name="OpenAI 官方 / 中转站",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            api_key_env="OPENAI_API_KEY",
            qps=15,
            engine_type="openai",
            timeout=90,
            recommended_models=["gpt-4o-mini", "gpt-6-luna", "gpt-6.1-terra", "gpt-5.4-mini", "gpt-4o"],
        ),
        ApiProfile(
            id="dashscope",
            name="阿里云百炼（通义千问）",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model="qwen-plus",
            api_key_env="DASHSCOPE_API_KEY",
            qps=15,
            engine_type="openai",
            timeout=90,
            recommended_models=["qwen-plus", "qwen3.8-flash", "qwen3.6-flash", "qwen4-max", "qwen-turbo"],
        ),
        ApiProfile(
            id="kimi",
            name="月之暗面 Kimi",
            base_url="https://api.moonshot.cn/v1",
            model="kimi-k3.1-pro-highspeed",
            api_key_env="MOONSHOT_API_KEY",
            qps=8,
            engine_type="openai",
            timeout=90,
            recommended_models=["kimi-k3.1-pro-highspeed", "kimi-k3.1-pro", "moonshot-v1-8k"],
        ),
        ApiProfile(
            id="zhipu_free",
            name="智谱 AI · BigModel（含免费模型）",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            model="glm-4-flash",
            api_key_env="ZHIPU_API_KEY",
            qps=6,
            engine_type="openai",
            timeout=90,
            recommended_models=["glm-4-flash", "glm-5.3-flash", "glm-4-plus"],
        ),
        ApiProfile(
            id="volcengine",
            name="火山方舟（豆包）",
            base_url="https://ark.cn-beijing.volces.com/api/v3",
            model="doubao-seed-2-0-lite",
            api_key_env="ARK_API_KEY",
            qps=10,
            engine_type="openai",
            timeout=90,
            recommended_models=["doubao-seed-2-0-lite", "doubao-seed-2-0-mini", "doubao-seed-1.6-flash"],
        ),
        ApiProfile(
            id="hunyuan",
            name="腾讯混元（Hunyuan）",
            base_url="https://api.hunyuan.cloud.tencent.com/v1",
            model="hy4-flash",
            api_key_env="HUNYUAN_API_KEY",
            qps=10,
            engine_type="openai",
            timeout=90,
            recommended_models=["hy4-flash", "hy4", "hunyuan-turbo"],
        ),
        ApiProfile(
            id="openrouter",
            name="OpenRouter（多模型聚合）",
            base_url="https://openrouter.ai/api/v1",
            model="google/gemini-3.8-flash",
            api_key_env="OPENROUTER_API_KEY",
            qps=10,
            engine_type="openai",
            timeout=90,
            recommended_models=[
                "google/gemini-3.8-flash",
                "anthropic/claude-haiku-5-5",
                "openai/gpt-6-luna",
                "deepseek/deepseek-chat",
            ],
        ),
        ApiProfile(
            id="siliconflow",
            name="硅基流动 · SiliconFlow（含免费模型）",
            base_url="https://api.siliconflow.cn/v1",
            model="Qwen/Qwen2.5-7B-Instruct",
            api_key_env="SILICONFLOW_API_KEY",
            qps=8,
            engine_type="openai",
            timeout=90,
            recommended_models=["Qwen/Qwen2.5-7B-Instruct", "deepseek-ai/DeepSeek-V3"],
        ),
        ApiProfile(
            id="custom",
            name="本地 Ollama / 自定义兼容接口",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen2.5:14b",
            api_key_env="",
            qps=2,
            engine_type="openai",
            timeout=120,
            recommended_models=["qwen2.5:14b", "qwen2.5:7b"],
        ),
    ]


def _safe_is_dir(path: Path) -> bool:
    try:
        return bool(str(path)) and path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return bool(str(path)) and path.is_file()
    except OSError:
        return False


def _parse_zotero_prefs_data_dir(prefs_file: Path) -> Path | None:
    """解析 Zotero 配置目录中的 prefs.js，读取用户自定义数据目录。"""
    if not _safe_is_file(prefs_file):
        return None
    try:
        content = prefs_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    use_match = re.search(
        r'user_pref\(\s*"extensions\.zotero\.useDataDir"\s*,\s*(true|false)\s*\)',
        content,
    )
    dir_match = re.search(
        r'user_pref\(\s*"extensions\.zotero\.dataDir"\s*,\s*"((?:[^"\\]|\\.)*)"\s*\)',
        content,
    )
    if dir_match and (use_match is None or use_match.group(1) == "true"):
        raw_path = dir_match.group(1).replace("\\\\", "\\").replace('\\"', '"')
        candidate = Path(raw_path)
        if _safe_is_file(candidate / "zotero.sqlite"):
            return candidate
    return None


def detect_zotero_data_dir_with_reason(
    roaming_app: Path | None = None,
    home_dir: Path | None = None,
) -> tuple[str, str]:
    """自动探测 Zotero 数据目录，优先读取 Zotero 自身的 profiles.ini 与 prefs.js。"""
    app_data = roaming_app or Path(os.environ.get("APPDATA", ""))
    home = home_dir or Path.home()

    # 1. 优先读 Zotero 配置文件（最准确，支持用户迁移到 D:/E:/OneDrive 的库）
    zotero_cfg_root = app_data / "Zotero" / "Zotero"
    if str(app_data) and _safe_is_dir(zotero_cfg_root):
        profiles_ini = zotero_cfg_root / "profiles.ini"
        profile_dirs: list[Path] = []
        if _safe_is_file(profiles_ini):
            cp = configparser.RawConfigParser()
            try:
                cp.read(profiles_ini, encoding="utf-8")
                for section in cp.sections():
                    if not cp.has_option(section, "Path"):
                        continue
                    rel_or_abs = cp.get(section, "Path").strip()
                    is_rel = cp.get(section, "IsRelative", fallback="1").strip() == "1"
                    p_dir = (zotero_cfg_root / rel_or_abs) if is_rel else Path(rel_or_abs)
                    profile_dirs.append(p_dir)
            except Exception:
                pass
        profiles_sub = zotero_cfg_root / "Profiles"
        if _safe_is_dir(profiles_sub):
            try:
                profile_dirs.extend([p for p in profiles_sub.iterdir() if _safe_is_dir(p)])
            except OSError:
                pass

        seen: set[Path] = set()
        for p_dir in profile_dirs:
            try:
                resolved = p_dir.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            custom_dir = _parse_zotero_prefs_data_dir(resolved / "prefs.js")
            if custom_dir is not None:
                return str(custom_dir), f"已从 Zotero 配置 prefs.js 检测到自定义目录：{custom_dir}"
            # 如果用户把库直接放在 profile 目录内
            if _safe_is_file(resolved / "zotero.sqlite"):
                return str(resolved), f"已从 Zotero Profile 目录检测到数据库：{resolved}"

    # 2. 回退探测常见默认目录及 OneDrive 常见目录
    candidates = [
        home / "Zotero",
        home / "Documents" / "Zotero",
        home / "OneDrive" / "Zotero",
    ]
    for drive in ("D:", "E:", "F:"):
        candidates.append(Path(f"{drive}\\Zotero"))
        candidates.append(Path(f"{drive}\\OneDrive\\Zotero"))

    for path in candidates:
        if _safe_is_file(path / "zotero.sqlite"):
            return str(path), f"已在常见路径检测到 Zotero 数据库：{path}"

    return "", "未在本机自动找到 zotero.sqlite，请点击“选择目录”手动指定。"


def detect_default_zotero_dir() -> str:
    """自动探测 Zotero 数据目录路径。"""
    path, _ = detect_zotero_data_dir_with_reason()
    return path


def _read_mendeley_registry_dirs() -> tuple[str, str]:
    """尝试只读 Windows 注册表中旧版 Mendeley Desktop 的文件整理目录和监控目录。"""
    if sys.platform != "win32":
        return "", ""
    try:
        import winreg
    except ImportError:
        return "", ""

    source_dir = ""
    watch_dir = ""
    key_paths = [
        r"Software\Mendeley Ltd.\Mendeley Desktop",
        r"Software\Mendeley Ltd.\Mendeley Desktop\fileOrganizer",
    ]
    for subkey in key_paths:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
                for val_name in ("fileOrganizerDirectory", "dataDirectory", "directory"):
                    if not source_dir:
                        try:
                            val, _ = winreg.QueryValueEx(key, val_name)
                            if isinstance(val, str) and _safe_is_dir(Path(val)):
                                source_dir = val
                        except OSError:
                            pass
                for val_name in ("watchedFolders", "watchFolder", "watchedFolder"):
                    if not watch_dir:
                        try:
                            val, _ = winreg.QueryValueEx(key, val_name)
                            if isinstance(val, str):
                                first = val.split(";")[0].split(",")[0].strip().strip('"')
                                if first and _safe_is_dir(Path(first)):
                                    watch_dir = first
                        except OSError:
                            pass
        except OSError:
            continue
    return source_dir, watch_dir


def detect_mendeley_dirs_with_reason(
    local_app: Path | None = None,
    roaming_app: Path | None = None,
    home_dir: Path | None = None,
) -> tuple[str, str, str]:
    """自动探测 Mendeley 本地 PDF 目录和 Watch Folder，返回 (source_dir, watch_dir, reason)。"""
    l_app = local_app or Path(os.environ.get("LOCALAPPDATA", ""))
    r_app = roaming_app or Path(os.environ.get("APPDATA", ""))
    home = home_dir or Path.home()

    reg_src, reg_watch = _read_mendeley_registry_dirs()
    source_dir = reg_src
    watch_dir = reg_watch
    reasons: list[str] = []
    if reg_src:
        reasons.append(f"从注册表检测到 PDF 目录：{reg_src}")
    if reg_watch:
        reasons.append(f"从注册表检测到监控目录：{reg_watch}")

    # 检查 Mendeley Reference Manager / Desktop 常见本地目录
    src_candidates = [
        l_app / "Mendeley Ltd" / "Mendeley Desktop" / "Downloaded",
        r_app / "Mendeley Reference Manager",
        l_app / "Mendeley Reference Manager",
        home / "Documents" / "Mendeley Desktop",
        home / "Documents" / "Mendeley",
        home / "OneDrive" / "Mendeley",
    ]
    if not source_dir:
        for path in src_candidates:
            if _safe_is_dir(path):
                source_dir = str(path)
                reasons.append(f"检测到 Mendeley 本地目录：{path}")
                break

    # 尝试从 Mendeley Reference Manager 配置文件里查找 Watch Folder
    if not watch_dir and str(r_app):
        for cfg_name in ("config.json", "settings.json", "Preferences"):
            cfg_file = r_app / "Mendeley Reference Manager" / cfg_name
            if _safe_is_file(cfg_file):
                try:
                    raw_text = cfg_file.read_text(encoding="utf-8", errors="replace")
                    match = re.search(
                        r'"watch(?:ed)?Folder[s]?"\s*:\s*\[?\s*"((?:[^"\\]|\\.)+)"',
                        raw_text,
                        re.IGNORECASE,
                    )
                    if match:
                        cand = Path(match.group(1).replace("\\\\", "\\"))
                        if _safe_is_dir(cand):
                            watch_dir = str(cand)
                            reasons.append(f"从 Mendeley 配置检测到监控目录：{cand}")
                            break
                except OSError:
                    continue

    if not reasons:
        return "", "", "未在本机检测到 Mendeley 目录（可能未安装或存放在自定义盘符），请手动选择。"
    return source_dir, watch_dir, "；".join(reasons)


def default_mendeley_export_dir() -> str:
    """新版 Mendeley 双语译文默认导出目录，避免写回 AppData 内部缓存。"""
    return str(Path.home() / "Documents" / "Mendeley双语译文")


def detect_default_mendeley_dir() -> str:
    """自动探测 Mendeley 本地 PDF 缓存目录。"""
    src, _, _ = detect_mendeley_dirs_with_reason()
    return src


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


@dataclass
class AppConfig:
    """应用全局配置。"""

    active_profile_id: str = "google_free"
    profiles: list[ApiProfile] = field(default_factory=default_api_profiles)
    lang_in: str = "en"
    lang_out: str = "zh"
    pages: str = ""
    output_dir: str = ""
    keep_dual: bool = True
    keep_mono: bool = False
    dual_mode: str = "side_by_side"  # side_by_side（左右并排）| alternating（逐页交替）
    skip_existing: bool = True
    auto_extract_glossary: bool = False  # 默认关闭大模型自动提取术语，避免请求数与耗时翻倍
    split_short_lines: bool = True  # 短行强制分段，防止参考文献和列表条目粘连
    disable_rich_text_translate: bool = True  # 关闭富文本碎片标签，避免单词被拆碎错位
    skip_references: bool = True  # 默认跳过参考文献并原样保留英文，大幅提速省费且便于检索原文
    use_mendeley_watch_dir: bool = False
    mendeley_watch_dir: str = field(default_factory=default_mendeley_export_dir)
    mendeley_source_dir: str = field(default_factory=detect_default_mendeley_dir)
    zotero_data_dir: str = field(default_factory=detect_default_zotero_dir)
    selected_glossaries: list[str] = field(default_factory=list)
    custom_prompt: str = ""
    bridge_enabled: bool = True
    bridge_port: int = 18890
    minimize_to_tray: bool = True
    auto_check_update: bool = True
    github_mirror: str = ""
    skipped_update_version: str = ""
    config_version: int = 2

    def active_profile(self) -> ApiProfile:
        """获取当前选中的接口配置。"""
        for profile in self.profiles:
            if profile.id == self.active_profile_id:
                return profile
        if not self.profiles:
            self.profiles = default_api_profiles()
        self.active_profile_id = self.profiles[0].id
        return self.profiles[0]

    def effective_output_dir(self, source_pdf: Path) -> Path:
        """计算某篇 PDF 的实际输出目录。"""
        if self.use_mendeley_watch_dir and self.mendeley_watch_dir.strip():
            return Path(self.mendeley_watch_dir.strip())
        if self.output_dir.strip():
            return Path(self.output_dir.strip())
        # 避免把翻译结果写进 Mendeley Reference Manager 的 AppData/userfiles 内部缓存
        lower_path = str(source_pdf).lower()
        if "mendeley reference manager" in lower_path and "userfiles" in lower_path:
            target = self.mendeley_watch_dir.strip() or default_mendeley_export_dir()
            return Path(target)
        return source_pdf.parent

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppConfig":
        version = _safe_int(raw.get("config_version"), 1)
        selected = raw.get("selected_glossaries")
        builtin_defaults = default_api_profiles()
        builtin_by_id = {p.id: p for p in builtin_defaults}
        profiles_raw = raw.get("profiles")
        if isinstance(profiles_raw, list) and profiles_raw:
            profiles = []
            for idx, item in enumerate(profiles_raw):
                if not isinstance(item, dict) or str(item.get("id", "")) == "bing_free":
                    continue
                pid = str(item.get("id", f"custom_{idx}"))
                default_ref = builtin_by_id.get(pid)
                raw_rec = item.get("recommended_models")
                if isinstance(raw_rec, list) and raw_rec:
                    rec_models = [str(m).strip() for m in raw_rec if str(m).strip()]
                elif default_ref is not None:
                    rec_models = list(default_ref.recommended_models)
                else:
                    rec_models = []
                default_engine = (
                    default_ref.engine_type
                    if default_ref is not None
                    else ("google" if pid == "google_free" else "openai")
                )
                raw_timeout = _safe_int(item.get("timeout"), default_ref.timeout if default_ref else 90)
                qps = _safe_int(item.get("qps"), default_ref.qps if default_ref else 15)
                profiles.append(
                    ApiProfile(
                        id=pid,
                        name=str(item.get("name", "未命名配置")),
                        base_url=str(item.get("base_url", "")),
                        model=str(item.get("model", "")),
                        api_key=str(item.get("api_key", "")),
                        api_key_env=str(item.get("api_key_env", "")),
                        qps=max(1, min(60, qps)),
                        engine_type=str(item.get("engine_type", default_engine)),
                        reasoning_effort=normalize_reasoning_effort(str(item.get("reasoning_effort", "default"))),
                        timeout=max(10, min(300, raw_timeout)),
                        recommended_models=rec_models,
                    )
                )
            # 同步旧版内置方案默认名称（不改动用户的 API Key 与自定义命名）
            legacy_name_map = {
                ("deepseek", "DeepSeek（推荐，性价比高）"): "DeepSeek（推荐首选）",
                ("dashscope", "通义千问 DashScope"): "阿里云百炼（通义千问）",
                ("zhipu_free", "智谱 AI · glm-4-flash（免费）"): "智谱 AI · BigModel（含免费模型）",
                ("zhipu_free", "智谱 AI · glm-4-flash（免费模型）"): "智谱 AI · BigModel（含免费模型）",
                ("siliconflow", "硅基流动 · Qwen2.5-7B（免费模型）"): "硅基流动 · SiliconFlow（含免费模型）",
                ("gemini_free", "Google Gemini（免费层，平滑限速防 429）"): "Google Gemini（免费低速版）",
                ("gemini_paid", "Google Gemini（付费层 / 赠金高速版）"): "Google Gemini（付费高速版）",
                ("custom", "本地 Ollama / 自定义 OpenAI 兼容接口"): "本地 Ollama / 自定义兼容接口",
            }
            for prof in profiles:
                new_name = legacy_name_map.get((prof.id, prof.name))
                if new_name:
                    prof.name = new_name
                if version < 2 and prof.id == "google_free" and prof.qps == 4:
                    prof.qps = 2

            # 自动补齐所有新增的官方内置预设（不改动用户原有配置与选中方案）
            existing_ids = {p.id for p in profiles}
            for builtin in builtin_defaults:
                if builtin.id not in existing_ids:
                    profiles.append(builtin)
                    existing_ids.add(builtin.id)

            # 内置方案始终按最新标准顺序排列，用户自建方案保持原相对顺序跟在后面
            builtin_order = {p.id: idx for idx, p in enumerate(builtin_defaults)}
            profiles.sort(key=lambda p: (0, builtin_order[p.id]) if p.id in builtin_order else (1, 0))
        else:
            profiles = builtin_defaults

        saved_zotero = str(raw.get("zotero_data_dir", "")).strip()
        if not saved_zotero or not _safe_is_file(Path(saved_zotero) / "zotero.sqlite"):
            detected_z = detect_default_zotero_dir()
            saved_zotero = detected_z or saved_zotero

        saved_mendeley_src = str(raw.get("mendeley_source_dir", "")).strip()
        saved_mendeley_watch = str(raw.get("mendeley_watch_dir", "")).strip()
        if not saved_mendeley_src or not saved_mendeley_watch:
            det_src, det_watch, _ = detect_mendeley_dirs_with_reason()
            if not saved_mendeley_src and det_src:
                saved_mendeley_src = det_src
            if not saved_mendeley_watch:
                saved_mendeley_watch = det_watch or default_mendeley_export_dir()

        return cls(
            config_version=max(2, version),
            active_profile_id=str(raw.get("active_profile_id", profiles[0].id)),
            profiles=profiles,
            lang_in=str(raw.get("lang_in", "en")),
            lang_out=str(raw.get("lang_out", "zh")),
            pages=str(raw.get("pages", "")),
            output_dir=str(raw.get("output_dir", "")),
            keep_dual=bool(raw.get("keep_dual", True)),
            keep_mono=bool(raw.get("keep_mono", False)),
            dual_mode=str(raw.get("dual_mode", "side_by_side")),
            skip_existing=bool(raw.get("skip_existing", True)),
            auto_extract_glossary=bool(raw.get("auto_extract_glossary", False)),
            split_short_lines=bool(raw.get("split_short_lines", True)),
            disable_rich_text_translate=bool(raw.get("disable_rich_text_translate", True)),
            skip_references=bool(raw.get("skip_references", True)),
            use_mendeley_watch_dir=bool(raw.get("use_mendeley_watch_dir", False)),
            mendeley_watch_dir=saved_mendeley_watch,
            mendeley_source_dir=saved_mendeley_src,
            zotero_data_dir=saved_zotero,
            selected_glossaries=[p for p in selected if isinstance(p, str)] if isinstance(selected, list) else [],
            custom_prompt=str(raw.get("custom_prompt", "")),
            bridge_enabled=bool(raw.get("bridge_enabled", True)),
            bridge_port=max(1024, min(65535, _safe_int(raw.get("bridge_port"), 18890))),
            minimize_to_tray=bool(raw.get("minimize_to_tray", True)),
            auto_check_update=bool(raw.get("auto_check_update", True)),
            github_mirror=str(raw.get("github_mirror", "")).strip(),
            skipped_update_version=str(raw.get("skipped_update_version", "")).strip(),
        )


def get_default_config_path() -> Path:
    """动态解析当前配置文件路径（响应 PBT_DATA_DIR 测试隔离环境变量）。"""
    return get_default_data_dir() / "config.json"


def sanitize_error_text(text: str, secret_key: str = "") -> str:
    """脱敏接口错误正文与异常文本中的 API Key、Bearer 与 x-api-key，避免泄露到日志、弹窗或历史数据库。"""
    cleaned = str(text or "")
    if not cleaned:
        return ""
    if secret_key and len(secret_key.strip()) >= 6:
        cleaned = cleaned.replace(secret_key.strip(), "***")
    cleaned = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{8,}", r"\1***", cleaned)
    cleaned = re.sub(r"(?i)(x-api-key['\"\s:=]+)[A-Za-z0-9._\-]{8,}", r"\1***", cleaned)
    cleaned = re.sub(r"\bsk-[A-Za-z0-9_\-]{12,}\b", "sk-***", cleaned)
    cleaned = re.sub(r"\bAIza[A-Za-z0-9_\-]{16,}\b", "AIza***", cleaned)
    return cleaned


def load_config(config_path: Path | None = None) -> AppConfig:
    """从本地 JSON 读取配置；若文件损坏则先自动备份，避免后续保存静默覆盖用户原配置。"""
    target_path = config_path if config_path is not None else get_default_config_path()
    try:
        if not target_path.is_file():
            return AppConfig()
        raw = json.loads(target_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("配置根节点必须是 JSON 对象")
        return AppConfig.from_dict(raw)
    except (OSError, json.JSONDecodeError, ValueError, TypeError, OverflowError):
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            backup_path = target_path.with_name(f"{target_path.name}.corrupt.{stamp}")
            counter = 1
            while backup_path.exists():
                backup_path = target_path.with_name(
                    f"{target_path.name}.corrupt.{stamp}.{counter}"
                )
                counter += 1
            shutil.copy2(target_path, backup_path)
        except OSError:
            pass
    return AppConfig()


def save_config(config: AppConfig, config_path: Path | None = None) -> None:
    """使用临时文件 + os.replace 原子持久化配置到本地 JSON，防止异常断电损坏配置。"""
    target_path = config_path if config_path is not None else get_default_config_path()
    target_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, target_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _is_loopback_url(url: str) -> bool:
    """使用 urlparse().hostname 精确判断是否为本机回环地址，防止子串欺骗。"""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"127.0.0.1", "localhost", "::1"}


class _SafeAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止带 Authorization 请求头时跨域重定向或降级至 HTTP，防止 API Key 外泄。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old_p = urlparse(req.full_url)
        new_p = urlparse(newurl)
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        same_origin = (
            old_p.scheme.lower() == new_p.scheme.lower()
            and (old_p.hostname or "").lower() == (new_p.hostname or "").lower()
            and old_p.port == new_p.port
        )
        if not same_origin or (old_p.scheme.lower() == "https" and new_p.scheme.lower() != "https"):
            for hdr in list(new_req.headers.keys()):
                if hdr.lower() in ("authorization", "x-api-key"):
                    del new_req.headers[hdr]
            for hdr in list(new_req.unredirected_hdrs.keys()):
                if hdr.lower() in ("authorization", "x-api-key"):
                    del new_req.unredirected_hdrs[hdr]
        return new_req


def _build_api_opener(base_url: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_SafeAuthRedirectHandler()]
    if _is_loopback_url(base_url):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _normalize_base_url(base_url: str) -> str:
    cleaned = (base_url or "").strip().rstrip("/")
    cleaned = re.sub(r"/(?:chat/completions|messages)/?$", "", cleaned)
    return cleaned.rstrip("/")


def _valid_api_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and not re.search(r"[\s\\\x00-\x1f\x7f]", url)
            and not parsed.netloc.endswith(":")
            and parsed.port != 0  # 访问 port 时同时校验格式和上限
        )
    except ValueError:
        return False


def _classify_api_http_error(status_code: int, body_text: str, secret_key: str = "") -> str:
    """将 HTTP 状态码和报错体脱敏后映射为清晰的中文诊断提示（对齐 FormulaOCR 分类标准）。"""
    detail = sanitize_error_text((body_text or "").strip(), secret_key)
    try:
        parsed = json.loads(detail)
        if isinstance(parsed, dict):
            err = parsed.get("error")
            if isinstance(err, dict):
                parts = [str(err.get("code") or "").strip(), str(err.get("message") or "").strip()]
                msg = " - ".join(p for p in parts if p)
                if msg:
                    detail = sanitize_error_text(msg, secret_key)[:220]
            else:
                msg = str(parsed.get("message") or parsed.get("detail") or "").strip()
                if msg:
                    detail = sanitize_error_text(msg, secret_key)[:220]
    except Exception:
        detail = detail[:220]

    low = detail.lower()
    if status_code == 402 or any(
        tok in low
        for tok in (
            "insufficient_balance",
            "insufficient_quota",
            "insufficient balance",
            "insufficient quota",
            "arrears",
            "overdue",
            "billing",
            "余额不足",
            "欠费",
            "额度不足",
        )
    ):
        return f"API 账户余额不足或已欠费（HTTP {status_code}），请充值或切换免费方案。详情：{detail}"
    if status_code == 401 or any(
        tok in low for tok in ("invalid_api_key", "incorrect api key", "unauthorized", "authentication")
    ):
        return f"API Key 无效或已过期（HTTP {status_code}），请核对密钥。详情：{detail}"
    if status_code == 403:
        return f"无权访问该模型或接口（HTTP 403），请确认账号权限或模型已开通。详情：{detail}"
    if status_code == 404 or any(
        tok in low for tok in ("model_not_found", "does not exist", "not found", "invalid model")
    ):
        return f"模型名称或 Base URL 不正确（HTTP {status_code}），请核对地址或点击「自动检测模型」。详情：{detail}"
    if status_code == 429 or "rate_limit" in low or "rate limit" in low:
        return f"请求频率超限或配额受限（HTTP 429），请调低并发 QPS 或稍后再试。详情：{detail}"
    if status_code >= 500:
        return f"API 服务商暂时异常（HTTP {status_code}），请稍后重试。详情：{detail}"
    return f"HTTP {status_code}: {detail}"


def _build_models_endpoints(base_url: str) -> list[str]:
    clean = _normalize_base_url(base_url)
    if clean.endswith("/models"):
        return [clean]
    candidates = [f"{clean}/models"]
    if not clean.endswith(("/v1", "/v3", "/v4", "/openai")):
        candidates.append(f"{clean}/v1/models")
    return candidates


def fetch_openai_models(
    profile: ApiProfile,
    timeout: float = 12.0,
) -> tuple[bool, list[str], str]:
    """调用 OpenAI 或 Anthropic 兼容端点 GET /models 自动获取可用模型列表。"""
    base_url = _normalize_base_url(profile.base_url)
    api_key = profile.resolved_api_key()
    if not base_url:
        return False, [], "Base URL 不能为空"
    if not _valid_api_url(base_url):
        return False, [], "Base URL 无效，请检查 http/https 协议、主机名和端口"
    if not api_key and not _is_loopback_url(base_url):
        return False, [], "请先填写 API Key（或配置对应环境变量）再自动检测模型"

    anthropic_mode = is_anthropic_endpoint(base_url, profile.engine_type)
    headers = {"Accept": "application/json"}
    if api_key:
        if anthropic_mode:
            headers["x-api-key"] = api_key
            headers["anthropic-version"] = _ANTHROPIC_VERSION
        else:
            headers["Authorization"] = f"Bearer {api_key}"

    opener = _build_api_opener(base_url)
    last_err = ""
    body: Any = None
    for url in _build_models_endpoints(base_url):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with opener.open(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", errors="replace"))
                break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")
            last_err = _classify_api_http_error(exc.code, detail, secret_key=api_key)
        except Exception as exc:
            last_err = f"拉取模型列表失败：{sanitize_error_text(str(exc), api_key)}"

    if body is None:
        return False, [], last_err or "未能获取到可用模型列表"

    raw_items = body.get("data") if isinstance(body, dict) else body
    if not isinstance(raw_items, list):
        return False, [], "接口返回格式不含模型列表，请手动填写模型名。"

    model_ids: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        mid = ""
        if isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or "").strip()
        elif isinstance(item, str):
            mid = item.strip()
        if mid.startswith("models/"):
            mid = mid[len("models/") :]
        if mid and mid not in seen:
            seen.add(mid)
            model_ids.append(mid)

    model_ids.sort(key=lambda s: s.lower())
    if not model_ids:
        return False, [], "接口返回了空的模型列表，请手动填写模型名。"
    return True, model_ids, f"已自动检测到 {len(model_ids)} 个可用模型"


def test_google_connection(timeout: float = 12.0) -> tuple[bool, str]:
    """测试免 Key Google 免费翻译接口连通性。"""
    import time

    url = (
        "https://translate.googleapis.com/translate_a/single"
        "?client=gtx&sl=en&tl=zh-CN&dt=t&q=Hello%20world"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            translated = "".join(seg[0] for seg in data[0] if seg and seg[0])
            ms = int(round((time.perf_counter() - t0) * 1000))
            return True, f"免 Key Google 翻译连接正常（{ms} ms），测试译文：{translated}"
    except Exception as exc:
        return False, f"Google 翻译连通性测试失败（若无代理可改用国内直连免费的智谱 glm-4-flash）：{exc}"


def test_openai_connection(profile: ApiProfile, timeout: float | None = None) -> tuple[bool, str]:
    """验证当前翻译方案连通性（自动区分免 Key Google、Anthropic 原生与 OpenAI 兼容接口）。"""
    import time

    if profile.engine_type == "google":
        return test_google_connection(timeout=float(timeout or 15.0))

    base_url = _normalize_base_url(profile.base_url)
    api_key = profile.resolved_api_key()
    model = profile.model.strip()

    if not base_url:
        return False, "Base URL 不能为空"
    if not _valid_api_url(base_url):
        return False, "Base URL 无效，请检查 http/https 协议、主机名和端口"
    if not model:
        return False, "模型名不能为空"
    if not api_key and not _is_loopback_url(base_url):
        return False, "API Key 为空（也未在对应环境变量中找到）"

    anthropic_mode = is_anthropic_endpoint(base_url, profile.engine_type)
    headers = {"Content-Type": "application/json"}
    if anthropic_mode:
        url = f"{base_url}/messages" if base_url.endswith("/v1") else f"{base_url}/v1/messages"
        if api_key:
            headers["x-api-key"] = api_key
        headers["anthropic-version"] = _ANTHROPIC_VERSION
        payload = json.dumps(
            {
                "model": model,
                "max_tokens": 16,
                "messages": [{"role": "user", "content": "Reply with OK."}],
            }
        ).encode("utf-8")
    else:
        url = f"{base_url}/chat/completions"
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = json.dumps(
            {
                "model": model,
                "messages": [{"role": "user", "content": "Reply with OK."}],
                "max_tokens": 8,
                "temperature": 0,
            }
        ).encode("utf-8")

    t0 = time.perf_counter()
    try:
        req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
        opener = _build_api_opener(base_url)
        raw_timeout = float(timeout) if timeout is not None else float(getattr(profile, "timeout", 90) or 90)
        eff_timeout = max(10.0, min(300.0, raw_timeout))
        with opener.open(req, timeout=eff_timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            ms = int(round((time.perf_counter() - t0) * 1000))
            if anthropic_mode:
                blocks = body.get("content") if isinstance(body, dict) else []
                content = "".join(
                    str(b.get("text") or "")
                    for b in (blocks or [])
                    if isinstance(b, dict) and b.get("type") == "text"
                ).strip()
            else:
                choices = body.get("choices") if isinstance(body, dict) else None
                if not isinstance(choices, list) or not choices:
                    return False, "接口返回了非标准响应（缺少 choices 字段），请核对 Base URL 与模型名。"
                content = str((choices[0].get("message") or {}).get("content") or "").strip()
            if not content:
                return False, f"模型 {model} 返回空内容，请核对模型名或接口兼容性。"
            return True, f"连接成功！模型 {model} 可正常调用（响应 {ms} ms，回复：{content[:40]}）"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return False, _classify_api_http_error(exc.code, detail, secret_key=api_key)
    except Exception as exc:
        return False, f"请求失败：{sanitize_error_text(str(exc), api_key)}"
