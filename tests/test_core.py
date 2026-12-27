"""核心模块单元测试：配置、术语表、命令拼装、Zotero/Mendeley 扫描、HTTP 桥接与 XPI 打包。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from bridge_server import BridgeJobStore, LocalBridgeServer
from config import (
    ApiProfile,
    AppConfig,
    detect_mendeley_dirs_with_reason,
    detect_zotero_data_dir_with_reason,
    fetch_openai_models,
    load_config,
    save_config,
)
from glossary import GlossaryItem, load_glossary_csv, save_glossary_csv
from library_scanner import scan_mendeley_directory, scan_zotero_library
from runner import (
    build_pdf2zh_command,
    detect_new_outputs,
    format_engine_log_line,
    parse_worker_event_line,
    redact_command_for_log,
    resolve_python_console_executable,
    snapshot_pdf_mtimes,
    translate_stage_name,
)


def test_config_roundtrip_and_output_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_path = tmp_path / "config.json"
    monkeypatch.setenv("TEST_DEMO_KEY", "sk-env-12345")

    cfg = AppConfig(
        active_profile_id="p1",
        profiles=[
            ApiProfile(
                id="p1",
                name="测试方案",
                base_url="https://api.example.com/v1",
                model="deepseek-chat",
                api_key="",
                api_key_env="TEST_DEMO_KEY",
                qps=6,
            )
        ],
        pages="1-2",
        use_mendeley_watch_dir=True,
        mendeley_watch_dir=str(tmp_path / "mendeley_watch"),
    )
    save_config(cfg, cfg_path)
    loaded = load_config(cfg_path)

    assert loaded.active_profile().model == "deepseek-chat"
    assert loaded.active_profile().resolved_api_key() == "sk-env-12345"
    assert loaded.pages == "1-2"
    assert loaded.effective_output_dir(tmp_path / "paper.pdf") == tmp_path / "mendeley_watch"

    loaded.use_mendeley_watch_dir = False
    loaded.output_dir = ""
    assert loaded.effective_output_dir(tmp_path / "paper.pdf") == tmp_path
    # Mendeley Reference Manager 内部缓存目录自动重定向到双语导出目录
    mrm_pdf = tmp_path / "Mendeley Reference Manager" / "userfiles" / "demo.pdf"
    assert loaded.effective_output_dir(mrm_pdf) == tmp_path / "mendeley_watch"


def test_glossary_csv_roundtrip_and_dedup(tmp_path: Path) -> None:
    csv_path = tmp_path / "ignition.csv"
    save_glossary_csv(
        csv_path,
        [
            GlossaryItem("spark advance", "点火提前角", "zh"),
            GlossaryItem("Spark Advance", "重复项应忽略", "zh"),
            GlossaryItem("knock", "爆震", "zh"),
            GlossaryItem("   ", "空项忽略", "zh"),
        ],
    )
    raw_lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert raw_lines[0] == "source,target,tgt_lng"

    loaded = load_glossary_csv(csv_path)
    assert len(loaded) == 2
    assert loaded[0].source == "spark advance"
    assert loaded[0].target == "点火提前角"
    assert loaded[1].source == "knock"


def test_build_pdf2zh_command_and_redaction(tmp_path: Path) -> None:
    pdf_file = tmp_path / "demo.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")
    glossary_file = tmp_path / "terms.csv"
    save_glossary_csv(glossary_file, [GlossaryItem("EGR", "废气再循环", "zh")])

    cfg = AppConfig(
        active_profile_id="deepseek",
        profiles=[
            ApiProfile(
                id="deepseek",
                name="DeepSeek",
                base_url="https://api.deepseek.com/v1",
                model="deepseek-chat",
                api_key="sk-secret-value-999",
                qps=5,
            )
        ],
        pages="1-3",
        keep_dual=True,
        keep_mono=False,
        dual_mode="alternating",
        selected_glossaries=[str(glossary_file)],
        custom_prompt="请保持专业工程术语一致",
    )

    cmd = build_pdf2zh_command(pdf_file, tmp_path / "out", cfg, executable="pdf2zh_next")
    assert cmd[0] == "pdf2zh_next"
    assert "--openai" in cmd
    assert "--openai-model" in cmd and "deepseek-chat" in cmd
    assert "--openai-base-url" in cmd and "https://api.deepseek.com/v1" in cmd
    assert "--pages" in cmd and "1-3" in cmd
    assert "--no-mono" in cmd
    assert "--no-dual" not in cmd
    assert "--use-alternating-pages-dual" in cmd
    assert "--no-auto-extract-glossary" in cmd
    assert "--split-short-lines" in cmd
    assert "--disable-rich-text-translate" in cmd
    assert "--glossaries" not in cmd
    assert cmd[cmd.index("--glossary") + 1] == str(glossary_file)
    assert "--custom-system-prompt" in cmd

    redacted = redact_command_for_log(cmd)
    assert "sk-secret-value-999" not in redacted
    assert "--openai-api-key ***" in redacted

    # 验证免 Key Google 免费方案命令拼装（无需 API Key 且自动禁用大模型术语提取）
    g_cfg = AppConfig(active_profile_id="google_free")
    g_cmd = build_pdf2zh_command(pdf_file, tmp_path / "out", g_cfg, executable="pbt_worker")
    assert "--google" in g_cmd
    assert "--openai" not in g_cmd
    assert "--no-auto-extract-glossary" in g_cmd
    # 验证默认顺序与统一命名：Google 免 Key -> DeepSeek -> Claude -> Gemini 双方案 -> OpenAI -> 国内主流 -> 自定义
    ids = [p.id for p in g_cfg.profiles]
    assert ids[0] == "google_free" and g_cfg.profiles[0].qps == 2
    assert ids[1] == "deepseek" and g_cfg.profiles[1].qps == 15
    assert ids.index("claude") < ids.index("gemini_free") < ids.index("gemini_paid") < ids.index("openai")
    by_id = {p.id: p for p in g_cfg.profiles}
    assert by_id["gemini_free"].name == "Google Gemini（免费低速版）" and by_id["gemini_free"].qps == 1
    assert by_id["gemini_paid"].name == "Google Gemini（付费高速版）" and by_id["gemini_paid"].qps == 15
    assert by_id["zhipu_free"].name == "智谱 AI · BigModel（含免费模型）"
    assert by_id["siliconflow"].name == "硅基流动 · SiliconFlow（含免费模型）"

    # 验证旧版 v1.2 / 早期 v1.3 配置加载时，内置方案自动按最新顺序排列并保留用户自建方案与 Key
    legacy_cfg = AppConfig.from_dict(
        {
            "active_profile_id": "deepseek",
            "profiles": [
                {"id": "deepseek", "name": "DeepSeek（推荐，性价比高）", "base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat", "api_key": "sk-keep", "qps": 15},
                {"id": "gemini_free", "name": "Google Gemini（免费层，平滑限速防 429）", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "model": "gemini-3.5-flash-lite", "api_key": "sk-gem", "qps": 1},
                {"id": "custom_user1", "name": "我的自建接口", "base_url": "https://my.proxy/v1", "model": "m1", "api_key": "sk-u1", "qps": 5},
                {"id": "openai", "name": "OpenAI 官方 / 中转站", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini", "qps": 15},
                {"id": "zhipu_free", "name": "智谱 AI · glm-4-flash（免费）", "base_url": "https://open.bigmodel.cn/api/paas/v4", "model": "glm-4-flash", "qps": 6},
                {"id": "google_free", "name": "Google 免费翻译（免 Key，开箱即用）", "base_url": "", "model": "google-free", "qps": 4, "engine_type": "google"},
            ],
        }
    )
    legacy_ids = [p.id for p in legacy_cfg.profiles]
    assert legacy_ids[0] == "google_free"
    assert legacy_ids[1] == "deepseek"
    assert legacy_ids[-1] == "custom_user1"
    assert {"claude", "kimi", "volcengine", "hunyuan", "openrouter"}.issubset(set(legacy_ids))
    legacy_map = {p.id: p for p in legacy_cfg.profiles}
    assert legacy_map["deepseek"].api_key == "sk-keep"
    assert legacy_map["gemini_free"].api_key == "sk-gem"
    assert legacy_map["gemini_free"].name == "Google Gemini（免费低速版）"
    assert legacy_map["zhipu_free"].name == "智谱 AI · BigModel（含免费模型）"
    assert legacy_map["google_free"].qps == 2


def test_detect_new_outputs(tmp_path: Path) -> None:
    src = tmp_path / "sample.pdf"
    src.write_bytes(b"%PDF-1.4")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    before = snapshot_pdf_mtimes(out_dir)
    dual = out_dir / "sample.no_watermark.zh.dual.pdf"
    mono = out_dir / "sample.no_watermark.zh.mono.pdf"
    dual.write_bytes(b"%PDF-1.4 dual")
    mono.write_bytes(b"%PDF-1.4 mono")

    found_dual, found_mono = detect_new_outputs(src, out_dir, before)
    assert found_dual == dual
    assert found_mono == mono


def test_scan_zotero_and_mendeley(tmp_path: Path) -> None:
    # 构造最小化 Zotero SQLite 库
    z_dir = tmp_path / "Zotero"
    att_dir = z_dir / "storage" / "ABCD1234"
    att_dir.mkdir(parents=True)
    pdf1 = att_dir / "transient_ignition.pdf"
    pdf1.write_bytes(b"%PDF-1.4")
    # 模拟已翻译结果，应被过滤
    (att_dir / "transient_ignition.zh.dual.pdf").write_bytes(b"%PDF-1.4")

    db_path = z_dir / "zotero.sqlite"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, collectionName TEXT);
        CREATE TABLE deletedCollections (collectionID INTEGER);
        CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER);
        CREATE TABLE items (itemID INTEGER PRIMARY KEY, key TEXT);
        CREATE TABLE deletedItems (itemID INTEGER);
        CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
        CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
        CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
        CREATE TABLE itemAttachments (
            itemID INTEGER PRIMARY KEY,
            parentItemID INTEGER,
            contentType TEXT,
            path TEXT
        );

        INSERT INTO collections VALUES (1, '瞬态点火');
        INSERT INTO items VALUES (10, 'PARENT01'), (11, 'ABCD1234'), (12, 'ABCD1234');
        INSERT INTO collectionItems VALUES (1, 10);
        INSERT INTO fields VALUES (1, 'title');
        INSERT INTO itemDataValues VALUES (100, 'Transient Ignition Control Study');
        INSERT INTO itemData VALUES (10, 1, 100);
        INSERT INTO itemAttachments VALUES
            (11, 10, 'application/pdf', 'storage:transient_ignition.pdf'),
            (12, 10, 'application/pdf', 'storage:transient_ignition.zh.dual.pdf');
        """
    )
    conn.commit()
    conn.close()

    collections, z_papers = scan_zotero_library(z_dir)
    assert collections == ["瞬态点火"]
    assert len(z_papers) == 1
    assert z_papers[0].title == "Transient Ignition Control Study"
    assert z_papers[0].collection == "瞬态点火"
    assert z_papers[0].collections == ("瞬态点火",)
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("INSERT INTO collections VALUES (2, '燃烧 / 点火')")
        conn.execute("INSERT INTO collectionItems VALUES (2, 10)")
    _, grouped = scan_zotero_library(z_dir)
    assert set(grouped[0].collections) == {"瞬态点火", "燃烧 / 点火"}
    assert "点火" not in grouped[0].collections

    # 构造 Mendeley 目录（包含普通文件名和 Mendeley Reference Manager 的 UUID 文件名）
    import fitz

    m_dir = tmp_path / "Mendeley"
    (m_dir / "Combustion").mkdir(parents=True)
    (m_dir / "Combustion" / "paper_a.pdf").write_bytes(b"%PDF-1.4")
    (m_dir / "Combustion" / "paper_a-dual.pdf").write_bytes(b"%PDF-1.4")

    uuid_pdf = m_dir / "userfiles" / "329b93db-ea4d-7ecd-2a7f-eee165ef210f.pdf"
    uuid_pdf.parent.mkdir(parents=True)
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Transient Ignition of Hydrogen ICE", fontsize=18)
    doc.set_metadata({"title": "Transient Ignition of Hydrogen Internal Combustion Engine"})
    doc.save(uuid_pdf)
    doc.close()

    m_papers = scan_mendeley_directory(m_dir)
    assert len(m_papers) == 2
    assert all(p.collections == (p.collection,) for p in m_papers)
    titles = {p.title for p in m_papers}
    assert "paper_a" in titles
    assert "Transient Ignition of Hydrogen Internal Combustion Engine" in titles


def test_local_bridge_server_lifecycle(tmp_path: Path) -> None:
    pdf_file = tmp_path / "bridge_test.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    store = BridgeJobStore()
    received = []
    server = LocalBridgeServer(port=0, store=store, on_new_job=received.append)
    server.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        base = f"http://127.0.0.1:{server.port}"
        with opener.open(f"{base}/api/health", timeout=5) as resp:
            health = json.loads(resp.read().decode("utf-8"))
        assert health["ok"] is True

        req = urllib.request.Request(
            f"{base}/api/jobs",
            data=json.dumps({"pdf_path": str(pdf_file), "title": "Bridge Paper"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(req, timeout=5) as resp:
            created = json.loads(resp.read().decode("utf-8"))
        assert created["ok"] is True
        job_id = created["job_id"]
        assert re.fullmatch(r"[0-9a-f]{32}", job_id)
        assert len(received) == 1

        store.update(job_id, status="done", dual_pdf=str(tmp_path / "bridge_test.zh.dual.pdf"))
        with opener.open(f"{base}/api/jobs/{job_id}", timeout=5) as resp:
            detail = json.loads(resp.read().decode("utf-8"))
        assert detail["status"] == "done"
        assert detail["dual_pdf"].endswith("bridge_test.zh.dual.pdf")
    finally:
        server.stop()


def test_bridge_rejects_browser_rebinding_and_enumeration(tmp_path):
    pdf = tmp_path / "local.pdf"
    pdf.touch()
    store = BridgeJobStore()
    server = LocalBridgeServer(0, store)
    server.start()

    def request(method, route, headers):
        with closing(HTTPConnection("127.0.0.1", server.port, timeout=3)) as client:
            body = json.dumps({"pdf_path": str(pdf)}) if method == "POST" else None
            client.request(method, route, body, headers)
            with client.getresponse() as response:
                response.read()
                return response.status

    try:
        for name in ("Origin", "Sec-Fetch-Site", "Sec-Fetch-Mode"):
            assert request("GET", "/api/health", {name: ""}) == 403
            assert request("POST", "/api/jobs", {name: "null", "Content-Type": "application/json"}) == 403
        assert request("OPTIONS", "/api/jobs", {"Origin": "null"}) == 403
        for host in ("localhost.example", "127.0.0.1@evil.test", "127.0.0.2", "[::1]:65536", "localhost:bad"):
            assert request("GET", "/api/health", {"Host": host}) == 403
        for host in ("localhost", "LOCALHOST:80", "127.0.0.1:18890", "[::1]", "[::1]:8888"):
            assert request("GET", "/api/health", {"Host": host}) == 200
        for headers in ({}, {"Content-Type": "text/plain"}, {"Content-Type": "application/jsonp"}):
            assert request("POST", "/api/jobs", headers) == 415
        assert store.active_count() == 0
        headers = {"Content-Type": "Application/JSON; charset=UTF-8"}
        assert request("POST", "/api/jobs", headers) == 202
        assert request("GET", "/api/jobs?limit=10", {}) == 404
        for _ in range(199):
            store.create(str(pdf), "")
        assert request("POST", "/api/jobs", headers) == 429
    finally:
        server.stop()


def test_bridge_capacity_atomic_and_history_bounded():
    store = BridgeJobStore()
    with ThreadPoolExecutor(max_workers=16) as pool:
        jobs = list(pool.map(lambda i: store.create_if_capacity(f"{i}.pdf", "", max_active=5), range(100)))
    active = [job.job_id for job in jobs if job]
    assert len(active) == store.active_count() == 5
    store.update(active[0], status="running")
    finished = []
    for i in range(505):
        job = store.create(f"{i}.pdf", "")
        store.update(job.job_id, status=("done", "failed", "cancelled")[i % 3])
        finished.append(job.job_id)
    assert all(store.get(jid) for jid in active)
    assert store.get(finished[4]) is None and store.get(finished[5])
    assert len(store.list_recent(1000)) == 505


def test_attachment_paths_and_sqlite_snapshot(tmp_path):
    from library_scanner import _copy_sqlite_snapshot, _resolve_attachment

    root = tmp_path / "storage"
    key = "ABCD1234"
    (root / key).mkdir(parents=True)
    target = root / key / "inside.PDF"
    target.touch()
    (root / "outside.pdf").touch()
    (root / key / "fake.txt").touch()
    assert _resolve_attachment(root, key, "storage:inside.PDF") == target
    assert _resolve_attachment(root, key, str(target)) == target
    for bad in ("../storage/ABCD1234", "BAD", "..", "ABCD1234/", ""):
        assert _resolve_attachment(root, bad, "storage:inside.PDF") is None
    for name in ("../outside.pdf", r"..\outside.pdf", r"\\server\share\a.pdf", "//host/share/a.pdf",
                 str(root / "outside.pdf"), "fake.txt"):
        assert _resolve_attachment(root, key, "storage:" + name) is None
    for name in (r"\\server\share\a.pdf", "//host/share/a.pdf", str(root / key / "fake.txt")):
        assert _resolve_attachment(root, key, name) is None

    database = tmp_path / "live #1.sqlite"
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE entries(n)")
        writer.execute("INSERT INTO entries VALUES(1)")
        writer.commit()
        writer.execute("INSERT INTO entries VALUES(2)")
        snapshot = _copy_sqlite_snapshot(database, root)
        writer.commit()
        assert not (root / (database.name + "-wal")).exists()
        with closing(sqlite3.connect(snapshot)) as reader:
            assert reader.execute("SELECT n FROM entries").fetchall() == [(1,)]
            assert reader.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_zotero_xpi_package_contents() -> None:
    plugin_dir = Path(__file__).resolve().parent.parent / "zotero-plugin"
    xpi_path = plugin_dir / "paper-translator-zotero7.xpi"
    assert xpi_path.is_file(), "请先运行 zotero-plugin/build_xpi.py 生成插件包"
    with zipfile.ZipFile(xpi_path, "r") as zf:
        names = set(zf.namelist())
        assert {"manifest.json", "bootstrap.js"}.issubset(names)
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        assert manifest["applications"]["zotero"]["strict_min_version"] == "6.999"
        assert manifest["applications"]["zotero"]["strict_max_version"] == "10.*"
        assert manifest["applications"]["zotero"]["update_url"].startswith("https://")


def test_detect_zotero_prefs_js_custom_dir(tmp_path: Path) -> None:
    roaming = tmp_path / "Roaming"
    profile_dir = roaming / "Zotero" / "Zotero" / "Profiles" / "abc123.default"
    profile_dir.mkdir(parents=True)
    custom_data = tmp_path / "CustomZoteroLib"
    custom_data.mkdir()
    (custom_data / "zotero.sqlite").write_bytes(b"SQLite format 3\x00")

    (roaming / "Zotero" / "Zotero" / "profiles.ini").write_text(
        "[Profile0]\nName=default\nIsRelative=1\nPath=Profiles/abc123.default\n",
        encoding="utf-8",
    )
    escaped = str(custom_data).replace("\\", "\\\\")
    (profile_dir / "prefs.js").write_text(
        f'user_pref("extensions.zotero.useDataDir", true);\n'
        f'user_pref("extensions.zotero.dataDir", "{escaped}");\n',
        encoding="utf-8",
    )

    detected, reason = detect_zotero_data_dir_with_reason(
        roaming_app=roaming, home_dir=tmp_path / "EmptyHome"
    )
    assert Path(detected) == custom_data
    assert "prefs.js" in reason


def test_detect_mendeley_dirs_from_local_and_config(tmp_path: Path) -> None:
    local_app = tmp_path / "Local"
    roaming_app = tmp_path / "Roaming"
    dl_dir = local_app / "Mendeley Ltd" / "Mendeley Desktop" / "Downloaded"
    dl_dir.mkdir(parents=True)
    watch_dir = tmp_path / "MendeleyWatch"
    watch_dir.mkdir()
    mrm_dir = roaming_app / "Mendeley Reference Manager"
    mrm_dir.mkdir(parents=True)
    (mrm_dir / "config.json").write_text(
        json.dumps({"watchedFolders": [str(watch_dir)]}),
        encoding="utf-8",
    )

    src, watch, _ = detect_mendeley_dirs_with_reason(
        local_app=local_app, roaming_app=roaming_app, home_dir=tmp_path / "Home"
    )
    assert Path(src) == dl_dir
    assert Path(watch) == watch_dir


def test_fetch_openai_models_from_mock_server() -> None:
    class MockModelsHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A003
            return

        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps(
                    {"data": [{"id": "deepseek-reasoner"}, {"id": "deepseek-chat"}]}
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    httpd = HTTPServer(("127.0.0.1", 0), MockModelsHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        prof = ApiProfile(
            id="mock",
            name="Mock",
            base_url=f"http://127.0.0.1:{port}/v1",
            model="",
            api_key="sk-test",
        )
        ok, models, _ = fetch_openai_models(prof, timeout=5.0)
        assert ok is True
        assert models == ["deepseek-chat", "deepseek-reasoner"]
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_gui_interactive_columns_icon_and_retry(tmp_path: Path) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    from PySide6.QtWidgets import QApplication, QHeaderView

    from main_window import MainWindow, apply_light_theme

    app = QApplication.instance() or QApplication([])
    apply_light_theme(app)
    assert app.palette().color(app.palette().ColorRole.Window).name().lower() == "#f6f8fa"
    assert app.palette().color(app.palette().ColorRole.WindowText).name().lower() == "#1f2328"
    win = MainWindow()
    try:
        # 1. 软件图标已加载，窗口标题简洁带版本号无括号
        from config import APP_VERSION

        assert not win.windowIcon().isNull()
        assert win.windowTitle() == f"科研论文双语翻译工具 v{APP_VERSION}"
        assert "7–10" in win.chk_bridge.text()
        assert win.glossary_table.horizontalHeaderItem(0).text() == "英文原词"
        assert win.glossary_table.horizontalHeaderItem(1).text() == "标准译名"
        assert win.glossary_table.horizontalHeaderItem(2).text() == "目标语言"
        if win.glossary_table.rowCount() > 0:
            from PySide6.QtWidgets import QComboBox

            lang_widget = win.glossary_table.cellWidget(0, 2)
            assert isinstance(lang_widget, QComboBox)
            assert lang_widget.currentText() == "简体中文"
        # 2. 所有表格列均为可拖拽调宽模式
        for table in (win.queue_table, win.zotero_table, win.mendeley_table, win.glossary_table):
            assert table.horizontalHeader().sectionResizeMode(0) == QHeaderView.ResizeMode.Interactive
        # 3. 模型名为可编辑下拉框，语言下拉框显示中文并映射到标准语言码
        assert win.combo_prof_model.isEditable()
        assert win.combo_lang_in.currentText() == "英语"
        assert win.combo_lang_in.currentData() == "en"
        assert win.combo_lang_out.currentText() == "简体中文"
        assert win.combo_lang_out.currentData() == "zh"
        assert not win.chk_show_raw_log.isChecked()
        # 4. 失败任务可重置、双击按列区分原文与译文、支持清空列表
        sample_pdf = tmp_path / "retry_demo.pdf"
        sample_pdf.write_bytes(b"%PDF-1.4")
        dual_pdf = tmp_path / "retry_demo.zh.dual.pdf"
        dual_pdf.write_bytes(b"%PDF-1.4")
        assert win._enqueue_pdf(sample_pdf, source="测试")
        task = win.tasks[-1]
        task.dual_pdf = dual_pdf
        assert win._resolve_double_click_target(task, 1) == sample_pdf.resolve()
        assert win._resolve_double_click_target(task, 4) == sample_pdf.resolve()
        assert win._resolve_double_click_target(task, 3) == dual_pdf
        task.status = "失败"
        task.error = "缺少 API Key"
        reset_cnt = win._reset_retryable_tasks(selected_only=False)
        assert reset_cnt == 1
        assert win.tasks[-1].status == "等待中"
        assert win.tasks[-1].error == ""
        win._on_clear_all_tasks()
        assert len(win.tasks) == 0
        # 5. 验证手动添加显示"本地文件"，拖入显示"拖拽"
        win._enqueue_dropped_paths([str(sample_pdf)], file_source="本地文件")
        assert win.tasks[-1].source == "本地文件"
        win._on_clear_all_tasks()
        win._enqueue_dropped_paths([str(sample_pdf)])
        assert win.tasks[-1].source == "拖拽"
        win._on_clear_all_tasks()
        # 6. 验证 Zotero 与 Mendeley 列表双击打开原版 PDF
        from library_scanner import LibraryPaper
        import main_window as mw_mod

        opened_paths: list[Path] = []
        orig_open = mw_mod.open_path_in_os
        mw_mod.open_path_in_os = lambda p: opened_paths.append(Path(p))
        try:
            win.zotero_papers = [LibraryPaper(source="zotero", title="Zotero Demo", pdf_path=sample_pdf, collection="默认", size_mb=0.1)]
            win._render_zotero_table()
            win._on_library_table_double_clicked(win.zotero_table, 0, 1)
            win.mendeley_papers = [LibraryPaper(source="mendeley", title="Mendeley Demo", pdf_path=sample_pdf, collection="默认", modified_at="2026-12-07")]
            win._render_mendeley_table()
            win._on_library_table_double_clicked(win.mendeley_table, 0, 1)
            assert opened_paths == [sample_pdf, sample_pdf]
        finally:
            mw_mod.open_path_in_os = orig_open
    finally:
        win.close()
        app.processEvents()


def test_format_engine_log_line_chinese_mapping() -> None:
    msg, pct, is_err = format_engine_log_line(
        "[12/06/26] INFO babeldoc.docvision.base_doclayout: Loading ONNX model..."
    )
    assert msg == "正在加载版面与公式识别模型..."
    assert pct == 15
    assert is_err is False

    # 无害弃用警告直接过滤
    msg2, pct2, is_err2 = format_engine_log_line(
        "WARNING TranslationConfig.table_model is deprecated and ignored"
    )
    assert msg2 is None and pct2 is None and is_err2 is False

    # 真实报错必须保留并转成清晰中文说明
    msg3, _, is_err3 = format_engine_log_line("AuthenticationError: invalid api key")
    assert is_err3 is True
    assert msg3 and "[异常]" in msg3 and "API Key" in msg3

    from runner import translate_error_message

    assert "扫描版 PDF" in translate_error_message("Scanned PDF detected.")
    assert "限流" in translate_error_message("RateLimitError: 429 Too Many Requests")
    assert "余额不足" in translate_error_message("Insufficient Balance (HTTP 402)")
    assert "无法连接" in translate_error_message("APIConnectionError: Connection error.")
    assert format_engine_log_line("INFO:babeldoc.progress_monitor:progress_monitor handle translate_error: Scanned PDF detected.") == (None, None, False)


def test_worker_event_parsing_and_python_resolution() -> None:
    evt = parse_worker_event_line(
        '@@PBT_EVENT@@{"type": "progress_update", "stage": "Translate Paragraphs", "overall_progress": 64.5, "stage_current": 12, "stage_total": 20}'
    )
    assert evt is not None
    assert evt["type"] == "progress_update"
    assert translate_stage_name(evt["stage"]) == "正在调用大模型翻译正文"
    assert parse_worker_event_line("plain text") is None

    py_exe = Path(resolve_python_console_executable())
    assert py_exe.name.lower() != "pythonw.exe"

    from engine_worker import BUNDLED_CN_EN_FONTS, _trim_cn_en_font_families, normalize_babeldoc_lang

    assert normalize_babeldoc_lang("zh") == "zh-CN"
    assert normalize_babeldoc_lang("zh-TW") == "zh-TW"
    assert normalize_babeldoc_lang("en") == "en"

    _trim_cn_en_font_families()
    from babeldoc.assets import embedding_assets_metadata as meta

    for group, fonts in meta.CN_FONT_FAMILY.items():
        assert set(fonts).issubset(BUNDLED_CN_EN_FONTS), f"CN {group} 包含非内置字体"
    for group, fonts in meta.EN_FONT_FAMILY.items():
        assert set(fonts).issubset(BUNDLED_CN_EN_FONTS), f"EN {group} 包含非内置字体"


def test_runner_cancel_kills_process_tree_fast() -> None:
    import subprocess
    import sys
    import time

    import psutil

    from runner import TranslationRunner

    # 拉起一个带孙进程的测试进程树，验证 cancel 能在 2 秒内彻底清理整个进程树
    code = (
        "import subprocess, sys, time; "
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
        "print(c.pid, flush=True); "
        "time.sleep(30)"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline().strip())
    assert psutil.pid_exists(child_pid)

    runner = TranslationRunner()
    runner._proc = proc
    t0 = time.monotonic()
    runner.cancel()
    proc.wait(timeout=3.0)
    elapsed = time.monotonic() - t0

    assert elapsed < 2.5
    # 等待内核回收孙进程句柄
    deadline = time.monotonic() + 2.0
    while psutil.pid_exists(child_pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not psutil.pid_exists(child_pid)


def test_engine_worker_empty_output_and_chunk_guards(tmp_path: Path) -> None:
    import pytest
    from engine_worker import (
        _EmptyOrTruncatedTranslationError,
        _OutputTruncatedError,
        _SplitBatchImmediately,
        _split_single_prompt,
        _split_text_chunks,
        _validate_llm_translation_output,
        create_safe_openai_translator,
    )

    # 1. 超长文本分段不丢字符，且不会把 {v123} 公式占位符切碎
    long_text = "\n".join(
        f"[{i}] Author, A.: Diesel engine torque {{v{i}}} control paper {i}."
        for i in range(1, 120)
    )
    chunks = _split_text_chunks(long_text, max_chars=500)
    assert len(chunks) >= 3
    assert "".join(chunks) == long_text
    for ch in chunks:
        assert ch.count("{") == ch.count("}")

    # 2. 空串或截断必须被拦截
    with pytest.raises(_EmptyOrTruncatedTranslationError):
        _validate_llm_translation_output("Now translate the following text:\nHello world.", "")
    with pytest.raises(_OutputTruncatedError):
        _validate_llm_translation_output(
            "Now translate the following text:\nHello world.", "你好", finish_reason="length"
        )

    # 3. 批量 JSON 若含空条目必须拦截；带 ```json 围栏的完整数组应剥离围栏放行
    batch_prompt = (
        "## Here is the input:\n\n"
        '[{"id": 0, "input": "First paragraph"}, {"id": 1, "input": "[1] Yan, S. EGR control"}]'
    )
    with pytest.raises(_EmptyOrTruncatedTranslationError):
        _validate_llm_translation_output(
            batch_prompt,
            '[{"id": 0, "output": "第一段"}, {"id": 1, "output": ""}]',
        )
    cleaned = _validate_llm_translation_output(
        batch_prompt,
        '```json\n[{"id": 0, "output": "第一段"}, {"id": 1, "output": "[1] Yan, S. EGR控制"}]\n```',
    )
    assert cleaned.startswith("[") and cleaned.endswith("]")

    # 4. 单段正文中仅剩占位符/标点（如 "( )"）必须拦截
    single_prompt = (
        "Now translate the following text:\n\n"
        "where {v0} and {v1} represent the control time domain and the prediction time domain of the control system."
    )
    assert _split_single_prompt(single_prompt) is not None
    assert _split_single_prompt(batch_prompt) is None
    with pytest.raises(_EmptyOrTruncatedTranslationError):
        _validate_llm_translation_output(single_prompt, "{v0} ( ) {v1}")
    assert (
        _validate_llm_translation_output(single_prompt, "其中 {v0} 和 {v1} 分别表示控制时域和预测时域。")
        == "其中 {v0} 和 {v1} 分别表示控制时域和预测时域。"
    )

    # 5. 超长多段批次在 4096 模型（如 glm-4-flash）上立即触发拆分，不消耗网络请求
    tr_4k = create_safe_openai_translator(
        "en", "zh-CN", model="glm-4-flash", base_url="http://127.0.0.1:1/v1", api_key="sk-test", ignore_cache=True
    )
    huge_batch = (
        "## Here is the input:\n\n"
        + json.dumps(
            [{"id": 0, "input": "A" * 2000}, {"id": 1, "input": "B" * 2000}],
            ensure_ascii=False,
        )
    )
    with pytest.raises(_SplitBatchImmediately):
        tr_4k.do_llm_translate(huge_batch)

    # 6. 参考文献与期刊页眉自动识别与跳过：命中英文引文块与页眉，不误伤带引用的正文或表头
    from engine_worker import _SkipReferenceKeepOriginal, _looks_like_reference_block, _looks_like_running_header
    from runner import format_engine_log_line, translate_stage_name

    ref_multi = (
        "[21] Khalid AH, et al. Hydrogen port fuel injection: review of fuel injection control "
        "strategies. Int J Hydrogen Energy 2024;66:571–81. https://doi.org/10.1016/j.ijhydene.2024.04.087.\n"
        "[22] Vudumu SK, Koylu UO. A computational study on performance of a hydrogen-fueled engine. "
        "Proc. ASME 2011;34:109–116."
    )
    ref_single = (
        "[1] Yan, S., Liu, L., Chang, G., et al.: 'EGR control and simulation about EGR rates "
        "influence on diesel engine operation performance'. Proc. ICEICE, Wuhan, China, 2011, pp. 354–358"
    )
    # 模拟 Fuel 2019 整栏无 DOI、单空格/句号直连合并的超长参考文献块（>3000 字）
    ref_merged_fuel = (
        "performance and exhaust emissions. Energy 2014;64:200–11. "
        "[4] Takeuchi K, Fujimoto K, Hirano S, Yamashita M. Investigation of engine oil effect on "
        "abnormal combustion in turbocharged direct injection-spark ignition engines. SAE Int J Fuels Lubr 2012;5:1017–24. "
        "[5] Yasueda S, Kuboyama T, Matsumura M, Moriyoshi Y, Doyen V, Martin J. The examination on the main "
        "contributing factors of lube oil pre-ignition. In: Proceedings of the 26th CIMAC Congress. Helsinki 2016. "
        + " ".join(
            f"[{i}] Law C. Asymptotic theory for droplet burning {i}. Combust Flame 1982;48:27–32."
            for i in range(6, 25)
        )
    )
    # 模拟 IET 论文无句号、直接以页码接单空格的合并参考文献块
    ref_merged_iet = (
        "ground vehicle', IEEE-ASME Trans. Mechatronics, 2016, 21, (3), pp. 1659–1670 "
        "[21] Nguyen, A., Zhang, H., Sentouh, C., et al.: 'Input-constrained LPV output feedback control'. "
        "IEEE Trans. Control Syst. Technol., 2018, 26, (2), pp. 421–433 "
        "[22] Zhang, Y., Wang, J.: 'Diesel engine torque control'. Proc. IEEE CDC, 2019, pp. 102–108"
    )
    # 模拟无编号作者-年份制参考文献列表
    ref_author_year = (
        "Westbrook, C. K., & Dryer, F. L. (1981). Simplified reaction mechanisms for the oxidation of "
        "hydrocarbon fuels in flames. Combust. Sci. Technol., 27, 31–43.\n"
        "Sazhin, S. S. (2017). Modelling of fuel droplet heating and evaporation. Fuel, 196, 69–101."
    )
    body_with_citation = (
        "In recent years, many researches on diesel engine emissions and torque control have been done [3–8], "
        "and Khalid et al. (2024) showed that EGR and VGT significantly improve transient performance."
    )
    body_with_acronym_after_cite = (
        "As reported in [4] The EGR rate and [5] The H2 mass fraction strongly affect knock intensity in 2020 and 2024."
    )
    assert _looks_like_reference_block(ref_multi) is True
    assert _looks_like_reference_block(ref_single) is True
    assert _looks_like_reference_block(ref_merged_fuel) is True
    assert _looks_like_reference_block(ref_merged_iet) is True
    assert _looks_like_reference_block(ref_author_year) is True
    assert _looks_like_reference_block(body_with_citation) is False
    assert _looks_like_reference_block(body_with_acronym_after_cite) is False

    # 页眉/期刊页脚保护及多作者单行引文保护
    assert _looks_like_running_header("Fuel 235 (2019) 1172–1183") is True
    assert _looks_like_running_header("P. Yi et al.") is True
    assert _looks_like_running_header("P. Yi et al. Fuel 235 (2019) 1172–1183") is True
    assert _looks_like_running_header("M. Kamil et al. International Journal of Hydrogen Energy 183 (2025) 151838") is True
    assert _looks_like_running_header("3612 IET Control Theory Appl., 2020, Vol. 14 Iss. 20, pp. 3610-3620") is True
    assert _looks_like_running_header("Fuel") is False
    assert _looks_like_reference_block("Fuel 235 (2019) 1172–1183") is True
    assert _looks_like_reference_block("P. Yi et al.") is True
    assert _looks_like_reference_block("[1] Yang B, Wei X, Xi C, Liu Y, Zeng K, Lai M-C. Experimental study of the effects of") is True

    tr_ref = create_safe_openai_translator(
        "en", "zh-CN", model="deepseek-chat", base_url="http://127.0.0.1:1/v1", api_key="sk-test", ignore_cache=True, skip_references=True
    )
    with pytest.raises(_SkipReferenceKeepOriginal):
        tr_ref.do_llm_translate("Now translate the following text:\n\n" + ref_multi)
    with pytest.raises(_SkipReferenceKeepOriginal):
        tr_ref.llm_translate("Now translate the following text:\n\n" + ref_merged_fuel)

    # 8. Gemini 免费层（qps=1）自动启用平滑限速且放宽输出与批量上限；付费层（qps=15）不加人为延迟
    tr_gemini_free = create_safe_openai_translator(
        "en",
        "zh-CN",
        model="gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key="sk-test",
        ignore_cache=True,
        qps=1,
    )
    assert tr_gemini_free._min_request_interval >= 4.0
    assert tr_gemini_free._llm_max_tokens == 8192
    assert tr_gemini_free._batch_char_limit == 5000

    tr_gemini_paid = create_safe_openai_translator(
        "en",
        "zh-CN",
        model="gemini-3.5-flash-lite",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        api_key="sk-test",
        ignore_cache=True,
        qps=15,
    )
    assert tr_gemini_paid._min_request_interval == 0.0
    assert tr_gemini_paid._llm_max_tokens == 8192

    # 9. 扫描件检测与页码范围解析：原生电子版不误判，双层扫描件与纯图片扫描件准确区分
    import pymupdf
    from engine_worker import _inspect_pdf_scan_state, _parse_page_indices

    assert _parse_page_indices("1-2, 4", 5) == [0, 1, 3]
    assert _parse_page_indices("", 3) == [0, 1, 2]

    # 电子版 PDF（无整页大图）
    el_pdf = tmp_path / "electronic.pdf"
    d = pymupdf.open()
    p = d.new_page(width=595, height=842)
    p.insert_text((72, 100), "Normal electronic PDF paragraph text with many readable words " * 3)
    d.save(el_pdf)
    d.close()
    assert _inspect_pdf_scan_state(el_pdf) == (1, 0, [])

    # 纯图片扫描 PDF（整页大图、0 字符）与双层扫描 PDF（整页大图 + 隐藏文字层）
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 200, 280), False)
    pix.clear_with(255)
    pure_pdf = tmp_path / "pure_scan.pdf"
    d = pymupdf.open()
    p = d.new_page(width=595, height=842)
    p.insert_image(p.rect, pixmap=pix)
    d.save(pure_pdf)
    d.close()
    assert _inspect_pdf_scan_state(pure_pdf) == (1, 1, [0])

    dual_scan_pdf = tmp_path / "dual_scan.pdf"
    d = pymupdf.open()
    p = d.new_page(width=595, height=842)
    p.insert_image(p.rect, pixmap=pix)
    p.insert_text((72, 100), "Hidden OCR text layer for dual-layer scanned PDF document test", render_mode=3)
    d.save(dual_scan_pdf)
    d.close()
    assert _inspect_pdf_scan_state(dual_scan_pdf) == (1, 1, [])

    # 10. 外网连通性预检：国内直连/本地接口直接跳过（0 耗时），不可达外网接口给出明确中文代理提示
    from engine_worker import _check_overseas_connectivity

    ok_ds, msg_ds = _check_overseas_connectivity(is_google=False, base_url="https://api.deepseek.com/v1")
    assert ok_ds is True and msg_ds == ""
    ok_local, msg_local = _check_overseas_connectivity(is_google=False, base_url="http://127.0.0.1:11434/v1")
    assert ok_local is True and msg_local == ""
    assert "连通性" in translate_stage_name("preflight")

    # 11. 欠费/鉴权/当日额度耗尽熔断识别（区分普通每分钟 429 瞬时限流）
    from engine_worker import _classify_fatal_api_error

    class _FakeErr(Exception):
        def __init__(self, status_code: int, msg: str, body=None):
            super().__init__(msg)
            self.status_code = status_code
            self.body = body

    assert "余额不足" in (_classify_fatal_api_error(_FakeErr(402, "Insufficient Balance")) or "")
    assert "余额不足" in (_classify_fatal_api_error(_FakeErr(429, "You exceeded your current quota (insufficient_quota)")) or "")
    assert "余额不足" in (_classify_fatal_api_error(_FakeErr(400, "Arrearage: account is in arrears")) or "")
    assert "API Key" in (_classify_fatal_api_error(_FakeErr(401, "Incorrect API key provided")) or "")
    assert "API Key" in (_classify_fatal_api_error(_FakeErr(400, "API key not valid. Please pass a valid API key. (API_KEY_INVALID)")) or "")
    assert "API Key" in (
        _classify_fatal_api_error(
            _FakeErr(400, "Error code: 400", body=[{"error": {"code": 400, "message": "Please pass a valid API key", "status": "INVALID_ARGUMENT"}}])
        )
        or ""
    )
    assert "当日免费额度" in (_classify_fatal_api_error(_FakeErr(429, "Quota exceeded for GenerateRequestsPerDayPerProjectPerModel")) or "")
    assert "不存在" in (_classify_fatal_api_error(_FakeErr(404, "model_not_found")) or "")
    # 普通每分钟 RPM 限流不得误判为永久熔断
    assert _classify_fatal_api_error(_FakeErr(429, "Rate limit reached: 15 requests per minute")) is None

    # 7. 内部拆分/跳过异常日志不再误报为 [异常]，99% 收尾阶段正确映射中文
    msg, _, is_err = format_engine_log_line(
        "WARNING:babeldoc.utils.priority_thread_pool_executor:Exception in future raised _SplitBatchImmediately"
    )
    assert msg is None and is_err is False
    assert "压缩与字体整理" in translate_stage_name("post_save_finalize")


def test_dynamic_directories_and_worker_glossaries(tmp_path, monkeypatch):
    import config
    import engine_worker as worker
    import glossary
    import runner

    assert config.DATA_DIR == Path(os.environ["PBT_DATA_DIR"])
    monkeypatch.setenv("PBT_DATA_DIR", str(tmp_path))
    folder = tmp_path / "glossaries"
    assert glossary.get_default_glossary_dir() == config.get_default_glossary_dir() == folder
    assert config.get_default_engine_home_dir() == tmp_path / "engine_home"
    assert runner.seed_bundled_babeldoc_cache(tmp_path / "empty") == 0
    assert (tmp_path / "engine_home" / ".cache" / "babeldoc").is_dir()
    template = config.ASSETS_DIR / "default_glossaries" / "通用科研术语表.csv"
    starter, = glossary.list_glossary_files()
    assert starter.read_bytes() == template.read_bytes()
    assert starter.parent == folder
    assert {glossary.normalize_babeldoc_lang(x) for x in ("zh", "zh-CN", "ZH_hans")} == {"zh-CN"}
    assert glossary.normalize_babeldoc_lang("zh-Hant") == "zh-TW"
    assert glossary.normalize_babeldoc_lang("ko") == glossary.normalize_babeldoc_lang("ko-KR") == "ko-KR"

    first = folder / "A,B.csv"
    first.write_text("engine,发动机\nfilter,过滤器,zh-Hans\nengine,引擎,zh-TW\nfuel,연료,ko\n", encoding="utf8")
    legacy = folder / "old.csv"
    legacy.write_text("source,target,tgt_lng\ncycle,循环,zh\n", encoding="utf8")
    cfg = AppConfig(selected_glossaries=[str(starter), str(first)], skip_references=False)
    args, secret = runner._build_worker_args_and_secret(tmp_path / "test.pdf", tmp_path, cfg)
    assert not secret and args.count("--glossary") == 2 and "--translate-references" in args
    parsed = worker._build_parser().parse_args([*args, "--glossaries", str(legacy)])
    tables = worker._load_worker_glossaries(parsed, "zh-CN")
    assert [table.name for table in tables] == [starter.stem, first.stem, legacy.stem]
    assert tables[0].get_active_entries_for_text("ground truth") == [("ground truth", "真值")]
    assert [(e.source, e.target, e.target_language) for e in tables[1].entries] == [
        ("engine", "发动机", "zh-CN"), ("filter", "过滤器", "zh-CN")
    ]
    assert worker._load_worker_glossaries(parsed, "ko-KR")[0].entries[0].target == "연료"
    assert worker._load_worker_glossaries(parsed, "zh-TW")[0].entries[0].target == "引擎"
    cfg.skip_references = True
    assert "--translate-references" not in runner._build_worker_args_and_secret(starter, tmp_path, cfg)[0]


def test_glossary_rejects_links_and_resolved_escapes(tmp_path, monkeypatch):
    import glossary

    directory = tmp_path / "terms"
    directory.mkdir()
    keep = directory / "ok.csv"
    link = directory / "link.csv"
    escape = directory / "escape.csv"
    for path in (keep, link, escape):
        path.touch()
    # Windows 无创建链接权限时也覆盖链接与解析越界两种分支。
    real_resolve = Path.resolve
    real_link = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == link or real_link(p))
    monkeypatch.setattr(Path, "resolve", lambda p, **kw: tmp_path / "outside.csv" if p == escape else real_resolve(p, **kw))
    assert glossary.list_glossary_files(directory) == [keep]


def test_exact_stem_language_and_no_stale_fallback(tmp_path):
    from runner import find_existing_outputs

    src = tmp_path / "paper.pdf"
    src.touch()
    for name in ("paper2.dual.pdf", "paper2.zh.mono.pdf", "paper.no_watermark.zh-TW.dual.pdf", "paper-en-mono.pdf"):
        (tmp_path / name).touch()
    assert find_existing_outputs(src, tmp_path, "zh") == (None, None)
    dual = tmp_path / "paper.no_watermark.zh-CN.dual.pdf"
    mono = tmp_path / "paper-zh-mono.pdf"
    dual.touch()
    mono.touch()
    (tmp_path / "paper-dual.pdf").touch()
    assert find_existing_outputs(src, tmp_path, "zh-Hans") == (dual, mono)
    before = snapshot_pdf_mtimes(tmp_path)
    (tmp_path / "paper20.dual.pdf").touch()
    (tmp_path / "paper.ja.dual.pdf").touch()
    assert detect_new_outputs(src, tmp_path, before, "zh") == (None, None)
    os.utime(mono, (before[mono] + 1, before[mono] + 1))
    assert detect_new_outputs(src, tmp_path, before, "zh") == (None, mono)
    special = tmp_path / "a[1]+.pdf"
    (tmp_path / "a1.dual.pdf").touch()
    assert find_existing_outputs(special, tmp_path) == (None, None)
    special_out = tmp_path / "a[1]+.dual.pdf"
    special_out.touch()
    assert find_existing_outputs(special, tmp_path) == (special_out, None)


@pytest.mark.parametrize("produce_mono", [False, True])
def test_runner_env_finish_and_malformed_events(tmp_path, monkeypatch, produce_mono):
    import io
    import runner
    from unittest.mock import Mock

    monkeypatch.setenv("PBT_DATA_DIR", str(tmp_path))
    source = tmp_path / "article.pdf"
    source.touch()
    dual = tmp_path / "worker-reported.pdf"
    mono = tmp_path / "article.zh-CN.mono.pdf"
    mono.touch()  # 原有单语版不能补足本次输出
    profile = ApiProfile("custom", "test", "https://example.test", "model", api_key="test-secret-12345")
    cfg = AppConfig(profiles=[profile], keep_mono=True, skip_existing=False, custom_prompt="--openai-api-key")
    args, secret = runner._build_worker_args_and_secret(source, tmp_path, cfg)
    assert args[-1] == "--openai-api-key" and secret == profile.api_key and secret not in args
    events = [
        {"type": "stage", "overall_progress": "oops"},
        {"type": "progress_update", "stage_current": ["oops"]},
        {"type": "progress_update", "stage_total": float("inf")},
        {"type": "info", "message": "继续读取"},
        {"type": "finish", "dual_pdf": str(dual), "total_seconds": 5.2},
    ]
    stdout = io.StringIO("".join(runner.EVENT_PREFIX + json.dumps(event) + "\n" for event in events))
    proc = Mock(stdout=stdout)
    proc.wait.return_value = 0

    def launch(cmd, **kwargs):
        assert secret not in " ".join(cmd)
        assert kwargs["env"]["PBT_OPENAI_API_KEY"] == secret
        assert kwargs["env"]["HOME"] == str(tmp_path / "engine_home")
        dual.touch()
        (tmp_path / "article.zh.dual.pdf").touch()
        if produce_mono:
            os.utime(mono, (1000000000, 2000000000))
        return proc

    monkeypatch.setattr(runner, "build_pdf2zh_command", lambda *a: pytest.fail("不应构造含密钥的旧命令"))
    monkeypatch.setattr(runner.subprocess, "Popen", launch)
    logs = []
    result = runner.TranslationRunner().run_single(source, cfg, on_log=logs.append, on_raw_log=logs.append)
    assert stdout.closed and proc.wait.call_args.kwargs["timeout"] > 0
    assert "继续读取" in logs and secret not in "".join(logs)
    assert result.success is produce_mono
    if produce_mono:
        assert (result.dual_pdf, result.mono_pdf, result.duration_sec) == (dual, mono, 5.2)
    else:
        assert "单语版" in result.error


def test_cancellation_before_and_during_worker(tmp_path, monkeypatch):
    import runner
    import time

    src = tmp_path / "input.pdf"
    src.touch()
    cancel = threading.Event()
    cancel.set()
    cfg = AppConfig()
    task = runner.TranslationRunner(cancel)
    assert task.run_single(src, cfg).cancelled and cancel.is_set()
    assert runner.TranslationRunner().run_single(src, cfg, cancel_event=cancel).cancelled
    assert cancel.is_set()

    # 真正的静默 worker 会阻塞 readline，外部事件仍须使其快速结束。
    cancel.clear()
    worker = tmp_path / "silent.py"
    worker.write_text("import time\nprint('ready', flush=True)\ntime.sleep(10)", encoding="utf8")
    monkeypatch.setattr(runner, "ENGINE_WORKER_SCRIPT", worker)
    started = time.monotonic()
    result = task.run_single(src, cfg, on_raw_log=lambda text: cancel.set() if text == "ready" else None)
    assert result.cancelled and cancel.is_set() and task._proc is None
    assert time.monotonic() - started < 6


def test_runner_cleanup_after_read_error(tmp_path, monkeypatch):
    import io
    import runner
    from unittest.mock import Mock

    class BrokenPipe(io.StringIO):
        def __next__(self):
            raise OSError("pipe broken")

    src = tmp_path / "input.pdf"
    src.touch()
    proc = Mock(stdout=BrokenPipe())
    proc.wait.side_effect = [runner.subprocess.TimeoutExpired("worker", 2), -1]
    task = runner.TranslationRunner()
    kill = Mock()
    monkeypatch.setattr(task, "_kill_process_tree", kill)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: proc)
    result = task.run_single(src, AppConfig())
    assert not result.success and "pipe broken" in result.error
    assert proc.stdout.closed and task._proc is None and kill.called
    assert all(call.kwargs.get("timeout") for call in proc.wait.call_args_list)


def test_batch_cancel_during_launch_reaps_process(tmp_path, monkeypatch):
    import io
    import runner
    from unittest.mock import Mock

    src = tmp_path / "input.pdf"
    src.touch()
    event = threading.Event()
    proc = Mock(stdout=io.StringIO())
    proc.wait.return_value = -1

    def launch(*args, **kwargs):
        event.set()
        return proc

    task = runner.TranslationRunner()
    kill = Mock()
    monkeypatch.setattr(task, "_kill_process_tree", kill)
    monkeypatch.setattr(runner.subprocess, "Popen", launch)
    assert task.run_single(src, AppConfig(), cancel_event=event).cancelled
    kill.assert_called_once_with(proc)
    assert proc.stdout.closed and event.is_set() and task._proc is None
    assert proc.wait.call_args.kwargs["timeout"] > 0


def test_locked_snapshot_retries_are_bounded(tmp_path, monkeypatch):
    import library_scanner

    database = tmp_path / "locked.sqlite"
    destination = tmp_path / "snapshot"
    destination.mkdir()
    delays = []
    monkeypatch.setattr(library_scanner.time, "sleep", delays.append)
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("CREATE TABLE entries(n)")
        writer.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError):
            library_scanner._copy_sqlite_snapshot(database, destination)
        assert len(delays) == 2
