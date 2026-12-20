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
    """兼容源码运行与 PyInstaller 打包后的 exe 目录定位。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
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


APP_VERSION = "1.5.0"
GITHUB_REPO = "876679875/PaperTranslator"
# 仅在打包底层依赖（PySide6 / babeldoc / rapidocr / 预置模型缓存）变化时递增，用于区分轻量增量更新与完整安装包升级
RUNTIME_REVISION = 1

PROJECT_ROOT = get_app_root_dir()
ASSETS_DIR = PROJECT_ROOT / "assets"
BUNDLED_CACHE_DIR = PROJECT_ROOT / "bundled_cache" / "babeldoc"
DATA_DIR = get_default_data_dir()
GLOSSARY_DIR = DATA_DIR / "glossaries"
DEFAULT_CONFIG_PATH = DATA_DIR / "config.json"


@dataclass
class ApiProfile:
    """单套翻译接口配置（支持 OpenAI 兼容大模型与免 Key Bing 翻译；密钥仅存本地，绝不硬编码）。"""

    id: str
    name: str
    base_url: str
    model: str
    api_key: str = ""
    api_key_env: str = ""
    qps: int = 15
    engine_type: str = "openai"  # "openai" | "google"

    def resolved_api_key(self) -> str:
        """优先返回已填写密钥，否则尝试读取环境变量。"""
        if self.api_key.strip():
            return self.api_key.strip()
        if self.api_key_env.strip():
            return os.environ.get(self.api_key_env.strip(), "").strip()
        return ""


def default_api_profiles() -> list[ApiProfile]:
    """内置免 Key 免费翻译、国内直连免费大模型与常见 OpenAI 兼容服务预设。"""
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
        ),
        ApiProfile(
            id="deepseek",
            name="DeepSeek（推荐，性价比高）",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key_env="DEEPSEEK_API_KEY",
            qps=15,
            engine_type="openai",
        ),
        ApiProfile(
            id="zhipu_free",
            name="智谱 AI · glm-4-flash（免费模型）",
            base_url="https://open.bigmodel.cn/api/paas/v4",
            model="glm-4-flash",
            api_key_env="ZHIPU_API_KEY",
            qps=6,
            engine_type="openai",
        ),
        ApiProfile(
            id="siliconflow",
            name="硅基流动 · Qwen2.5-7B（免费模型）",
            base_url="https://api.siliconflow.cn/v1",
            model="Qwen/Qwen2.5-7B-Instruct",
            api_key_env="SILICONFLOW_API_KEY",
            qps=8,
            engine_type="openai",
        ),
        ApiProfile(
            id="dashscope",
            name="通义千问 DashScope",
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
            model="qwen-plus",
            api_key_env="DASHSCOPE_API_KEY",
            qps=15,
            engine_type="openai",
        ),
        ApiProfile(
            id="gemini_free",
            name="Google Gemini（免费低速版）",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-3.5-flash-lite",
            api_key_env="GEMINI_API_KEY",
            qps=1,
            engine_type="openai",
        ),
        ApiProfile(
            id="gemini_paid",
            name="Google Gemini（付费高速版）",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            model="gemini-3.5-flash-lite",
            api_key_env="GEMINI_API_KEY",
            qps=15,
            engine_type="openai",
        ),
        ApiProfile(
            id="openai",
            name="OpenAI 官方 / 中转站",
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            api_key_env="OPENAI_API_KEY",
            qps=15,
            engine_type="openai",
        ),
        ApiProfile(
            id="custom",
            name="本地 Ollama / 自定义 OpenAI 兼容接口",
            base_url="http://127.0.0.1:11434/v1",
            model="qwen2.5:14b",
            api_key_env="",
            qps=2,
            engine_type="openai",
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
    auto_check_update: bool = True
    github_mirror: str = ""
    skipped_update_version: str = ""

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
        profiles_raw = raw.get("profiles")
        if isinstance(profiles_raw, list) and profiles_raw:
            profiles = [
                ApiProfile(
                    id=str(item.get("id", f"custom_{idx}")),
                    name=str(item.get("name", "未命名配置")),
                    base_url=str(item.get("base_url", "")),
                    model=str(item.get("model", "")),
                    api_key=str(item.get("api_key", "")),
                    api_key_env=str(item.get("api_key_env", "")),
                    qps=max(1, int(item.get("qps", 15))),
                    engine_type=str(
                        item.get(
                            "engine_type",
                            "google" if str(item.get("id", "")) == "google_free" else "openai",
                        )
                    ),
                )
                for idx, item in enumerate(profiles_raw)
                if isinstance(item, dict) and str(item.get("id", "")) != "bing_free"
            ]
            # 同步旧版内置方案默认名称（不改动用户的 API Key 与自定义命名）
            legacy_name_map = {
                ("zhipu_free", "智谱 AI · glm-4-flash（免费）"): "智谱 AI · glm-4-flash（免费模型）",
                ("gemini_free", "Google Gemini（免费层，平滑限速防 429）"): "Google Gemini（免费低速版）",
                ("gemini_paid", "Google Gemini（付费层 / 赠金高速版）"): "Google Gemini（付费高速版）",
            }
            for prof in profiles:
                new_name = legacy_name_map.get((prof.id, prof.name))
                if new_name:
                    prof.name = new_name
                if prof.id == "google_free" and prof.qps == 4:
                    prof.qps = 2

            # 自动补齐新增的免费/官方预设（不改动用户原有配置与选中方案）
            builtin_defaults = default_api_profiles()
            existing_ids = {p.id for p in profiles}
            for builtin in builtin_defaults:
                if builtin.id in ("google_free", "zhipu_free", "gemini_free", "gemini_paid") and builtin.id not in existing_ids:
                    profiles.append(builtin)
                    existing_ids.add(builtin.id)

            # 内置方案始终按最新标准顺序排列，用户自建方案保持原相对顺序跟在后面
            builtin_order = {p.id: idx for idx, p in enumerate(builtin_defaults)}
            profiles.sort(key=lambda p: (0, builtin_order[p.id]) if p.id in builtin_order else (1, 0))
        else:
            profiles = default_api_profiles()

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
            selected_glossaries=[
                str(p) for p in raw.get("selected_glossaries", []) if isinstance(p, str)
            ],
            custom_prompt=str(raw.get("custom_prompt", "")),
            bridge_enabled=bool(raw.get("bridge_enabled", True)),
            bridge_port=int(raw.get("bridge_port", 18890)),
            auto_check_update=bool(raw.get("auto_check_update", True)),
            github_mirror=str(raw.get("github_mirror", "")).strip(),
            skipped_update_version=str(raw.get("skipped_update_version", "")).strip(),
        )


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> AppConfig:
    """从本地 JSON 读取配置；若文件损坏则先自动备份，避免后续保存静默覆盖用户原配置。"""
    if not config_path.is_file():
        return AppConfig()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return AppConfig.from_dict(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_path = config_path.with_name(f"{config_path.name}.corrupt.{stamp}")
            if not backup_path.exists():
                shutil.copy2(config_path, backup_path)
        except OSError:
            pass
    return AppConfig()


def save_config(config: AppConfig, config_path: Path = DEFAULT_CONFIG_PATH) -> None:
    """使用临时文件 + os.replace 原子持久化配置到本地 JSON，防止异常断电损坏配置。"""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(config.to_dict(), ensure_ascii=False, indent=2)
    tmp_path = config_path.with_name(f".{config_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, config_path)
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
                if hdr.lower() == "authorization":
                    del new_req.headers[hdr]
            for hdr in list(new_req.unredirected_hdrs.keys()):
                if hdr.lower() == "authorization":
                    del new_req.unredirected_hdrs[hdr]
        return new_req


def _build_api_opener(base_url: str) -> urllib.request.OpenerDirector:
    handlers: list[urllib.request.BaseHandler] = [_SafeAuthRedirectHandler()]
    if _is_loopback_url(base_url):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def _normalize_base_url(base_url: str) -> str:
    cleaned = base_url.strip().rstrip("/")
    cleaned = re.sub(r"/chat/completions/?$", "", cleaned)
    return cleaned.rstrip("/")


def fetch_openai_models(
    profile: ApiProfile,
    timeout: float = 12.0,
) -> tuple[bool, list[str], str]:
    """调用 OpenAI 兼容端点 GET /models 自动获取可用模型列表。"""
    base_url = _normalize_base_url(profile.base_url)
    api_key = profile.resolved_api_key()
    if not base_url:
        return False, [], "Base URL 不能为空"
    if not api_key and not _is_loopback_url(base_url):
        return False, [], "请先填写 API Key（或配置对应环境变量）再自动检测模型"

    url = f"{base_url}/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_api_opener(base_url)

    try:
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:240]
        return False, [], f"拉取模型列表失败 (HTTP {exc.code})：{detail}"
    except Exception as exc:
        return False, [], f"拉取模型列表失败：{exc}"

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
    url = (
        "https://translate.googleapis.com/translate_a/single"
        "?client=gtx&sl=en&tl=zh-CN&dt=t&q=Hello%20world"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            translated = "".join(seg[0] for seg in data[0] if seg and seg[0])
            return True, f"免 Key Google 翻译连接正常，测试译文：{translated}"
    except Exception as exc:
        return False, f"Google 翻译连通性测试失败（若无代理可改用国内直连免费的智谱 glm-4-flash）：{exc}"


def test_openai_connection(profile: ApiProfile, timeout: float = 12.0) -> tuple[bool, str]:
    """验证当前翻译方案连通性（自动区分免 Key Google 与 OpenAI 兼容接口）。"""
    if profile.engine_type == "google":
        return test_google_connection(timeout=timeout)

    base_url = _normalize_base_url(profile.base_url)
    api_key = profile.resolved_api_key()
    model = profile.model.strip()

    if not base_url:
        return False, "Base URL 不能为空"
    if not model:
        return False, "模型名不能为空"
    if not api_key and not _is_loopback_url(base_url):
        return False, "API Key 为空（也未在对应环境变量中找到）"

    url = f"{base_url}/chat/completions"
    payload = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "Reply with OK."}],
            "max_tokens": 8,
            "temperature": 0,
        }
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    opener = _build_api_opener(base_url)

    try:
        with opener.open(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            content = (
                body.get("choices", [{}])[0]
                .get("message", {})
                .get("content", "")
                .strip()
            )
            return True, f"连接成功，模型响应：{content or '(空响应)'}"
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:260]
        return False, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return False, f"请求失败：{exc}"
