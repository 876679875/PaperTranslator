"""应用内自动更新模块：官方源版本检测、多节点测速分片下载、强制 SHA-256 校验与安装包静默升级。"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urljoin, urlparse
from urllib.request import getproxies

import requests

from config import (
    APP_VERSION,
    GITHUB_REPO,
    RUNTIME_REVISION,
    get_app_root_dir,
    get_default_data_dir,
)

AssetKind = Literal["patch", "installer"]
ProgressCallback = Callable[[int, int, str], None]

# 内置国内 GitHub 下载加速候选前缀（仅用于传输受官方 SHA-256 校验保护的安装包二进制，绝不用于获取清单）
DEFAULT_GITHUB_MIRRORS: tuple[str, ...] = (
    "https://edgeone.gh-proxy.org/",
    "https://cdn.gh-proxy.org/",
    "https://hk.gh-proxy.org/",
    "https://gh-proxy.com/",
)

_GITHUB_URL_PREFIXES = (
    "https://github.com/",
    "https://raw.githubusercontent.com/",
    "https://objects.githubusercontent.com/",
)

# 元数据与官方校验文件请求允许的重定向主机白名单
_TRUSTED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "raw.githubusercontent.com",
        "cdn.jsdelivr.net",
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)

_STRICT_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)
_STRICT_RUNTIME_REV_RE = re.compile(r"<!--\s*runtime_revision:(\d+)\s*-->")
_PARALLEL_MIN_BYTES = 4 * 1024 * 1024
_PARALLEL_WORKERS = 4
_DYNAMIC_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MB 动态小分片，消除大块长尾拖慢
_MAX_ASSET_BYTES = 1024 * 1024 * 1024  # 单安装包硬性大小上限 1 GB，防异常镜像耗尽磁盘
_PROBE_SAMPLE_BYTES = 256 * 1024  # 256 KB 真实吞吐测速样本
_PROBE_WALL_TIMEOUT = 7.0
_MAX_METADATA_BYTES = 512 * 1024
_MAX_CHUNK_SWITCHES = 8
_OFFICIAL_CDN_PREF_FACTOR = 1.8  # GitHub 官方 CDN 无中段限流，给予稳定性加权
_SLOW_SPEED_WINDOW_SEC = 8.0
_SLOW_SPEED_THRESHOLD_BPS = 180 * 1024  # 180 KB/s，滑窗均速低于此值且有备选线路时自动切线
_USER_AGENT = f"PaperTranslator/{APP_VERSION}"

# 纯静态 PowerShell 更新执行脚本（严禁把任意路径拼接进源码，所有参数经独立 JSON 文件读取）
_STATIC_UPDATER_PS1 = r"""param(
    [Parameter(Mandatory = $true)]
    [string]$ParamsPath
)

$ErrorActionPreference = 'Stop'
$logFile = $null

function Write-Log([string]$msg) {
    if ([string]::IsNullOrWhiteSpace($logFile)) { return }
    $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Add-Content -LiteralPath $logFile -Value "[$ts] $msg" -Encoding UTF8 -ErrorAction SilentlyContinue
}

function Show-Alert([string]$title, [string]$body, [int]$icon) {
    try {
        Add-Type -AssemblyName System.Windows.Forms -ErrorAction SilentlyContinue
        [System.Windows.Forms.MessageBox]::Show($body, $title, 'OK', $icon) | Out-Null
    } catch {}
}

function Test-WorkerAlive([string]$workerExePath, [int]$workerPid = 0) {
    if ($workerPid -gt 0) {
        try {
            $proc = Get-Process -Id $workerPid -ErrorAction Stop
            if ($proc.ProcessName -eq 'pbt_worker') { return $true }
        } catch {
            # 进程可能刚退出，继续按路径和名称核实。
        }
    }
    try {
        $procs = Get-CimInstance Win32_Process -Filter "Name='pbt_worker.exe'" -ErrorAction Stop
        foreach ($proc in $procs) {
            if (-not $proc.ExecutablePath -or -not $workerExePath -or $proc.ExecutablePath -eq $workerExePath) {
                return $true
            }
        }
    } catch {
        try {
            return [bool](Get-Process -Name pbt_worker -ErrorAction Stop)
        } catch {
            # 仅明确的进程不存在错误允许继续安装，权限及其他查询错误一律保守等待。
            return ($_.FullyQualifiedErrorId -notlike 'NoProcessFoundForGivenName,*')
        }
    }
    return $false
}

try {
    $cfg = Get-Content -LiteralPath $ParamsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    $installer = [string]$cfg.installer
    $installDir = [string]$cfg.installDir
    $appExe = [string]$cfg.appExe
    $workerExe = [string]$cfg.workerExe
    $workerPid = [int]$cfg.workerPid
    $expectedSha256 = ([string]$cfg.expectedSha256).Trim().ToLowerInvariant()
    $logFile = [string]$cfg.logFile
    $innoLog = [string]$cfg.innoLog
    $oldPid = [int]$cfg.oldPid

    if ([string]::IsNullOrWhiteSpace($installer) -or [string]::IsNullOrWhiteSpace($installDir) -or ($expectedSha256 -notmatch '^[0-9a-f]{64}$')) {
        throw '更新参数无效或缺少合法 SHA-256 摘要'
    }

    Write-Log "Updater started. Waiting for PID $oldPid and worker processes to exit..."
    $exited = $false
    $deadline = (Get-Date).AddSeconds(25)
    while ((Get-Date) -lt $deadline) {
        $mainProc = Get-Process -Id $oldPid -ErrorAction SilentlyContinue
        $workerAlive = Test-WorkerAlive $workerExe $workerPid
        if ((-not $mainProc) -and (-not $workerAlive)) {
            $exited = $true
            break
        }
        Start-Sleep -Milliseconds 300
    }

    if (-not $exited) {
        Write-Log "ERROR: Timed out waiting for PID $oldPid or worker to exit. Aborting installation."
        Show-Alert '科研论文双语翻译工具 更新中止' ("等待旧版本进程退出超时，已中止自动安装。`n请手动关闭科研论文双语翻译工具后再运行安装包：`n" + $installer + "`n`n日志：" + $logFile) 48
        exit 2
    }

    Start-Sleep -Milliseconds 700

    if (-not (Test-Path -LiteralPath $installer -PathType Leaf)) {
        Write-Log "ERROR: Installer missing before launch: $installer"
        Show-Alert '科研论文双语翻译工具 更新失败' ("安装包不存在：`n" + $installer) 16
        exit 3
    }

    # 紧邻执行前再次复核 SHA-256，最大限度压缩文件替换窗口
    $actualSha256 = (Get-FileHash -LiteralPath $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actualSha256 -ne $expectedSha256) {
        Write-Log "ERROR: Pre-launch SHA-256 mismatch. expected=$expectedSha256 actual=$actualSha256"
        Show-Alert '科研论文双语翻译工具 安全拦截' ("安装包执行前 SHA-256 复核不通过，已拒绝运行！`n文件：" + $installer + "`n日志：" + $logFile) 16
        exit 4
    }

    $dirArg = '/DIR="' + $installDir + '"'
    $logArg = '/LOG="' + $innoLog + '"'
    $args = @('/SILENT', '/SP-', '/SUPPRESSMSGBOXES', '/NORESTART', '/RESTARTEXITCODE=3010', '/CLOSEAPPLICATIONS', $logArg, $dirArg)
    Write-Log ("Launching installer: " + $installer)

    $p = Start-Process -FilePath $installer -ArgumentList $args -Wait -PassThru
    $code = $p.ExitCode
    Write-Log ("Installer exited with code: " + $code)

    if ($code -eq 0) {
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $appExe -PathType Leaf) {
            Write-Log "Installation succeeded. Starting PaperTranslator..."
            Start-Process -FilePath $appExe -WorkingDirectory $installDir
        }
    } elseif ($code -eq 3010) {
        Write-Log "Installation completed but Windows restart is required (exit 3010)."
        Remove-Item -LiteralPath $installer -Force -ErrorAction SilentlyContinue
        Show-Alert '科研论文双语翻译工具 更新需重启系统' '新版文件已安装，需要重启电脑以完成系统文件替换。重启后再打开软件即可。' 64
    } else {
        Write-Log ("ERROR: Installer failed with exit code " + $code + ". Keeping installer for diagnostics.")
        Show-Alert '科研论文双语翻译工具 更新失败' ("安装程序返回错误码：" + $code + "`n已保留安装包供手动运行：`n" + $installer + "`n`n详细日志：" + $innoLog) 16
    }
} catch {
    Write-Log ("Updater exception: " + $_.Exception.Message)
    Show-Alert '科研论文双语翻译工具 更新异常' ("自动更新脚本发生异常：`n" + $_.Exception.Message + "`n`n日志：" + $logFile) 16
} finally {
    if (-not [string]::IsNullOrWhiteSpace($ParamsPath)) {
        Remove-Item -LiteralPath $ParamsPath -Force -ErrorAction SilentlyContinue
    }
    if ($MyInvocation.MyCommand.Path) {
        Remove-Item -LiteralPath $MyInvocation.MyCommand.Path -Force -ErrorAction SilentlyContinue
    }
}
"""


def has_system_proxy() -> bool:
    """检测当前环境是否配置了 HTTP/HTTPS/SOCKS 系统代理或环境变量代理。"""
    try:
        proxies = getproxies()
    except Exception:
        return False
    for key in ("https", "http", "all"):
        val = str(proxies.get(key) or "").strip()
        if val:
            return True
    return False


def describe_download_source(url: str, raw_url: str) -> str:
    """生成可读的下载线路简称（官方直连 / 镜像域名）。"""
    if url == raw_url:
        return "GitHub 官方"
    host = urlparse(url).netloc or "加速镜像"
    return host


@dataclass(frozen=True)
class UpdateAsset:
    name: str
    url: str
    sha256: str = ""
    size: int = 0
    kind: AssetKind = "installer"


@dataclass(frozen=True)
class UpdateInfo:
    version: str
    tag: str
    notes: str
    release_url: str
    runtime_revision: int
    selected_asset: UpdateAsset
    installer_asset: UpdateAsset | None = None
    patch_asset: UpdateAsset | None = None
    source: str = ""


@dataclass(frozen=True)
class UpdateCheckResult:
    has_update: bool
    current_version: str
    latest: UpdateInfo | None = None


def normalize_version(version: str) -> str:
    """去除版本号前导 v/V 与多余空白。"""
    return (version or "").strip().lstrip("vV").strip()


def is_valid_version(version: str) -> bool:
    """严格校验版本号符合 X.Y.Z 格式，防止路径穿越或异常标签注入。"""
    return bool(_STRICT_VERSION_RE.fullmatch(normalize_version(version)))


def is_valid_sha256(digest: str) -> bool:
    """严格校验 64 位十六进制 SHA-256 摘要。"""
    return bool(_SHA256_RE.fullmatch((digest or "").strip().lower()))


def parse_version(version: str) -> tuple[int, ...]:
    """将语义化版本号解析为整数元组（如 'v1.5.0' -> (1, 5, 0)）。"""
    cleaned = normalize_version(version)
    if not cleaned:
        return (0,)
    main_part = re.split(r"[-+]", cleaned, maxsplit=1)[0]
    nums = re.findall(r"\d+", main_part)
    if not nums:
        return (0,)
    return tuple(int(n) for n in nums)


def is_newer_version(remote_version: str, current_version: str = APP_VERSION) -> bool:
    """判断远端版本号是否严格高于本地版本号。"""
    r = parse_version(remote_version)
    c = parse_version(current_version)
    max_len = max(len(r), len(c))
    r_pad = r + (0,) * (max_len - len(r))
    c_pad = c + (0,) * (max_len - len(c))
    return r_pad > c_pad


def safe_local_installer_name(version: str, kind: AssetKind) -> str:
    """由客户端根据已校验版本和包类型生成固定安全文件名，不信任远端原始路径名。"""
    ver = normalize_version(version)
    if not is_valid_version(ver):
        raise ValueError(f"非法版本号格式：{version!r}")
    suffix = "Update" if kind == "patch" else "Setup"
    return f"PaperTranslator-v{ver}-{suffix}.exe"


def expected_asset_url(version: str, kind: AssetKind, repo: str = GITHUB_REPO) -> str:
    """根据仓库、严格版本号与包类型构造唯一受信任的 GitHub Release 资产地址。"""
    ver = normalize_version(version)
    if not is_valid_version(ver):
        raise ValueError(f"非法版本号格式：{version!r}")
    name = safe_local_installer_name(ver, kind)
    return f"https://github.com/{repo}/releases/download/v{ver}/{name}"


def is_trusted_release_url(url: str, repo: str = GITHUB_REPO) -> bool:
    """仅允许本仓库 GitHub Releases HTTPS 地址（禁止路径穿越与编码分隔符）。"""
    cleaned = (url or "").strip()
    expected_prefix = f"https://github.com/{repo}/releases"
    if not cleaned.startswith(expected_prefix):
        return False
    lower = cleaned.lower()
    if ".." in cleaned or "%2f" in lower or "%5c" in lower or "\\" in cleaned:
        return False
    parsed = urlparse(cleaned)
    return (
        parsed.scheme == "https"
        and parsed.netloc.lower() == "github.com"
        and not parsed.query
        and not parsed.fragment
    )


def is_trusted_asset_url(
    url: str,
    repo: str = GITHUB_REPO,
    *,
    version: str | None = None,
    kind: AssetKind | None = None,
) -> bool:
    """仅允许本仓库 GitHub Releases 下载地址；给定版本和类型时强制精确匹配预期 URL。"""
    cleaned = (url or "").strip()
    lower = cleaned.lower()
    if not cleaned or ".." in cleaned or "%2f" in lower or "%5c" in lower or "\\" in cleaned:
        return False
    parsed = urlparse(cleaned)
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() != "github.com"
        or parsed.query
        or parsed.fragment
    ):
        return False
    if version is not None and kind is not None:
        try:
            return cleaned == expected_asset_url(version, kind, repo=repo)
        except ValueError:
            return False
    expected_prefix = f"https://github.com/{repo}/releases/download/"
    return cleaned.startswith(expected_prefix)


def is_patch_layout_supported(install_dir: Path | None = None) -> bool:
    """检查当前安装目录是否满足极轻量增量补丁前提（需具备 _internal/pbt_worker.exe 与 _internal/app_code/ 布局）。"""
    if not getattr(sys, "frozen", False) and install_dir is None:
        return True
    root = (install_dir or get_app_root_dir()).resolve()
    internal_dir = root / "_internal"
    internal_worker = internal_dir / "pbt_worker.exe"
    app_code_config = internal_dir / "app_code" / "config.py"
    return internal_dir.is_dir() and internal_worker.is_file() and app_code_config.is_file()


def _normalize_mirror_prefix(prefix: str) -> str:
    cleaned = (prefix or "").strip()
    if not cleaned:
        return ""
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned
    parsed = urlparse(cleaned)
    if parsed.scheme != "https" or not parsed.netloc:
        return ""
    return cleaned.rstrip("/") + "/"


def build_candidate_urls(
    raw_url: str,
    github_mirror: str = "",
    *,
    allow_public_mirrors: bool = True,
    prefer_direct: bool = False,
) -> list[str]:
    """生成去重后的候选下载地址列表。

    - 若用户显式填写了自定义 HTTPS 镜像，始终排第 1；
    - prefer_direct=True（如检测到系统代理已开启）时，GitHub 官方直连优先于免费公共镜像；
    - 否则按「内置国内镜像 -> GitHub 官方直连」排序。
    """
    url = (raw_url or "").strip()
    if not url:
        return []

    is_github = url.startswith(_GITHUB_URL_PREFIXES)
    candidates: list[str] = []

    if is_github:
        custom = _normalize_mirror_prefix(github_mirror)
        if custom:
            candidates.append(custom + url)
        if prefer_direct:
            candidates.append(url)
        if allow_public_mirrors:
            for mirror in DEFAULT_GITHUB_MIRRORS:
                norm = _normalize_mirror_prefix(mirror)
                if norm:
                    candidates.append(norm + url)

    candidates.append(url)

    deduped: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        if item not in seen:
            seen.add(item)
            deduped.append(item)
    return deduped


def _parse_asset_dict(
    data: dict | None,
    kind: AssetKind,
    *,
    version: str,
    repo: str = GITHUB_REPO,
) -> UpdateAsset | None:
    if not isinstance(data, dict):
        return None
    url = str(data.get("url") or "").strip()
    name = str(data.get("name") or "").strip()
    if not url or not name:
        return None
    expected_name = safe_local_installer_name(version, kind)
    if name != expected_name:
        return None
    if not is_trusted_asset_url(url, repo=repo, version=version, kind=kind):
        return None
    sha256 = str(data.get("sha256") or "").strip().lower()
    if not is_valid_sha256(sha256):
        return None
    try:
        size = int(data.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size < 0 or size > _MAX_ASSET_BYTES:
        return None
    return UpdateAsset(name=name, url=url, sha256=sha256, size=size, kind=kind)


def select_best_asset(
    installer_asset: UpdateAsset | None,
    patch_asset: UpdateAsset | None,
    remote_runtime_revision: int | None,
    current_runtime_revision: int = RUNTIME_REVISION,
    *,
    allow_patch: bool = True,
) -> UpdateAsset | None:
    """仅当双方运行库版本明确一致且本地目录布局兼容时选用增量包；否则强制选用完整安装包。"""
    if (
        allow_patch
        and patch_asset is not None
        and remote_runtime_revision is not None
        and remote_runtime_revision > 0
        and current_runtime_revision > 0
        and remote_runtime_revision == current_runtime_revision
    ):
        return patch_asset
    return installer_asset


def parse_manifest(
    payload: dict,
    *,
    repo: str = GITHUB_REPO,
    current_runtime_revision: int = RUNTIME_REVISION,
    source: str = "manifest",
    allow_patch: bool | None = None,
) -> UpdateInfo | None:
    """解析仓库 latest.json 清单数据（严格校验版本、预期资产 URL 与必填 SHA-256）。"""
    if not isinstance(payload, dict):
        return None
    version = normalize_version(str(payload.get("version") or ""))
    if not is_valid_version(version):
        return None
    tag = str(payload.get("tag") or f"v{version}").strip()
    if tag != f"v{version}":
        return None
    notes = str(payload.get("notes") or "").strip()
    default_release_url = f"https://github.com/{repo}/releases/tag/{tag}"
    raw_release_url = str(payload.get("release_url") or default_release_url).strip()
    release_url = (
        raw_release_url
        if is_trusted_release_url(raw_release_url, repo=repo)
        else default_release_url
    )

    try:
        runtime_rev = int(payload.get("runtime_revision") or 0)
    except (TypeError, ValueError):
        runtime_rev = 0

    installer_asset = _parse_asset_dict(payload.get("installer"), "installer", version=version, repo=repo)
    patch_asset = _parse_asset_dict(payload.get("patch"), "patch", version=version, repo=repo)
    patch_ok = is_patch_layout_supported() if allow_patch is None else allow_patch
    selected = select_best_asset(
        installer_asset,
        patch_asset,
        remote_runtime_revision=runtime_rev,
        current_runtime_revision=current_runtime_revision,
        allow_patch=patch_ok,
    )
    if selected is None:
        return None

    return UpdateInfo(
        version=version,
        tag=tag,
        notes=notes,
        release_url=release_url,
        runtime_revision=runtime_rev,
        selected_asset=selected,
        installer_asset=installer_asset,
        patch_asset=patch_asset,
        source=source,
    )


def parse_sha256_sums(text: str) -> dict[str, str]:
    """解析标准 SHA256SUMS.txt（'<hash>  <filename>'）。"""
    result: dict[str, str] = {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", line)
        if m:
            digest = m.group(1).lower()
            raw_name = m.group(2).strip()
            if "/" in raw_name or "\\" in raw_name or ":" in raw_name or ".." in raw_name:
                continue
            result[raw_name] = digest
    return result


def parse_github_release(
    payload: dict,
    *,
    repo: str = GITHUB_REPO,
    sha256_map: dict[str, str] | None = None,
    current_runtime_revision: int = RUNTIME_REVISION,
    allow_patch: bool | None = None,
) -> UpdateInfo | None:
    """解析 GitHub Releases API `/releases/latest` 响应。"""
    if not isinstance(payload, dict):
        return None
    tag = str(payload.get("tag_name") or "").strip()
    version = normalize_version(tag)
    if not is_valid_version(version) or tag != f"v{version}":
        return None
    notes = str(payload.get("body") or "").strip()
    default_release_url = f"https://github.com/{repo}/releases/tag/{tag}"
    raw_release_url = str(payload.get("html_url") or default_release_url).strip()
    release_url = (
        raw_release_url
        if is_trusted_release_url(raw_release_url, repo=repo)
        else default_release_url
    )

    # 仅解析唯一、严格格式的机器注释标记 <!-- runtime_revision:N -->，防止更新日志正文中提及旧值误判
    rev_matches = _STRICT_RUNTIME_REV_RE.findall(notes)
    runtime_rev = int(rev_matches[-1]) if len(rev_matches) == 1 else 0

    hashes = sha256_map or {}
    expected_setup_name = safe_local_installer_name(version, "installer")
    expected_patch_name = safe_local_installer_name(version, "patch")
    installer_asset: UpdateAsset | None = None
    patch_asset: UpdateAsset | None = None

    for item in payload.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("browser_download_url") or "").strip()
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size < 0 or size > _MAX_ASSET_BYTES:
            continue
        digest = hashes.get(name, "").strip().lower()
        if not is_valid_sha256(digest):
            continue
        if name == expected_patch_name and is_trusted_asset_url(url, repo=repo, version=version, kind="patch"):
            patch_asset = UpdateAsset(
                name=name, url=url, sha256=digest, size=size, kind="patch"
            )
        elif name == expected_setup_name and is_trusted_asset_url(url, repo=repo, version=version, kind="installer"):
            installer_asset = UpdateAsset(
                name=name, url=url, sha256=digest, size=size, kind="installer"
            )

    patch_ok = is_patch_layout_supported() if allow_patch is None else allow_patch
    selected = select_best_asset(
        installer_asset,
        patch_asset,
        remote_runtime_revision=runtime_rev,
        current_runtime_revision=current_runtime_revision,
        allow_patch=patch_ok,
    )
    if selected is None:
        return None

    return UpdateInfo(
        version=version,
        tag=tag,
        notes=notes,
        release_url=release_url,
        runtime_revision=runtime_rev,
        selected_asset=selected,
        installer_asset=installer_asset,
        patch_asset=patch_asset,
        source="github-api",
    )


def _is_trusted_metadata_url(url: str) -> bool:
    parsed = urlparse((url or "").strip())
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in _TRUSTED_METADATA_HOSTS


def _validate_download_url(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").rstrip(".")
    if parsed.scheme != "https" or not host:
        raise RuntimeError("下载重定向至非 HTTPS 地址，已拒绝")
    if parsed.username is not None or "\\" in parsed.netloc or "%" in parsed.netloc:
        raise RuntimeError("下载地址包含不安全的主机名")
    host = host.encode("idna").decode("ascii").lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        raise RuntimeError("下载地址不允许指向 localhost")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # 部分系统还接受 127.1、十六进制或整数形式的 IPv4 字面量。
        try:
            address = ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if not address.is_global or address.is_multicast:
        raise RuntimeError("下载地址不允许指向私有、回环或链路本地 IP")


# 每个探测线程只服务一次检查，共享本轮停止信号，互不影响其他并发检查。
_metadata_context = threading.local()


def _check_metadata_cancelled() -> None:
    stop = getattr(_metadata_context, "stop", None)
    cancel = getattr(_metadata_context, "cancel", None)
    if (stop is not None and stop.is_set()) or (cancel is not None and cancel.is_set()):
        raise RuntimeError("已取消检查更新")


def _get_with_redirects(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float | tuple[float, float],
    session: requests.Session | None = None,
    metadata: bool = False,
) -> requests.Response:
    """每次发出 GET 之前验证目标，安装包最多跟随 8 跳，元数据额外限制为官方主机。"""
    get = requests.get if session is None else session.get
    for hop in range(9):
        if metadata:
            _check_metadata_cancelled()
            if not _is_trusted_metadata_url(url):
                raise RuntimeError(f"元数据地址不在受信任白名单内：{url}")
        _validate_download_url(url)
        resp = get(url, headers=headers, timeout=timeout, stream=True, allow_redirects=False)
        if resp.status_code not in (301, 302, 303, 307, 308):
            final_url = str(getattr(resp, "url", "") or url)
            if final_url != url:
                try:
                    _validate_download_url(final_url)
                    if metadata and not _is_trusted_metadata_url(final_url):
                        raise RuntimeError("元数据响应地址不在受信任白名单内")
                except Exception:
                    resp.close()
                    raise
            return resp
        location = (resp.headers.get("Location") or "").strip()
        if hasattr(resp, "close"):
            resp.close()
        if not location:
            raise RuntimeError("重定向缺少 Location 头")
        if hop == 8:
            break
        url = urljoin(url, location)
    raise RuntimeError("请求重定向次数过多")


def _safe_metadata_get(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float | tuple[float, float] = (3.0, 5.0),
) -> bytes:
    """对 JSON 和 SHA256SUMS.txt 同时限制声明大小和实际解压后的字节数。"""
    with _get_with_redirects(url, headers=headers, timeout=timeout, metadata=True) as resp:
        _check_metadata_cancelled()
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")
        if int(resp.headers.get("Content-Length") or 0) > _MAX_METADATA_BYTES:
            raise RuntimeError("元数据响应超出大小上限")
        body = bytearray()
        for chunk in resp.iter_content(chunk_size=16 * 1024):
            _check_metadata_cancelled()
            if len(body) + len(chunk) > _MAX_METADATA_BYTES:
                raise RuntimeError("元数据响应超出大小上限")
            body.extend(chunk)
        return bytes(body)


def _fetch_json(url: str, timeout: float | tuple[float, float] = (3.0, 5.0)) -> dict:
    body = _safe_metadata_get(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "application/json, application/vnd.github+json",
            "Cache-Control": "no-cache",
        },
        timeout=timeout,
    )
    data = json.loads(body)
    if not isinstance(data, dict):
        raise RuntimeError("返回内容不是 JSON 对象")
    return data


def check_for_updates(
    *,
    current_version: str = APP_VERSION,
    current_runtime_revision: int = RUNTIME_REVISION,
    repo: str = GITHUB_REPO,
    github_mirror: str = "",
    timeout: float = 8.0,
    force_api_verify: bool = False,
    cancel_event: threading.Event | None = None,
) -> UpdateCheckResult:
    """并发竞速检查最新版本：同时请求官方实时源与 jsDelivr CDN，彻底避免单节点多 IP 超时卡死几十秒。"""
    del github_mirror  # 元数据与 SHA-256 严格禁走第三方代理，仅下载大文件时使用镜像
    errors: list[str] = []
    candidates_found: list[UpdateInfo] = []

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("已取消检查更新")

    req_timeout = (min(3.0, float(timeout)), min(5.0, float(timeout)))
    wall_deadline = time.monotonic() + max(float(timeout), 0.0)
    cache_bust = int(time.time())
    raw_url = f"https://raw.githubusercontent.com/{repo}/main/latest.json?_t={cache_bust}"
    cdn_url = f"https://cdn.jsdelivr.net/gh/{repo}@main/latest.json"
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"

    stop_event = threading.Event()
    manifest_ready = threading.Event()

    def _query_manifest(src_name: str, url: str) -> tuple[str, UpdateInfo | None, str]:
        try:
            payload = _fetch_json(url, timeout=req_timeout)
            info = parse_manifest(
                payload,
                repo=repo,
                current_runtime_revision=current_runtime_revision,
                source=src_name,
            )
            if info is None:
                return (src_name, None, f"{url}: 清单版本、资产地址或 SHA-256 摘要无效")
            return (src_name, info, "")
        except Exception as exc:
            return (src_name, None, f"{url}: {exc}")

    def _query_github_api() -> tuple[str, UpdateInfo | None, str]:
        confirmed_old = False
        try:
            payload = _fetch_json(api_url, timeout=req_timeout)
            tag_ver = normalize_version(str(payload.get("tag_name") or ""))
            # 已有有效清单且官方 API 确认不比本地更新时，无需再请求校验文件。
            confirmed_old = is_valid_version(tag_ver) and not is_newer_version(tag_ver, current_version)
            if confirmed_old and manifest_ready.is_set():
                return ("github-api-confirmed", None, "")

            sha_map: dict[str, str] = {}
            for item in payload.get("assets") or []:
                if (
                    isinstance(item, dict)
                    and str(item.get("name") or "").lower() == "sha256sums.txt"
                    and item.get("browser_download_url")
                ):
                    sum_url = str(item["browser_download_url"]).strip()
                    if is_trusted_asset_url(sum_url, repo=repo):
                        sums = _safe_metadata_get(
                            sum_url,
                            headers={"User-Agent": _USER_AGENT},
                            timeout=req_timeout,
                        )
                        sha_map = parse_sha256_sums(sums.decode("utf-8-sig"))
                    break

            api_info = parse_github_release(
                payload,
                repo=repo,
                sha256_map=sha_map,
                current_runtime_revision=current_runtime_revision,
            )
            if api_info is None:
                raise RuntimeError("发布资产缺少有效 SHA-256 校验信息")
            return ("github-api", api_info, "")
        except Exception as exc:
            source = "github-api-confirmed" if confirmed_old else "github-api"
            return (source, None, f"{api_url}: {exc}")

    results: queue.Queue[tuple[str, UpdateInfo | None, str]] = queue.Queue()
    pending = 0
    api_submitted = False

    def _submit(source: str, url: str) -> None:
        nonlocal pending, api_submitted
        pending += 1
        if source == "github-api":
            api_submitted = True

        def _run() -> None:
            _metadata_context.stop = stop_event
            _metadata_context.cancel = cancel_event
            result = _query_github_api() if source == "github-api" else _query_manifest(source, url)
            results.put(result)

        threading.Thread(target=_run, name=f"update-{source}", daemon=True).start()

    try:
        _submit("jsdelivr", cdn_url)
        _submit("github-raw", raw_url)
        if force_api_verify:
            _submit("github-api", api_url)

        confirmed = False
        merge_deadline: float | None = None
        # 强制核实时，API 请求失败不能充当“没有新版本”的确认。
        while pending or (force_api_verify and candidates_found and not confirmed and merge_deadline is None):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("已取消检查更新")
            remaining = (merge_deadline or wall_deadline) - time.monotonic()
            # 无更新的权威结论也先收完已就绪的结果。新版本只打开一次合并窗口。
            if confirmed and candidates_found and merge_deadline is None:
                remaining = 0
            try:
                src_name, info, err = results.get(timeout=max(0, min(0.1, remaining)))
            except queue.Empty:
                if remaining <= 0:
                    break
                continue
            pending -= 1
            if err:
                errors.append(err)
            if src_name == "github-api-confirmed":
                confirmed = True
            if info is not None:
                candidates_found.append(info)
                if is_newer_version(info.version, current_version):
                    if merge_deadline is None:
                        merge_deadline = min(wall_deadline, time.monotonic() + 0.25)
                elif src_name == "github-api" or (src_name == "github-raw" and not force_api_verify):
                    confirmed = True
                else:
                    manifest_ready.set()
                    if not api_submitted:
                        _submit("github-api", api_url)
            if not pending and not candidates_found and not api_submitted:
                _submit("github-api", api_url)
    finally:
        stop_event.set()

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("已取消检查更新")

    if not candidates_found:
        summary = errors[-1] if errors else "未找到带有效 SHA-256 校验信息的发布版本"
        raise RuntimeError(f"检查更新失败：{summary}")

    latest_info = max(candidates_found, key=lambda x: parse_version(x.version))

    return UpdateCheckResult(
        has_update=is_newer_version(latest_info.version, current_version),
        current_version=normalize_version(current_version),
        latest=latest_info,
    )


def compute_sha256(file_path: Path) -> str:
    """流式计算本地文件 SHA-256 十六进制摘要。"""
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _probe_range_support(
    url: str,
    *,
    probe_bytes: int | None = None,
    timeout: tuple[float, float] = (4.0, 6.0),
) -> tuple[bool, str, int, float]:
    """通过 256 KB Range 采样探测节点是否支持并发分片、最终 HTTPS 链接、总大小与真实吞吐带宽（B/s）。"""
    target_bytes = _PROBE_SAMPLE_BYTES if probe_bytes is None else max(2, int(probe_bytes))
    sample_end = max(1, target_bytes - 1)
    with _get_with_redirects(
        url,
        headers={"User-Agent": _USER_AGENT, "Range": f"bytes=0-{sample_end}"},
        timeout=timeout,
    ) as resp:
        final_url = str(getattr(resp, "url", "") or url)
        if resp.status_code not in (200, 206):
            raise RuntimeError(f"HTTP {resp.status_code}")

        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in content_type:
            raise RuntimeError("镜像返回了错误网页而非安装包")

        t_body = time.monotonic()
        read_deadline = t_body + 2.0
        bytes_read = 0
        first_checked = False
        for chunk in resp.iter_content(chunk_size=32 * 1024):
            if not chunk:
                continue
            if not first_checked:
                first_checked = True
                if len(chunk) < 2 or not chunk.startswith(b"MZ"):
                    raise RuntimeError("下载内容不是有效的 Windows 安装程序")
            bytes_read += len(chunk)
            if bytes_read >= target_bytes or time.monotonic() >= read_deadline:
                break

        if not first_checked:
            raise RuntimeError("下载内容不是有效的 Windows 安装程序")

        transfer_sec = max(0.015, time.monotonic() - t_body)
        throughput_bps = bytes_read / transfer_sec

        if resp.status_code == 206:
            cr = (resp.headers.get("Content-Range") or "").strip()
            m = _CONTENT_RANGE_RE.match(cr)
            if m:
                r_start, r_end, total = int(m.group(1)), int(m.group(2)), int(m.group(3))
                if r_start == 0 and r_end >= r_start and 0 < total <= _MAX_ASSET_BYTES:
                    return True, final_url, total, throughput_bps
        try:
            total = int(resp.headers.get("Content-Length") or 0)
        except ValueError:
            total = 0
        if total > _MAX_ASSET_BYTES:
            raise RuntimeError("远端声明的文件大小超出安全上限")
        return False, final_url, total, throughput_bps


def _download_parallel_chunks(
    range_sources: list[tuple[str, str]],
    *,
    total: int,
    part_path: Path,
    has_unprobed_fallbacks: bool,
    progress_cb: ProgressCallback | None,
    cancel_event: threading.Event | None,
    workers: int = _PARALLEL_WORKERS,
    tried_urls_out: set[str] | None = None,
) -> tuple[int, str]:
    """使用 4 线程动态小分片队列（每片 <= 4 MB）并发拉取，严格校验 Content-Range 与写入边界。"""
    if not range_sources:
        raise RuntimeError("缺少可用的分片下载线路")
    if total <= 0 or total > _MAX_ASSET_BYTES:
        raise RuntimeError("分片下载文件大小超出安全上限")

    chunk_bytes = min(_DYNAMIC_CHUNK_BYTES, max(1024 * 1024, total // 8))
    work_queue: queue.Queue[tuple[int, int, int]] = queue.Queue()
    chunk_count = 0
    for start in range(0, total, chunk_bytes):
        end = min(total - 1, start + chunk_bytes - 1)
        work_queue.put((chunk_count, start, end))
        chunk_count += 1

    num_workers = max(1, min(workers, chunk_count))
    abort_event = threading.Event()
    write_lock = threading.Lock()
    state_lock = threading.Lock()
    downloaded_total = 0
    completed_chunks = 0
    active_src_idx = 0
    src_started_at = time.monotonic()
    last_emit = 0.0
    speed_samples: deque[tuple[float, int]] = deque()
    first_error: list[BaseException] = []

    def _current_source() -> tuple[int, str, str]:
        with state_lock:
            idx = active_src_idx
            url, label = range_sources[idx]
            if tried_urls_out is not None:
                tried_urls_out.add(url)
            return idx, url, label

    def _maybe_switch_or_abort(now: float) -> bool:
        nonlocal active_src_idx, src_started_at
        if (now - src_started_at) < _SLOW_SPEED_WINDOW_SEC:
            return False
        cutoff = now - _SLOW_SPEED_WINDOW_SEC
        while speed_samples and speed_samples[0][0] < cutoff:
            speed_samples.popleft()
        recent_bytes = sum(b for _t, b in speed_samples)
        recent_bps = recent_bytes / _SLOW_SPEED_WINDOW_SEC
        if recent_bps >= _SLOW_SPEED_THRESHOLD_BPS:
            return False

        if active_src_idx + 1 < len(range_sources):
            active_src_idx += 1
            src_started_at = now
            speed_samples.clear()
            return True
        if has_unprobed_fallbacks:
            abort_event.set()
            raise RuntimeError("当前节点下载过慢，自动切换更快线路")
        return False

    with part_path.open("wb") as out_fp:
        out_fp.truncate(total)

        def _worker() -> None:
            nonlocal downloaded_total, completed_chunks, last_emit, active_src_idx, src_started_at
            session = None
            try:
                session = requests.Session()
                while not abort_event.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        abort_event.set()
                        raise RuntimeError("已取消下载")
                    try:
                        chunk_id, start, end = work_queue.get_nowait()
                    except queue.Empty:
                        return

                    expected_len = end - start + 1
                    failures = 0
                    switches = 0
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            abort_event.set()
                            raise RuntimeError("已取消下载")
                        if abort_event.is_set():
                            return

                        src_idx, cur_url, _cur_label = _current_source()
                        written = 0
                        switched = False
                        try:
                            with _get_with_redirects(
                                cur_url,
                                session=session,
                                headers={
                                    "User-Agent": _USER_AGENT,
                                    "Range": f"bytes={start}-{end}",
                                },
                                timeout=(8, 18),
                            ) as resp:
                                if resp.status_code != 206:
                                    raise RuntimeError(f"分片请求返回 HTTP {resp.status_code}")

                                # 严格核对 Content-Range 起止偏移与总大小，防止异常镜像写穿相邻分片
                                cr = (resp.headers.get("Content-Range") or "").strip()
                                m_cr = _CONTENT_RANGE_RE.match(cr)
                                if not m_cr:
                                    raise RuntimeError("分片响应缺少合法 Content-Range 头")
                                r_start, r_end, r_total = (
                                    int(m_cr.group(1)),
                                    int(m_cr.group(2)),
                                    int(m_cr.group(3)),
                                )
                                if r_start != start or r_end != end or r_total != total:
                                    raise RuntimeError(
                                        f"分片范围不匹配（预期 {start}-{end}/{total}，实际 {r_start}-{r_end}/{r_total}）"
                                    )

                                pos = start
                                for blk in resp.iter_content(chunk_size=128 * 1024):
                                    if cancel_event is not None and cancel_event.is_set():
                                        abort_event.set()
                                        raise RuntimeError("已取消下载")
                                    if abort_event.is_set():
                                        return
                                    if not blk:
                                        continue
                                    # 写入前强制边界检查，绝不越界写入相邻分片或膨胀磁盘
                                    if written + len(blk) > expected_len:
                                        raise RuntimeError(
                                            f"分片 {chunk_id} 响应超出声明长度（>{expected_len} 字节）"
                                        )
                                    with write_lock:
                                        out_fp.seek(pos)
                                        out_fp.write(blk)
                                    pos += len(blk)
                                    written += len(blk)
                                    now = time.monotonic()
                                    with state_lock:
                                        downloaded_total += len(blk)
                                        cur = min(downloaded_total, total)
                                        if active_src_idx == src_idx:
                                            speed_samples.append((now, len(blk)))
                                            if written < expected_len and cur < total:
                                                switched = _maybe_switch_or_abort(now)
                                        elif written < expected_len:
                                            switched = True
                                        should_emit = (now - last_emit) >= 0.12 or cur >= total or switched
                                        if should_emit:
                                            last_emit = now
                                        emit_label = range_sources[active_src_idx][1]
                                    if should_emit and progress_cb:
                                        progress_cb(
                                            cur,
                                            total,
                                            f"正在下载（{emit_label} · {num_workers}线程）...",
                                        )
                                    if switched or written == expected_len:
                                        break

                            if not switched and written != expected_len:
                                raise RuntimeError(
                                    f"分片 {chunk_id} 长度不完整（{written}/{expected_len}）"
                                )
                        except Exception:
                            if written > 0:
                                with state_lock:
                                    downloaded_total -= written
                            if abort_event.is_set():
                                raise
                            failures += 1
                            if failures >= 3:
                                raise
                            with state_lock:
                                if active_src_idx == src_idx and active_src_idx + 1 < len(range_sources):
                                    active_src_idx += 1
                                    src_started_at = time.monotonic()
                                    speed_samples.clear()
                            continue

                        if switched:
                            with state_lock:
                                downloaded_total -= written
                            switches += 1
                            if switches > _MAX_CHUNK_SWITCHES:
                                raise RuntimeError(f"分片 {chunk_id} 切换线路次数过多")
                            continue
                        with state_lock:
                            completed_chunks += 1
                        break
            except BaseException as exc:
                with state_lock:
                    if not first_error:
                        first_error.append(exc)
                abort_event.set()
            finally:
                if session is not None:
                    session.close()

        threads = [threading.Thread(target=_worker, daemon=True) for _ in range(num_workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if first_error:
            raise first_error[0]
        if completed_chunks != chunk_count:
            raise RuntimeError(f"分片未全部完成（{completed_chunks}/{chunk_count}）")

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("已取消下载")

    if progress_cb:
        progress_cb(total, total, "下载完成，正在校验 SHA-256...")

    with part_path.open("rb") as chk_fp:
        head = chk_fp.read(2)
    if head != b"MZ":
        raise RuntimeError("下载内容不是有效的 Windows 安装程序")

    actual_size = part_path.stat().st_size
    if actual_size != total:
        raise RuntimeError(f"分片文件大小不完整（{actual_size}/{total}）")
    return actual_size, compute_sha256(part_path)


def _download_single_stream(
    url: str,
    *,
    expected_size: int,
    part_path: Path,
    source_label: str,
    has_more_candidates: bool,
    progress_cb: ProgressCallback | None,
    cancel_event: threading.Event | None,
) -> tuple[int, str]:
    """单连接流式下载（带 PE 头校验、写入字节上限保护、滑窗低速切线与实时 SHA-256 计算）。"""
    started_at = time.monotonic()
    last_emit = 0.0
    speed_samples: deque[tuple[float, int]] = deque()
    max_allowed = expected_size if expected_size > 0 else _MAX_ASSET_BYTES
    if max_allowed > _MAX_ASSET_BYTES:
        raise RuntimeError("安装包大小超出安全上限")

    with _get_with_redirects(
        url,
        headers={"User-Agent": _USER_AGENT},
        timeout=(12, 30),
    ) as resp:
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}")

        content_type = (resp.headers.get("Content-Type") or "").lower()
        if "text/html" in content_type:
            raise RuntimeError("镜像返回了错误网页而非安装包")

        try:
            content_len = int(resp.headers.get("Content-Length") or 0)
        except ValueError:
            content_len = 0
        if content_len > max_allowed:
            raise RuntimeError(f"远端文件大小（{content_len}）超出预期上限（{max_allowed}）")
        total = content_len or expected_size

        hasher = hashlib.sha256()
        downloaded = 0
        first_chunk_checked = False

        with part_path.open("wb") as fp:
            for chunk in resp.iter_content(chunk_size=128 * 1024):
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("已取消下载")
                if not chunk:
                    continue
                if not first_chunk_checked:
                    first_chunk_checked = True
                    if not chunk.startswith(b"MZ"):
                        raise RuntimeError("下载内容不是有效的 Windows 安装程序")
                if downloaded + len(chunk) > max_allowed:
                    raise RuntimeError("下载数据量超出预期大小上限，已中止防止磁盘耗尽")
                fp.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if total > 0 and downloaded >= total:
                    if progress_cb:
                        progress_cb(downloaded, total, f"正在下载（{source_label}）...")
                    break
                speed_samples.append((now, len(chunk)))
                cutoff = now - _SLOW_SPEED_WINDOW_SEC
                while speed_samples and speed_samples[0][0] < cutoff:
                    speed_samples.popleft()
                if has_more_candidates and (now - started_at) >= _SLOW_SPEED_WINDOW_SEC:
                    recent_bps = sum(b for _t, b in speed_samples) / _SLOW_SPEED_WINDOW_SEC
                    if recent_bps < _SLOW_SPEED_THRESHOLD_BPS:
                        raise RuntimeError("当前节点下载过慢，自动切换更快线路")
                if progress_cb and (now - last_emit) >= 0.12:
                    last_emit = now
                    progress_cb(downloaded, total, f"正在下载（{source_label}）...")

    return downloaded, hasher.hexdigest().lower()


def _rank_candidates_by_speed(
    candidates: list[str],
    *,
    raw_url: str = "",
    cancel_event: threading.Event | None = None,
) -> list[tuple[str, tuple[bool, str, int, float] | None, str]]:
    """并发用 256 KB 采样测速候选节点：明确区分成功(ok)/超时未完成(unprobed)/明确失败(failed)。"""
    deadline = time.monotonic() + _PROBE_WALL_TIMEOUT
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("已取消下载")
    if len(candidates) <= 1:
        return [(u, None, "unprobed") for u in candidates]

    results: list[tuple[str, tuple[bool, str, int, float]]] = []
    failed: list[str] = []
    candidates = list(dict.fromkeys(candidates))
    pending = set(candidates)
    timed_out_urls: set[str] = set()
    replies: queue.Queue[tuple[str, tuple[bool, str, int, float] | None, bool]] = queue.Queue()

    def _probe_one(u: str) -> None:
        try:
            info = _probe_range_support(u, timeout=(3.5, 5.5))
        except (requests.Timeout, TimeoutError):
            replies.put((u, None, True))
        except Exception:
            replies.put((u, None, False))
        else:
            replies.put((u, info, False))

    for url in candidates:
        threading.Thread(target=_probe_one, args=(url,), name="update-probe", daemon=True).start()
    while pending:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("已取消下载")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            u, info, timed_out = replies.get(timeout=min(0.1, remaining))
        except queue.Empty:
            continue
        pending.remove(u)
        now = time.monotonic()
        if u == raw_url and results:
            deadline = min(deadline, now + 0.35)
        if timed_out:
            timed_out_urls.add(u)
            continue
        if info is None:
            failed.append(u)
        else:
            if not results:
                deadline = min(deadline, now + (2.0 if raw_url in pending else 0.6))
            results.append((u, info))

    def _rank_key(item: tuple[str, tuple[bool, str, int, float]]) -> tuple[int, float]:
        u, (can_range, _final_url, _total, bps) = item
        is_official = bool(raw_url and u == raw_url)
        effective_bps = bps * (_OFFICIAL_CDN_PREF_FACTOR if is_official else 1.0)
        return (1 if can_range else 0, effective_bps)

    results.sort(key=_rank_key, reverse=True)
    ordered: list[tuple[str, tuple[bool, str, int, float] | None, str]] = [
        (u, info, "ok") for u, info in results
    ]
    for u in candidates:
        if u in pending or u in timed_out_urls:
            ordered.append((u, None, "unprobed"))
    for u in failed:
        ordered.append((u, None, "failed"))
    return ordered


def download_update_asset(
    asset: UpdateAsset,
    *,
    version: str,
    repo: str = GITHUB_REPO,
    github_mirror: str = "",
    dest_dir: Path | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_event: threading.Event | None = None,
) -> Path:
    """并发真实吞吐测速择优 + 4 线程动态小分片下载安装包（支持中段热切节点与强 SHA-256 校验）。"""
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("已取消下载")

    ver = normalize_version(version)
    if not is_valid_version(ver):
        raise ValueError(f"非法更新版本号：{version!r}")
    if not asset.url or not is_trusted_asset_url(asset.url, repo=repo, version=ver, kind=asset.kind):
        raise ValueError("更新下载地址不在受信任的仓库预期范围内")
    if not is_valid_sha256(asset.sha256):
        raise ValueError("更新包缺少合法的 SHA-256 摘要，已拒绝自动下载")
    if asset.size < 0 or asset.size > _MAX_ASSET_BYTES:
        raise ValueError("更新包大小超出安全上限")

    expected_sha = asset.sha256.strip().lower()
    updates_root = (dest_dir or (get_default_data_dir() / "updates")).resolve()
    target_root = (updates_root / ver).resolve()
    if not target_root.is_relative_to(updates_root):
        raise ValueError("更新缓存目录越界")
    target_root.mkdir(parents=True, exist_ok=True)

    safe_name = safe_local_installer_name(ver, asset.kind)
    final_path = (target_root / safe_name).resolve()
    if not final_path.is_relative_to(target_root):
        raise ValueError("更新文件路径越界")

    if final_path.exists():
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("已取消下载")
        cached_size = final_path.stat().st_size
        size_ok = asset.size <= 0 or cached_size == asset.size
        if size_ok and compute_sha256(final_path) == expected_sha:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("已取消下载")
            if progress_cb:
                progress_cb(cached_size, cached_size, "已校验本地缓存安装包")
            return final_path

    has_custom_mirror = bool((github_mirror or "").strip())
    prefer_direct = (not has_custom_mirror) and has_system_proxy()
    candidates = build_candidate_urls(
        asset.url,
        github_mirror=github_mirror,
        allow_public_mirrors=True,
        prefer_direct=prefer_direct,
    )

    if not has_custom_mirror and len(candidates) > 1 and (asset.size == 0 or asset.size >= _PARALLEL_MIN_BYTES):
        if progress_cb:
            progress_cb(0, asset.size, "正在测速选择最快下载节点...")
        ranked_entries = _rank_candidates_by_speed(
            candidates,
            raw_url=asset.url,
            cancel_event=cancel_event,
        )
    else:
        ranked_entries = [(u, None, "unprobed") for u in candidates]

    total_candidates = len(ranked_entries)
    probed_range_pool: list[tuple[int, str, str, str, int]] = []
    for pos_idx, (u, info, p_state) in enumerate(ranked_entries, start=1):
        if p_state == "ok" and info is not None:
            can_r, res_u, p_total, _bps = info
            if can_r and p_total >= _PARALLEL_MIN_BYTES and (asset.size <= 0 or p_total == asset.size):
                probed_range_pool.append(
                    (
                        pos_idx,
                        u,
                        res_u,
                        f"{describe_download_source(u, asset.url)} {pos_idx}/{total_candidates}",
                        p_total,
                    )
                )

    attempted_candidates: set[str] = set()
    official_failed = any(u == asset.url and state == "failed" for u, _, state in ranked_entries)
    official_retry = False
    official_tried_alone = False
    remaining_entries = deque(enumerate(ranked_entries, start=1))
    last_error = "没有通过测速的可用线路"
    while remaining_entries or official_retry:
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("已取消下载")
        # 混源校验失败无法归责于某个节点。官方线路若测速失败，仅在其他线路耗尽后兜底一次。
        retry_direct = official_retry and (not official_failed or not remaining_entries)
        if retry_direct:
            official_retry = False
            url = asset.url
            source_tag = "GitHub 官方直连（独立重试）"
        else:
            idx, (url, probed_info, probe_state) = remaining_entries.popleft()
            if probe_state == "failed" or url in attempted_candidates:
                continue
            source_tag = f"{describe_download_source(url, asset.url)} {idx}/{total_candidates}"
        attempted_candidates.add(url)

        if progress_cb:
            progress_cb(0, asset.size, f"正在连接 {source_tag}...")

        part_path = target_root / f"{safe_name}.{uuid.uuid4().hex[:8]}.part"
        try:
            downloaded = 0
            actual_sha = ""
            used_parallel = False
            mixed_sources = False

            if not retry_direct and (asset.size == 0 or asset.size >= _PARALLEL_MIN_BYTES):
                try:
                    info_tuple = probed_info if probed_info is not None else _probe_range_support(url)
                    can_range, resolved_url, probed_total, _bps = info_tuple
                    size_matches = asset.size <= 0 or probed_total == asset.size
                    if can_range and probed_total >= _PARALLEL_MIN_BYTES and size_matches:
                        pool_sources: list[tuple[str, str]] = [(resolved_url, source_tag)]
                        resolved_to_cand: dict[str, str] = {resolved_url: url}
                        for p_idx, p_cand, p_url, p_label, p_tot in probed_range_pool:
                            if (
                                p_idx > idx
                                and p_cand not in attempted_candidates
                                and p_tot == probed_total
                                and p_url not in resolved_to_cand
                            ):
                                pool_sources.append((p_url, p_label))
                                resolved_to_cand[p_url] = p_cand
                        # 仅统计真正超时未测完的备选线路，已探测失败的死链绝不计入
                        unprobed_after = any(
                            ranked_entries[k][2] == "unprobed"
                            and ranked_entries[k][0] not in attempted_candidates
                            for k in range(idx, total_candidates)
                        )
                        tried_resolved: set[str] = set()
                        try:
                            downloaded, actual_sha = _download_parallel_chunks(
                                pool_sources,
                                total=probed_total,
                                part_path=part_path,
                                has_unprobed_fallbacks=unprobed_after,
                                progress_cb=progress_cb,
                                cancel_event=cancel_event,
                                tried_urls_out=tried_resolved,
                            )
                            used_parallel = True
                            mixed_sources = len(tried_resolved) > 1
                            if not mixed_sources and url == asset.url:
                                official_tried_alone = True
                        finally:
                            for r_u in tried_resolved:
                                cand_u = resolved_to_cand.get(r_u)
                                if cand_u:
                                    attempted_candidates.add(cand_u)
                except RuntimeError as exc:
                    if "已取消下载" in str(exc) or "下载过慢" in str(exc):
                        raise
                    if any(
                        tok in str(exc)
                        for tok in ("非 HTTPS", "错误网页", "不是有效的 Windows 安装程序", "HTTP ")
                    ):
                        raise
                    _safe_unlink(part_path)
                except Exception:
                    _safe_unlink(part_path)

            if not used_parallel:
                if url == asset.url:
                    official_tried_alone = True
                has_viable_more = not retry_direct and any(
                    state != "failed" and u not in attempted_candidates
                    for _, (u, _, state) in remaining_entries
                )
                downloaded, actual_sha = _download_single_stream(
                    url,
                    expected_size=asset.size,
                    part_path=part_path,
                    source_label=source_tag,
                    has_more_candidates=has_viable_more,
                    progress_cb=progress_cb,
                    cancel_event=cancel_event,
                )

            if cancel_event is not None and cancel_event.is_set():
                _safe_unlink(part_path)
                raise RuntimeError("已取消下载")

            if downloaded <= 0:
                _safe_unlink(part_path)
                last_error = "下载文件为空"
                continue

            if asset.size > 0 and downloaded != asset.size:
                _safe_unlink(part_path)
                last_error = f"安装包大小不匹配（预期 {asset.size} 字节，实际 {downloaded} 字节）"
                continue

            if actual_sha != expected_sha:
                _safe_unlink(part_path)
                last_error = "安装包 SHA-256 校验不匹配，已拒绝安装并尝试下一线路"
                if mixed_sources and not official_tried_alone:
                    official_retry = True
                continue

            if cancel_event is not None and cancel_event.is_set():
                _safe_unlink(part_path)
                raise RuntimeError("已取消下载")

            os.replace(part_path, final_path)
            if progress_cb:
                progress_cb(downloaded, downloaded, "下载与校验完成")
            return final_path

        except RuntimeError as exc:
            _safe_unlink(part_path)
            if "已取消下载" in str(exc):
                raise
            last_error = str(exc)
        except Exception as exc:
            _safe_unlink(part_path)
            last_error = str(exc)

    raise RuntimeError(f"所有下载线路均失败：{last_error}")


def can_auto_install() -> bool:
    """仅打包为冻结 exe 后允许执行应用内静默安装替换。"""
    return bool(getattr(sys, "frozen", False)) and sys.platform == "win32"


def resolve_system_powershell() -> str:
    """定位 Windows 系统目录下的绝对路径 powershell.exe，防止当前目录可执行文件劫持。"""
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("powershell.exe")
    if found:
        return found
    return str(candidate)


def build_updater_powershell_payload(
    *,
    installer_path: Path,
    install_dir: Path,
    exe_path: Path,
    worker_exe_path: Path,
    expected_sha256: str,
    pid: int,
    log_path: Path,
    inno_log_path: Path,
    worker_pid: int = 0,
) -> tuple[str, dict[str, object]]:
    """返回纯静态 PowerShell 脚本与独立 JSON 参数，杜绝任何路径字符拼接注入风险。"""
    if not is_valid_sha256(expected_sha256):
        raise ValueError("缺少合法的 SHA-256 摘要")
    params: dict[str, object] = {
        "installer": str(installer_path),
        "installDir": str(install_dir),
        "appExe": str(exe_path),
        "workerExe": str(worker_exe_path),
        "workerPid": int(worker_pid),
        "expectedSha256": expected_sha256.strip().lower(),
        "oldPid": int(pid),
        "logFile": str(log_path),
        "innoLog": str(inno_log_path),
    }
    return _STATIC_UPDATER_PS1, params


def _powershell_spawn_flags() -> int:
    """Windows 下不能同时组合 CREATE_NO_WINDOW 与 DETACHED_PROCESS，否则 powershell.exe 会静默空退。"""
    return (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )


def launch_installer_after_exit(
    installer_path: Path,
    *,
    expected_sha256: str,
    verify_hash_now: bool = False,
    worker_pid: int = 0,
) -> Path:
    """拉起静态更新脚本与独立 JSON 参数（执行前在脚本中紧邻启动再次复核 SHA-256），不阻塞 GUI 线程。"""
    if not can_auto_install():
        raise RuntimeError("当前为源码开发模式，不支持原地覆盖安装，请前往 Release 页面下载安装包。")
    resolved_installer = installer_path.resolve()
    if not resolved_installer.is_file():
        raise FileNotFoundError(f"安装包不存在：{resolved_installer}")
    if not is_valid_sha256(expected_sha256):
        raise ValueError("缺少合法的 SHA-256 摘要，拒绝执行安装程序")
    if verify_hash_now and compute_sha256(resolved_installer) != expected_sha256.strip().lower():
        raise RuntimeError("安装包执行前 SHA-256 校验失败，已拒绝运行")

    install_dir = get_app_root_dir().resolve()
    exe_path = Path(sys.executable).resolve()
    worker_exe_path = (install_dir / "_internal" / "pbt_worker.exe").resolve()
    data_dir = get_default_data_dir()
    log_dir = data_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    token = uuid.uuid4().hex[:8]
    log_path = log_dir / "updater.log"
    inno_log_path = log_dir / f"inno_setup_{stamp}_{token}.log"

    script_dir = data_dir / "updates"
    script_dir.mkdir(parents=True, exist_ok=True)
    script_path = script_dir / f"apply_update_{stamp}_{token}.ps1"
    params_path = script_dir / f"apply_update_{stamp}_{token}.json"

    script_content, params_payload = build_updater_powershell_payload(
        installer_path=resolved_installer,
        install_dir=install_dir,
        exe_path=exe_path,
        worker_exe_path=worker_exe_path,
        worker_pid=worker_pid,
        expected_sha256=expected_sha256,
        pid=os.getpid(),
        log_path=log_path,
        inno_log_path=inno_log_path,
    )
    # 写入独立参数 JSON 与带 UTF-8 BOM 的静态 PowerShell 脚本
    params_path.write_text(json.dumps(params_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    script_path.write_text(script_content, encoding="utf-8-sig")

    powershell_exe = resolve_system_powershell()
    subprocess.Popen(
        [
            powershell_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
            "-ParamsPath",
            str(params_path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=_powershell_spawn_flags(),
        close_fds=True,
    )
    return script_path
