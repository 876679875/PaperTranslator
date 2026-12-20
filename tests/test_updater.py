"""自动更新模块、数据目录迁移、缓存补齐、安全加固与发版构建脚本的单元测试。"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import build_release  # noqa: E402
import config as cfg_mod  # noqa: E402
import runner as runner_mod  # noqa: E402
import updater  # noqa: E402


FAKE_SHA_SETUP = "a" * 64
FAKE_SHA_PATCH = "b" * 64
REPO = "876679875/PaperTranslator"


def test_version_parsing_and_comparison() -> None:
    assert updater.normalize_version(" v1.5.0 ") == "1.5.0"
    assert updater.is_valid_version("1.5.0")
    assert updater.is_valid_version("v1.5.0")
    assert not updater.is_valid_version("1.5")
    assert not updater.is_valid_version("../1.5.0")
    assert updater.is_newer_version("1.5.1", "1.5.0")
    assert updater.is_newer_version("2.0.0", "1.9.9")
    assert not updater.is_newer_version("1.5.0", "1.5.0")
    assert not updater.is_newer_version("1.4.9", "1.5.0")


def test_trusted_urls_binding_and_safe_filename() -> None:
    good_dl = f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Setup.exe"
    wrong_name = f"https://github.com/{REPO}/releases/download/v1.5.1/Other.exe"
    encoded_sep = f"https://github.com/{REPO}/releases/download/v1.5.1/..%2fPaperTranslator-v1.5.1-Setup.exe"
    bad_dl = "https://evil.example.com/876679875/PaperTranslator/releases/download/v1.5.1/a.exe"
    other_repo = "https://github.com/other/Repo/releases/download/v1.5.1/a.exe"

    assert updater.is_trusted_asset_url(good_dl, repo=REPO, version="1.5.1", kind="installer")
    assert not updater.is_trusted_asset_url(wrong_name, repo=REPO, version="1.5.1", kind="installer")
    assert not updater.is_trusted_asset_url(encoded_sep, repo=REPO, version="1.5.1", kind="installer")
    assert not updater.is_trusted_asset_url(bad_dl, repo=REPO)
    assert not updater.is_trusted_asset_url(other_repo, repo=REPO)

    assert updater.safe_local_installer_name("v1.5.1", "installer") == "PaperTranslator-v1.5.1-Setup.exe"
    assert updater.safe_local_installer_name("1.5.1", "patch") == "PaperTranslator-v1.5.1-Update.exe"
    with pytest.raises(ValueError):
        updater.safe_local_installer_name("1.5.1/../../evil", "patch")


def test_select_best_asset_by_runtime_revision_and_layout(tmp_path: Path) -> None:
    setup = updater.UpdateAsset(
        name="PaperTranslator-v1.5.1-Setup.exe",
        url=f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Setup.exe",
        sha256=FAKE_SHA_SETUP,
        size=1000,
        kind="installer",
    )
    patch = updater.UpdateAsset(
        name="PaperTranslator-v1.5.1-Update.exe",
        url=f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Update.exe",
        sha256=FAKE_SHA_PATCH,
        size=200,
        kind="patch",
    )
    assert updater.select_best_asset(setup, patch, remote_runtime_revision=1, current_runtime_revision=1) == patch
    assert updater.select_best_asset(setup, patch, remote_runtime_revision=2, current_runtime_revision=1) == setup
    assert updater.select_best_asset(setup, patch, remote_runtime_revision=0, current_runtime_revision=1) == setup
    assert updater.select_best_asset(setup, patch, remote_runtime_revision=None, current_runtime_revision=1) == setup
    assert updater.select_best_asset(setup, patch, remote_runtime_revision=1, current_runtime_revision=1, allow_patch=False) == setup

    # 旧版根目录 Worker 或无 _internal/app_code 布局自动禁止 patch
    legacy_dir = tmp_path / "legacy_app"
    (legacy_dir / "_internal").mkdir(parents=True)
    (legacy_dir / "pbt_worker.exe").write_bytes(b"MZ")
    assert not updater.is_patch_layout_supported(legacy_dir)

    mid_dir = tmp_path / "mid_app"
    (mid_dir / "_internal").mkdir(parents=True)
    (mid_dir / "_internal" / "pbt_worker.exe").write_bytes(b"MZ")
    assert not updater.is_patch_layout_supported(mid_dir)

    new_dir = tmp_path / "new_app"
    (new_dir / "_internal" / "app_code").mkdir(parents=True)
    (new_dir / "_internal" / "pbt_worker.exe").write_bytes(b"MZ")
    (new_dir / "_internal" / "app_code" / "config.py").write_text("APP_VERSION='1.5.4'\n", encoding="utf-8")
    assert updater.is_patch_layout_supported(new_dir)


def test_parse_manifest_and_github_release() -> None:
    payload = {
        "version": "1.5.1",
        "tag": "v1.5.1",
        "runtime_revision": 1,
        "release_url": f"https://github.com/{REPO}/releases/tag/v1.5.1",
        "notes": "- 修复测试问题",
        "installer": {
            "name": "PaperTranslator-v1.5.1-Setup.exe",
            "url": f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Setup.exe",
            "sha256": FAKE_SHA_SETUP,
            "size": 10000,
        },
        "patch": {
            "name": "PaperTranslator-v1.5.1-Update.exe",
            "url": f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Update.exe",
            "sha256": FAKE_SHA_PATCH,
            "size": 2000,
        },
    }
    info = updater.parse_manifest(payload, repo=REPO, current_runtime_revision=1, allow_patch=True)
    assert info is not None
    assert info.version == "1.5.1"
    assert info.selected_asset.kind == "patch"

    # 运行库版本升级时自动切换完整包
    info_full = updater.parse_manifest(payload, repo=REPO, current_runtime_revision=2, allow_patch=True)
    assert info_full is not None
    assert info_full.selected_asset.kind == "installer"

    # 资产名与版本不匹配或伪造 SHA-256 被拒绝
    bad_payload = dict(payload)
    bad_payload["patch"] = dict(payload["patch"], name="wrong.exe")
    bad_payload["installer"] = dict(payload["installer"], sha256="not-a-sha")
    assert updater.parse_manifest(bad_payload, repo=REPO, current_runtime_revision=1, allow_patch=True) is None

    # 解析 SHA256SUMS + GitHub Release API（仅认严格 HTML 注释标记）
    sums = updater.parse_sha256_sums(
        f"{FAKE_SHA_SETUP}  PaperTranslator-v1.5.1-Setup.exe\n"
        f"{FAKE_SHA_PATCH} *PaperTranslator-v1.5.1-Update.exe\n"
        f"{FAKE_SHA_PATCH}  ../bad.exe\n"
    )
    assert "PaperTranslator-v1.5.1-Setup.exe" in sums
    assert "../bad.exe" not in sums

    gh_payload = {
        "tag_name": "v1.5.1",
        "html_url": f"https://github.com/{REPO}/releases/tag/v1.5.1",
        "body": "普通文本提及 runtime_revision: 99 不应误判\n<!-- runtime_revision:1 -->",
        "assets": [
            {
                "name": "PaperTranslator-v1.5.1-Setup.exe",
                "browser_download_url": f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Setup.exe",
                "size": 10000,
            },
            {
                "name": "PaperTranslator-v1.5.1-Update.exe",
                "browser_download_url": f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Update.exe",
                "size": 2000,
            },
        ],
    }
    gh_info = updater.parse_github_release(
        gh_payload,
        repo=REPO,
        sha256_map=sums,
        current_runtime_revision=1,
        allow_patch=True,
    )
    assert gh_info is not None
    assert gh_info.runtime_revision == 1
    assert gh_info.selected_asset.kind == "patch"


def test_metadata_redirect_whitelist(monkeypatch: pytest.MonkeyPatch) -> None:
    class _RedirectResp:
        def __init__(self, location: str) -> None:
            self.status_code = 302
            self.headers = {"Location": location}

    monkeypatch.setattr(
        updater.requests,
        "get",
        lambda url, **kw: _RedirectResp("https://evil.example.com/latest.json"),
    )
    with pytest.raises(RuntimeError, match="白名单"):
        updater._fetch_json(f"https://raw.githubusercontent.com/{REPO}/main/latest.json")


def test_build_candidate_urls_ordering_and_validation() -> None:
    raw = f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Update.exe"
    urls_default = updater.build_candidate_urls(raw, prefer_direct=False)
    assert urls_default[-1] == raw
    assert urls_default[0].startswith("https://edgeone.gh-proxy.org/")
    assert not any("ghfast.top" in u for u in urls_default)

    urls_proxy = updater.build_candidate_urls(raw, prefer_direct=True)
    assert urls_proxy[0] == raw

    urls_custom = updater.build_candidate_urls(raw, github_mirror="https://mirror.example.com")
    assert urls_custom[0] == f"https://mirror.example.com/{raw}"

    urls_http = updater.build_candidate_urls(raw, github_mirror="http://insecure.example.com")
    assert not any("insecure.example.com" in u for u in urls_http)


def test_failed_probe_not_treated_as_unprobed_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    total = 5 * 1024 * 1024
    raw_url = f"https://github.com/{REPO}/releases/download/v1.5.4/PaperTranslator-v1.5.4-Update.exe"
    fake_sha = "a" * 64
    asset = updater.UpdateAsset(
        name="PaperTranslator-v1.5.4-Update.exe",
        url=raw_url,
        sha256=fake_sha,
        size=total,
        kind="patch",
    )

    def fake_probe(url: str, **kwargs):
        if "edgeone.gh-proxy.org" in url:
            return (True, url, total, 500_000.0)
        raise ConnectionError("dead mirror")

    captured: dict[str, object] = {}

    def fake_parallel(range_sources, *, total, part_path, has_unprobed_fallbacks, **kwargs):
        captured["range_sources"] = list(range_sources)
        captured["has_unprobed_fallbacks"] = has_unprobed_fallbacks
        part_path.write_bytes(b"MZ" + b"0" * (total - 2))
        return total, fake_sha

    monkeypatch.setattr(updater, "has_system_proxy", lambda: False)
    monkeypatch.setattr(updater, "_probe_range_support", fake_probe)
    monkeypatch.setattr(updater, "_download_parallel_chunks", fake_parallel)

    out = updater.download_update_asset(asset, version="1.5.4", repo=REPO, dest_dir=tmp_path)
    assert out.is_file()
    # 其余镜像全部明确报错失败，绝不能将其误算作未测速备选线路而掐断唯一存活线路
    assert captured["has_unprobed_fallbacks"] is False
    assert len(captured["range_sources"]) == 1
    assert "edgeone.gh-proxy.org" in captured["range_sources"][0][0]


def test_download_update_asset_verification_limits_and_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload_bytes = b"MZ" + b"0123456789ABCDEF" * 64
    expected_sha = hashlib.sha256(payload_bytes).hexdigest()
    asset = updater.UpdateAsset(
        name="PaperTranslator-v1.5.1-Update.exe",
        url=f"https://github.com/{REPO}/releases/download/v1.5.1/PaperTranslator-v1.5.1-Update.exe",
        sha256=expected_sha,
        size=len(payload_bytes),
        kind="patch",
    )

    class _FakeResp:
        def __init__(self, url: str, data: bytes, content_length: int | None = None) -> None:
            self.url = url
            self.status_code = 200
            self.headers = {
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data) if content_length is None else content_length),
            }
            self._data = data

        def iter_content(self, chunk_size: int = 1024):
            for i in range(0, len(self._data), chunk_size):
                yield self._data[i : i + chunk_size]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    # 1. 响应超出预期大小时立即拒绝，不写超限数据
    monkeypatch.setattr(updater, "has_system_proxy", lambda: True)
    monkeypatch.setattr(
        updater.requests,
        "get",
        lambda url, **kw: _FakeResp(url, payload_bytes + b"EXTRA_DATA", content_length=len(payload_bytes)),
    )
    with pytest.raises(RuntimeError, match="超出预期大小上限"):
        updater.download_update_asset(asset, version="1.5.1", repo=REPO, dest_dir=tmp_path)

    # 2. 错误 SHA-256 拒绝落盘
    wrong_bytes = b"MZ" + b"X" * (len(payload_bytes) - 2)
    monkeypatch.setattr(updater.requests, "get", lambda url, **kw: _FakeResp(url, wrong_bytes))
    with pytest.raises(RuntimeError, match="SHA-256"):
        updater.download_update_asset(asset, version="1.5.1", repo=REPO, dest_dir=tmp_path)

    # 3. 正常下载与缓存复用
    call_count = {"n": 0}

    def fake_good_get(url: str, **kwargs):
        call_count["n"] += 1
        return _FakeResp(url, payload_bytes)

    monkeypatch.setattr(updater.requests, "get", fake_good_get)
    out_file = updater.download_update_asset(asset, version="1.5.1", repo=REPO, dest_dir=tmp_path)
    assert out_file.is_file()
    assert updater.compute_sha256(out_file) == expected_sha
    assert call_count["n"] == 1

    out_file_2 = updater.download_update_asset(asset, version="1.5.1", repo=REPO, dest_dir=tmp_path)
    assert out_file_2 == out_file
    assert call_count["n"] == 1

    # 4. 取消事件立即中止
    cancel_evt = threading.Event()
    cancel_evt.set()
    with pytest.raises(RuntimeError, match="已取消下载"):
        updater.download_update_asset(
            asset,
            version="1.5.1",
            repo=REPO,
            dest_dir=tmp_path,
            cancel_event=cancel_evt,
        )


def test_parallel_chunks_reject_bad_content_range(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    part_path = tmp_path / "test.part"

    class _BadRangeResp:
        def __init__(self, url: str) -> None:
            self.url = url
            self.status_code = 206
            self.headers = {"Content-Range": "bytes 0-99/1048576"}

        def iter_content(self, chunk_size: int = 1024):
            yield b"MZ" + b"0" * 98

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class _FakeSession:
        def get(self, url: str, **kwargs):
            return _BadRangeResp(url)

        def close(self) -> None:
            pass

    monkeypatch.setattr(updater.requests, "Session", _FakeSession)
    with pytest.raises(RuntimeError, match="分片范围不匹配"):
        updater._download_parallel_chunks(
            [("https://github.com/test", "test")],
            total=1024 * 1024,
            part_path=part_path,
            has_unprobed_fallbacks=False,
            progress_cb=None,
            cancel_event=None,
            workers=1,
        )


def test_static_powershell_payload_no_path_interpolation(tmp_path: Path) -> None:
    tricky_dir = Path(r"C:\Program Files\Paper’Translator")
    script, params = updater.build_updater_powershell_payload(
        installer_path=tmp_path / "PaperTranslator-v1.5.1-Update.exe",
        install_dir=tricky_dir,
        exe_path=tricky_dir / "科研论文双语翻译工具.exe",
        worker_exe_path=tricky_dir / "_internal" / "pbt_worker.exe",
        expected_sha256=FAKE_SHA_PATCH,
        pid=12345,
        log_path=tmp_path / "updater.log",
        inno_log_path=tmp_path / "inno.log",
    )
    # 路径仅放入独立 JSON 参数，绝不拼接进 PowerShell 源代码
    assert "Paper’Translator" not in script
    assert "ConvertFrom-Json" in script
    assert "-LiteralPath" in script
    assert "Get-FileHash" in script
    assert "Test-WorkerAlive" in script
    assert params["expectedSha256"] == FAKE_SHA_PATCH
    assert params["oldPid"] == 12345
    assert params["installDir"] == str(tricky_dir)


def test_seed_bundled_cache_multi_source_and_zero_byte_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 新预置缓存只有 models，旧缓存有 fonts；目标含一个 0 字节损坏字体和一个正常字体
    new_bundled = tmp_path / "app" / "bundled_cache" / "babeldoc"
    legacy_bundled = tmp_path / "app" / "data" / "engine_home" / ".cache" / "babeldoc"
    (new_bundled / "models").mkdir(parents=True)
    (new_bundled / "models" / "layout.onnx").write_bytes(b"onnx-data")
    (legacy_bundled / "fonts").mkdir(parents=True)
    (legacy_bundled / "fonts" / "a.ttf").write_bytes(b"good-a")
    (legacy_bundled / "fonts" / "b.ttf").write_bytes(b"good-b")

    target = tmp_path / "user" / ".cache" / "babeldoc"
    (target / "fonts").mkdir(parents=True)
    (target / "fonts" / "a.ttf").write_bytes(b"existing-a")
    (target / "fonts" / "b.ttf").write_bytes(b"")  # 0 字节损坏

    monkeypatch.setattr(runner_mod, "BUNDLED_CACHE_DIR", new_bundled)
    monkeypatch.setattr(runner_mod, "PROJECT_ROOT", tmp_path / "app")

    copied = runner_mod.seed_bundled_babeldoc_cache(None, target)
    assert copied == 2  # layout.onnx + 修复 b.ttf
    assert (target / "models" / "layout.onnx").read_bytes() == b"onnx-data"
    assert (target / "fonts" / "a.ttf").read_bytes() == b"existing-a"
    assert (target / "fonts" / "b.ttf").read_bytes() == b"good-b"


def test_legacy_migration_rewrites_glossary_paths_and_corrupt_backup(tmp_path: Path) -> None:
    legacy_data = tmp_path / "legacy_data"
    (legacy_data / "glossaries").mkdir(parents=True)
    old_csv = legacy_data / "glossaries" / "custom.csv"
    old_csv.write_text("source,target,tgt_lng\na,b,zh\n", encoding="utf-8")
    external_csv = tmp_path / "external" / "ext.csv"
    external_csv.parent.mkdir(parents=True)
    external_csv.write_text("source,target,tgt_lng\nx,y,zh\n", encoding="utf-8")

    (legacy_data / "config.json").write_text(
        json.dumps(
            {
                "lang_out": "zh",
                "selected_glossaries": [str(old_csv), str(external_csv)],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    new_data = tmp_path / "new_data"
    new_data.mkdir()
    cfg_mod._migrate_legacy_data_if_needed(legacy_data, new_data)

    migrated_cfg = cfg_mod.load_config(new_data / "config.json")
    assert str(new_data / "glossaries" / "custom.csv") in migrated_cfg.selected_glossaries
    assert str(external_csv) in migrated_cfg.selected_glossaries

    # 损坏 JSON 备份而不静默覆盖丢失
    broken = tmp_path / "broken_config.json"
    broken.write_text("{bad json", encoding="utf-8")
    _ = cfg_mod.load_config(broken)
    backups = list(tmp_path.glob("broken_config.json.corrupt.*"))
    assert len(backups) == 1


def test_cross_origin_redirect_strips_authorization_header() -> None:
    handler = cfg_mod._SafeAuthRedirectHandler()
    req = urllib.request.Request(
        "https://api.example.com/v1/models",
        headers={"Authorization": "Bearer secret-key", "Accept": "application/json"},
    )
    redirected = handler.redirect_request(req, None, 302, "Found", {}, "https://evil.other.com/v1/models")
    assert redirected is not None
    assert "Authorization" not in redirected.headers
    assert "Authorization" not in redirected.unredirected_hdrs

    assert cfg_mod._is_loopback_url("http://127.0.0.1:11434/v1")
    assert cfg_mod._is_loopback_url("http://localhost:11434/v1")
    assert not cfg_mod._is_loopback_url("https://localhost.evil.com/v1")


def test_build_release_version_consistency_and_portable_zip_privacy_guard(tmp_path: Path) -> None:
    build_release.verify_version_consistency(cfg_mod.APP_VERSION)
    notes = build_release.extract_changelog_notes(cfg_mod.APP_VERSION)
    assert len(notes) > 20
    assert "自动检查更新" in build_release.extract_changelog_notes("1.5.0")

    # 构造含个人配置与非白名单术语表的 dist，验证 portable_zip 强制拦截
    fake_dist = tmp_path / "dist_app"
    (fake_dist / "_internal" / "app_code").mkdir(parents=True)
    (fake_dist / "data" / "glossaries").mkdir(parents=True)
    (fake_dist / f"{build_release.APP_NAME}.exe").write_bytes(b"MZ")
    (fake_dist / "_internal" / "pbt_worker.exe").write_bytes(b"MZ")
    (fake_dist / "_internal" / "app_code" / "config.py").write_text("APP_VERSION='1.5.4'\n", encoding="utf-8")
    (fake_dist / "_internal" / "app_code" / "engine_worker.py").write_text("def main(a): return 0\n", encoding="utf-8")
    (fake_dist / "data" / "config.json").write_text('{"api_key": "secret"}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="隐私泄露"):
        build_release.create_portable_archive(
            cfg_mod.APP_VERSION,
            dist_app_dir=fake_dist,
            out_dir=tmp_path / "out",
        )

    # 移除 config.json 后，仅保留官方白名单示例术语表，不混入用户自建术语表
    (fake_dist / "data" / "config.json").unlink()
    (fake_dist / "data" / "glossaries" / build_release.STARTER_GLOSSARY_NAME).write_text("source,target,tgt_lng\n", encoding="utf-8")
    (fake_dist / "data" / "glossaries" / "private_notes.csv").write_text("secret,val,zh\n", encoding="utf-8")

    zip_path = build_release.create_portable_archive(
        cfg_mod.APP_VERSION,
        dist_app_dir=fake_dist,
        out_dir=tmp_path / "out",
    )
    import zipfile

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        assert any(build_release.STARTER_GLOSSARY_NAME in n for n in names)
        assert not any("private_notes.csv" in n for n in names)
        assert not any("config.json" in n for n in names)


def test_safe_glossary_filename_validation() -> None:
    from main_window import MainWindow

    assert MainWindow._validate_safe_glossary_filename("氢内燃机") == "氢内燃机.csv"
    assert MainWindow._validate_safe_glossary_filename("terms.csv") == "terms.csv"
    assert MainWindow._validate_safe_glossary_filename("../evil") is None
    assert MainWindow._validate_safe_glossary_filename(r"a\b") is None
    assert MainWindow._validate_safe_glossary_filename("CON") is None
    assert MainWindow._validate_safe_glossary_filename("C:test") is None


def test_check_for_updates_concurrent_race_ignores_slow_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    import time as _time

    release_evt = threading.Event()
    fake_manifest = {
        "version": "1.5.5",
        "tag": "v1.5.5",
        "runtime_revision": 3,
        "notes": "fast check",
        "installer": {
            "name": "PaperTranslator-v1.5.5-Setup.exe",
            "url": f"https://github.com/{REPO}/releases/download/v1.5.5/PaperTranslator-v1.5.5-Setup.exe",
            "sha256": FAKE_SHA_SETUP,
            "size": 10000,
        },
        "patch": {
            "name": "PaperTranslator-v1.5.5-Update.exe",
            "url": f"https://github.com/{REPO}/releases/download/v1.5.5/PaperTranslator-v1.5.5-Update.exe",
            "sha256": FAKE_SHA_PATCH,
            "size": 2000,
        },
    }

    def fake_fetch(url: str, timeout=(3.0, 5.0)):
        if "raw.githubusercontent.com" in url:
            release_evt.wait(timeout=3.0)
            raise TimeoutError("slow raw")
        return fake_manifest

    monkeypatch.setattr(updater, "_fetch_json", fake_fetch)
    t0 = _time.monotonic()
    try:
        res = updater.check_for_updates(
            current_version="1.5.4",
            current_runtime_revision=3,
            repo=REPO,
            force_api_verify=True,
        )
        dt = _time.monotonic() - t0
    finally:
        release_evt.set()

    assert res.has_update is True
    assert res.latest is not None and res.latest.version == "1.5.5"
    assert dt < 1.0
