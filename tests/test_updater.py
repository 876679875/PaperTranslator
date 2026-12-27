"""自动更新模块、数据目录迁移、缓存补齐、安全加固与发版构建脚本的单元测试。"""

from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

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
    assert params["workerPid"] == 0
    assert 'Get-CimInstance Win32_Process -Filter "Name=\'pbt_worker.exe\'" -ErrorAction Stop' in script
    assert "Get-Process -Name pbt_worker -ErrorAction Stop" in script
    assert "Get-Process -Id $workerPid" in script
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
    for module in build_release.APP_CODE_MODULES:
        (fake_dist / "_internal" / "app_code" / f"{module}.py").write_text("# test\n", encoding="utf-8")
    (fake_dist / "data" / "config.json").write_text('{"api_key": "secret"}', encoding="utf-8")

    with pytest.raises(RuntimeError, match="隐私泄露"):
        build_release.create_portable_archive(
            cfg_mod.APP_VERSION,
            dist_app_dir=fake_dist,
            out_dir=tmp_path / "out",
        )

    # 移除 config.json 后，仅保留官方白名单示例术语表，不混入用户自建术语表
    (fake_dist / "data" / "config.json").unlink()
    (fake_dist / "data" / "glossaries" / build_release.STARTER_GLOSSARY_NAME).write_text("private", encoding="utf-8")
    (fake_dist / "data" / "glossaries" / "private_notes.csv").write_text("secret,val,zh\n", encoding="utf-8")

    zip_path = build_release.create_portable_archive(
        cfg_mod.APP_VERSION,
        dist_app_dir=fake_dist,
        out_dir=tmp_path / "out",
    )
    import zipfile

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = zf.namelist()
        glossary = next(n for n in names if build_release.STARTER_GLOSSARY_NAME in n)
        assert zf.read(glossary).decode("utf-8").splitlines() == [
            "source,target,tgt_lng",
            "ablation study,消融实验,zh",
            "state-of-the-art,现有最优,zh",
            "ground truth,真值,zh",
        ]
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


class _StreamResponse:
    def __init__(self, *chunks: bytes, status=200, **headers):
        self.status_code = status
        self.headers = headers
        self.chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size):
        yield from self.chunks

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _manifest(version: str) -> dict:
    return {
        "version": version,
        "installer": {
            "name": updater.safe_local_installer_name(version, "installer"),
            "url": updater.expected_asset_url(version, "installer"),
            "sha256": FAKE_SHA_SETUP,
        },
    }


def test_forced_check_waits_for_api_after_both_old_manifests(monkeypatch):
    latest = _manifest("1.6.0")["installer"]
    seen = []

    def get(url, **kwargs):
        seen.append((url, threading.current_thread().daemon))
        assert kwargs["stream"] and not kwargs["allow_redirects"]
        if url.endswith("SHA256SUMS.txt"):
            return _StreamResponse(f"{FAKE_SHA_SETUP}  {latest['name']}\n".encode())
        if "api.github.com" in url:
            time.sleep(0.08)
            payload = {
                "tag_name": "v1.6.0",
                "assets": [
                    {"name": latest["name"], "browser_download_url": latest["url"]},
                    {"name": "SHA256SUMS.txt", "browser_download_url": latest["url"].rsplit("/", 1)[0] + "/SHA256SUMS.txt"},
                ],
            }
        else:
            payload = _manifest("1.5.4")
        return _StreamResponse(json.dumps(payload).encode())

    monkeypatch.setattr(updater.requests, "get", get)
    result = updater.check_for_updates(current_version="1.5.5", force_api_verify=True)
    assert result.has_update and result.latest.version == "1.6.0"
    assert result.latest.source == "github-api"
    assert len(seen) == 4 and all(daemon for _, daemon in seen)


def test_check_merges_new_versions_within_grace_period(monkeypatch):
    def fetch(url, **kwargs):
        if "raw.githubusercontent.com" in url:
            time.sleep(0.05)
            return _manifest("1.10.0")
        return _manifest("1.9.0")

    monkeypatch.setattr(updater, "_fetch_json", fetch)
    result = updater.check_for_updates(current_version="1.5.5")
    assert result.latest.version == "1.10.0"


def test_api_error_cannot_confirm_a_stale_manifest(monkeypatch):
    def fetch(url, **kwargs):
        if "api.github.com" in url:
            raise ConnectionError("unavailable")
        return _manifest("1.5.4")

    monkeypatch.setattr(updater, "_fetch_json", fetch)
    start = time.monotonic()
    result = updater.check_for_updates(current_version="1.5.5", force_api_verify=True, timeout=0.15)
    assert 0.12 <= time.monotonic() - start < 1.0
    assert not result.has_update


@pytest.mark.parametrize("declared", [True, False])
def test_metadata_limit_checks_declared_and_streamed_bytes(monkeypatch, declared):
    monkeypatch.setattr(updater, "_MAX_METADATA_BYTES", 8)
    response = _StreamResponse(b'{"x":', b'123}', **({"Content-Length": "9"} if declared else {}))
    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: response)
    with pytest.raises(RuntimeError, match="大小上限"):
        updater._fetch_json("https://api.github.com/latest")
    assert response.closed


def test_cancel_check_stops_metadata_streams(monkeypatch):
    cancel = threading.Event()
    finished = threading.Event()

    class SlowResponse(_StreamResponse):
        def iter_content(self, chunk_size):
            cancel.set()
            for _ in range(100):
                time.sleep(0.01)
                yield b" "
            pytest.fail("取消后仍读取了整个响应")

        def close(self):
            finished.set()

    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: SlowResponse())
    with pytest.raises(RuntimeError, match="已取消检查"):
        updater.check_for_updates(cancel_event=cancel)
    assert finished.wait(0.6)


def test_speed_race_deadline_applies_even_without_results(monkeypatch):
    release = threading.Event()
    workers = []

    def blocked(url, **kwargs):
        workers.append(threading.current_thread())
        release.wait(2)
        raise TimeoutError

    monkeypatch.setattr(updater, "_PROBE_WALL_TIMEOUT", 0.1)
    monkeypatch.setattr(updater, "_probe_range_support", blocked)
    urls = ["https://one.example", "https://two.example"]
    start = time.monotonic()
    try:
        entries = updater._rank_candidates_by_speed(urls)
        assert time.monotonic() - start < 0.8
        assert entries == [(url, None, "unprobed") for url in urls]
        assert len(workers) == 2 and all(worker.daemon for worker in workers)
    finally:
        release.set()


def test_probe_timeout_is_distinct_from_failed_probe(monkeypatch):
    def probe(url, **kwargs):
        if "timeout" in url:
            raise updater.requests.Timeout
        raise ConnectionError("dead")

    monkeypatch.setattr(updater, "_probe_range_support", probe)
    assert updater._rank_candidates_by_speed(["https://dead.example", "https://timeout.example"]) == [
        ("https://timeout.example", None, "unprobed"),
        ("https://dead.example", None, "failed"),
    ]


def test_failed_probes_never_retried_after_other_sources_fail(monkeypatch, tmp_path):
    asset = updater.UpdateAsset(**_manifest("1.6.0")["installer"])
    entries = [
        ("https://dead.example", None, "failed"),
        (asset.url, (False, asset.url, 0, 100.0), "ok"),
        ("https://slow.example", None, "unprobed"),
    ]
    calls = []

    def fail(url, **kwargs):
        calls.append((url, kwargs["has_more_candidates"]))
        raise RuntimeError("download failed")

    monkeypatch.setattr(updater, "_rank_candidates_by_speed", lambda *a, **kw: entries)
    monkeypatch.setattr(updater, "_probe_range_support", lambda url: (False, url, 0, 1.0))
    monkeypatch.setattr(updater, "_download_single_stream", fail)
    with pytest.raises(RuntimeError, match="download failed"):
        updater.download_update_asset(asset, version="1.6.0", dest_dir=tmp_path)
    assert calls == [(asset.url, True), ("https://slow.example", False)]


@pytest.mark.parametrize("official_position", ["first", "last", "failed"])
def test_mixed_hash_failure_retries_official_alone(monkeypatch, tmp_path, official_position):
    asset = updater.UpdateAsset(**_manifest("1.6.0")["installer"])
    total = updater._PARALLEL_MIN_BYTES
    urls = ["https://a.example", "https://b.example"]
    urls.insert(0 if official_position == "first" else 2, asset.url)
    entries = [(u, (True, u, total, 100.0), "ok") for u in urls]
    if official_position == "failed":
        entries[-1] = (asset.url, None, "failed")
    calls = []

    def mixed(sources, *, tried_urls_out, part_path, **kwargs):
        tried_urls_out.update(u for u, _ in sources)
        assert len(tried_urls_out) >= 2
        part_path.write_bytes(b"MZbad")
        return total, FAKE_SHA_PATCH

    def direct(url, *, part_path, has_more_candidates, **kwargs):
        calls.append((url, has_more_candidates))
        part_path.write_bytes(b"MZgood")
        return 6, FAKE_SHA_SETUP

    monkeypatch.setattr(updater, "_rank_candidates_by_speed", lambda *a, **kw: entries)
    monkeypatch.setattr(updater, "_download_parallel_chunks", mixed)
    monkeypatch.setattr(updater, "_download_single_stream", direct)
    out = updater.download_update_asset(asset, version="1.6.0", dest_dir=tmp_path)
    assert out.read_bytes() == b"MZgood"
    assert calls == [(asset.url, False)]
    assert not list(out.parent.glob("*.part"))


def _chunks(tmp_path, urls, **kw):
    return updater._download_parallel_chunks(
        [(url, url) for url in urls],
        total=6,
        part_path=tmp_path / "chunks.part",
        has_unprobed_fallbacks=True,
        progress_cb=None,
        cancel_event=None,
        workers=1,
        **kw,
    )


def _single(tmp_path, url):
    return updater._download_single_stream(
        url, expected_size=6, part_path=tmp_path / "single.part",
        source_label="test", has_more_candidates=True, progress_cb=None, cancel_event=None,
    )


def _session_with(get):
    return SimpleNamespace(get=get, close=lambda: None)


@pytest.mark.parametrize("exhaust_switches", [False, True])
def test_chunk_switches_do_not_consume_network_retries(monkeypatch, tmp_path, exhaust_switches):
    urls = [f"https://node{i}.example/file" for i in range(6)]
    ticks = iter(range(0, 200, 10))
    monkeypatch.setattr(updater, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        assert kwargs["headers"]["Range"] == "bytes=0-5"
        assert kwargs["allow_redirects"] is False
        if len(calls) in (2, 4):
            raise ConnectionError("interrupted")
        # 三次低速切线和两次网络失败后，最后一条线路一次写满，不能因低速而丢弃。
        chunks = [b"MZgood"] if url == urls[-1] else [b"MZ", b"slow"]
        return _StreamResponse(*chunks, status=206, **{"Content-Range": "bytes 0-5/6"})

    monkeypatch.setattr(updater.requests, "Session", lambda: _session_with(get))
    if exhaust_switches:
        monkeypatch.setattr(updater, "_MAX_CHUNK_SWITCHES", 2)
        with pytest.raises(RuntimeError, match="切换线路次数过多"):
            _chunks(tmp_path, urls)
        assert calls == urls[:5]
    else:
        assert _chunks(tmp_path, urls) == (6, hashlib.sha256(b"MZgood").hexdigest())
        assert calls == urls
        assert (tmp_path / "chunks.part").read_bytes() == b"MZgood"


def test_preallocated_file_does_not_prove_chunks_completed(monkeypatch, tmp_path):
    # 模拟队列异常提前耗尽，预分配文件大小正确也必须先拒绝。
    def missing_chunk(self):
        raise updater.queue.Empty

    monkeypatch.setattr(updater.queue.Queue, "get_nowait", missing_chunk)
    with pytest.raises(RuntimeError, match="分片未全部完成"):
        _chunks(tmp_path, ["https://one.example"])


def test_last_slow_block_finishes_without_switching(monkeypatch, tmp_path):
    ticks = iter([0.0, 10.0])
    monkeypatch.setattr(updater, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: _StreamResponse(b"MZgood"))
    assert _single(tmp_path, "https://one.example") == (6, hashlib.sha256(b"MZgood").hexdigest())


@pytest.mark.parametrize("location", [
    "http://cdn.example/file", "https://LOCALHOST./", "//127.0.0.1/file",
    "https://10.1.2.3", "https://169.254.169.254/", "https://[::1]/",
    "https://[::ffff:192.168.1.1]/", "https://[fe80::1]/", "https://127.1/",
])
def test_all_download_paths_block_unsafe_redirect_before_get(monkeypatch, tmp_path, location):
    root = "https://mirror.example/download"
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        assert kwargs["allow_redirects"] is False
        return _StreamResponse(status=302, Location=location)

    monkeypatch.setattr(updater.requests, "get", get)
    monkeypatch.setattr(updater.requests, "Session", lambda: _session_with(get))
    with pytest.raises(RuntimeError, match="HTTPS|localhost|IP"):
        updater._probe_range_support(root)
    with pytest.raises(RuntimeError, match="HTTPS|localhost|IP"):
        _single(tmp_path, root)
    with pytest.raises(RuntimeError, match="HTTPS|localhost|IP"):
        _chunks(tmp_path, [root])
    assert calls and set(calls) == {root}


@pytest.mark.parametrize("redirects", [8, 9])
def test_download_redirect_limit_and_relative_location(monkeypatch, redirects):
    responses = []

    def get(url, **kwargs):
        assert url == f"https://cdn.example/{len(responses)}"
        assert kwargs["headers"]["Range"] == "bytes=0-5"
        if len(responses) < redirects:
            resp = _StreamResponse(status=307, Location=f"/{len(responses) + 1}")
        else:
            resp = _StreamResponse(b"MZgood", status=206, **{"Content-Range": "bytes 0-5/6"})
            resp.url = url
        responses.append(resp)
        return resp

    monkeypatch.setattr(updater.requests, "get", get)
    if redirects == 8:
        info = updater._probe_range_support("https://cdn.example/0", probe_bytes=6)
        assert info[:3] == (True, "https://cdn.example/8", 6)
    else:
        with pytest.raises(RuntimeError, match="重定向次数过多"):
            updater._probe_range_support("https://cdn.example/0", probe_bytes=6)
    assert len(responses) == 9 and all(resp.closed for resp in responses)


def test_launch_passes_worker_pid_via_json(monkeypatch, tmp_path):
    monkeypatch.setattr(updater, "can_auto_install", lambda: True)
    monkeypatch.setattr(updater, "get_default_data_dir", lambda: tmp_path)
    monkeypatch.setattr(updater, "get_app_root_dir", lambda: tmp_path)
    monkeypatch.setattr(updater.subprocess, "Popen", lambda *a, **kw: None)
    installer = tmp_path / "sample.exe"
    installer.write_bytes(b"MZ")
    script = updater.launch_installer_after_exit(installer, expected_sha256=FAKE_SHA_SETUP, worker_pid=54321)
    params = json.loads(script.with_suffix(".json").read_text(encoding="utf-8"))
    assert params["workerPid"] == 54321
    assert "54321" not in script.read_text(encoding="utf-8-sig")


@pytest.fixture
def built_dist(monkeypatch, tmp_path):
    """所有构建输入都位于测试目录，避免读取开发机缓存或生成真实安装包。"""
    import site

    root = tmp_path / "project"
    dist = root / "dist"
    src = root / "src"
    for folder in (dist / "_internal", src, root / "assets" / "default_glossaries", root / "zotero-plugin"):
        folder.mkdir(parents=True)
    monkeypatch.setattr(build_release, "ROOT_DIR", root)
    monkeypatch.setattr(build_release, "SRC_DIR", src)
    monkeypatch.setattr(build_release, "APP_DIST_DIR", dist)
    monkeypatch.setattr(site, "getsitepackages", lambda: [])
    (dist / f"{build_release.APP_NAME}.exe").write_bytes(b"MZ")
    (dist / "pbt_worker.exe").write_bytes(b"MZ")
    (root / "zotero-plugin" / "paper-translator-zotero7.xpi").write_bytes(b"PK")
    (root / "assets" / "default_glossaries" / build_release.STARTER_GLOSSARY_NAME).write_bytes(b"official")
    for module in build_release.APP_CODE_MODULES:
        (src / f"{module}.py").write_bytes(f"# {module}\n".encode())
    build_release.copy_runtime_resources()
    return dist


def test_build_records_and_checks_all_modules(built_dist, tmp_path):
    internal = built_dist / "_internal"
    recorded = json.loads((internal / "build_meta.json").read_text(encoding="utf-8"))
    assert recorded == {
        "version": cfg_mod.APP_VERSION,
        "runtime_revision": cfg_mod.RUNTIME_REVISION,
        "module_hashes": {
            name: hashlib.sha256(f"# {name}\n".encode()).hexdigest() for name in build_release.APP_CODE_MODULES
        },
    }
    assert (internal / "runtime_meta.ini").read_text(encoding="ascii").splitlines() == [
        "[Runtime]", f"RuntimeRevision={cfg_mod.RUNTIME_REVISION}", f"AppVersion={cfg_mod.APP_VERSION}",
    ]
    assert (built_dist / "data" / "glossaries" / build_release.STARTER_GLOSSARY_NAME).read_bytes() == b"official"
    build_release.verify_reusable_dist(built_dist)
    (internal / "app_code" / "updater.py").unlink()
    with pytest.raises(FileNotFoundError, match="updater.py"):
        build_release.stage_clean_dist(built_dist, tmp_path / "stage")


@pytest.mark.parametrize("change", [
    "missing", "bad_json", "version", "runtime_revision", "module_hashes", "source", "dist", "ini",
])
def test_skip_pyinstaller_refuses_stale_artifacts(built_dist, monkeypatch, change):
    internal = built_dist / "_internal"
    meta = internal / "build_meta.json"
    if change == "missing":
        meta.unlink()
    elif change == "bad_json":
        meta.write_bytes(b"{")
    elif change == "source":
        (build_release.SRC_DIR / "history.py").write_bytes(b"# newer")
    elif change == "dist":
        (internal / "app_code" / "updater.py").write_bytes(b"# tampered")
    elif change == "ini":
        (internal / "runtime_meta.ini").write_bytes(b"[Runtime]\n")
    else:
        recorded = json.loads(meta.read_text(encoding="utf-8"))
        recorded[change] = {"runtime_revision": -1, "version": "0.0.1", "module_hashes": {}}[change]
        meta.write_text(json.dumps(recorded), encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["build_release.py", "--skip-pyinstaller", "--portable-zip"])
    monkeypatch.setattr(build_release, "verify_version_consistency", lambda version: None)
    with pytest.raises(RuntimeError, match="--skip-pyinstaller"):
        build_release.main()


def test_release_uses_staging_and_runtime_define_for_both_packages(built_dist, tmp_path, monkeypatch):
    out = tmp_path / "release"
    scripts = []

    def compile_script(command, **kwargs):
        scripts.append(Path(command[-1]).name)
        assert f"/DMyRuntimeRevision={cfg_mod.RUNTIME_REVISION}" in command
        stage = Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("/DSourceDistDir=")))
        assert stage != built_dist
        assert (stage / "_internal" / "runtime_meta.ini").is_file()
        suffix = "Update" if scripts[-1].endswith("_patch.iss") else "Setup"
        (out / f"PaperTranslator-v{cfg_mod.APP_VERSION}-{suffix}.exe").write_bytes(b"MZ")

    monkeypatch.setattr(sys, "argv", ["build_release.py", "--skip-pyinstaller", "--notes", "test"])
    monkeypatch.setattr(build_release, "RELEASE_OUT_DIR", out)
    monkeypatch.setattr(build_release, "verify_version_consistency", lambda version: None)
    monkeypatch.setattr(build_release, "find_iscc", lambda: tmp_path / "ISCC.exe")
    monkeypatch.setattr(build_release.subprocess, "run", compile_script)
    assert build_release.main() == 0
    assert scripts == ["paper_translator.iss", "paper_translator_patch.iss"]


def test_installers_and_release_workflow_guards():
    full = (ROOT_DIR / "installer" / "paper_translator.iss").read_text(encoding="utf-8")
    patch = (ROOT_DIR / "installer" / "paper_translator_patch.iss").read_text(encoding="utf-8")
    for script in (full, patch):
        assert "#ifndef SourceDistDir\n  #error" in script
        assert "Compression=lzma2/normal" in script and "SolidCompression=no" in script
    for item in (r"data\history.db*", r"data\*.corrupt*", r"data\*.log", r"data\engine_home\*", r"data\engine_home"):
        assert item in full.split('Excludes: "', 1)[1].split('"', 1)[0].split(",")
    assert "UnusedSibling(" in full
    assert "if not RenameFile(TargetInternalDir, BackupDir) then\n        StopInstall(" in full
    assert "procedure DeinitializeSetup" in full and "RenameFile(BackedUpInternalDir, TargetInternalDir)" in full
    assert "InstallSucceeded := RuntimeComplete" in full and "GetCustomSetupExitCode" in full
    assert "FindFirst(ModuleMask" in full and "FindNext(ModuleHandle)" in full
    assert full.index("if not InstallSucceeded") < full.index("DelTree(BackedUpInternalDir")
    assert r'Source: "{#SourceDistDir}\_internal\runtime_meta.ini"' in patch
    assert patch.index("not FileExists(AppCodeConfig)") < patch.index("if not FileExists(MetadataFile) then")
    assert "InstalledRevision <> '{#MyRuntimeRevision}'" in patch
    assert "ComparePackedVersion(CurrentVersion, PatchVersion) > 0" in patch
    workflow = (ROOT_DIR / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "pytest tests/ -v --tb=short" in workflow and "pytest tests/ -k" not in workflow
    assert "v1.5.4+" in workflow and "v1.5.3 及更早" in workflow
