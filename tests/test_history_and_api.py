"""新增主流 API 服务商预设、Anthropic/思考强度透传与翻译历史 SQLite 持久化单元测试。"""

from __future__ import annotations

import copy
import os
import sys
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import build_release  # noqa: E402
import config as cfg_mod  # noqa: E402
import engine_worker as ew  # noqa: E402
import history as hist_mod  # noqa: E402
import runner as runner_mod  # noqa: E402


def test_history_store_crud_search_and_stats(tmp_path: Path) -> None:
    store = hist_mod.HistoryStore(tmp_path / "history.db")
    src1 = tmp_path / "paper_a.pdf"
    dual1 = tmp_path / "paper_a.dual.pdf"
    src1.write_bytes(b"%PDF-1.4")
    dual1.write_bytes(b"%PDF-1.4")

    id1 = store.add(
        title="Hydrogen Engine Control",
        source_pdf=src1,
        source="本地",
        dual_pdf=dual1,
        engine_name="DeepSeek（推荐首选）",
        model_name="deepseek-chat",
        lang_pair="en -> zh",
        status="done",
        duration_sec=32.5,
    )
    id2 = store.add(
        title="Combustion Modeling",
        source_pdf=tmp_path / "paper_b.pdf",
        source="Zotero",
        engine_name="Anthropic Claude",
        model_name="claude-haiku-5-5",
        status="failed",
        duration_sec=4.2,
        error="HTTP 401: Invalid API Key",
    )
    id3 = store.add(
        title="Skipped Paper",
        source_pdf=tmp_path / "paper_c.pdf",
        status="skipped",
    )

    assert id1 > 0 and id2 > id1 and id3 > id2
    st = store.stats()
    assert st == {"total": 3, "done": 1, "skipped": 1, "failed": 1}

    # 默认按最新倒序返回
    all_items = store.list_items()
    assert [it.id for it in all_items] == [id3, id2, id1]

    # 关键词搜索（标题 / 模型）
    hits = store.list_items(search="claude-haiku")
    assert len(hits) == 1 and hits[0].id == id2

    # 状态筛选
    done_items = store.list_items(status_filter="done")
    assert len(done_items) == 1 and done_items[0].primary_output_pdf == str(dual1)

    # 清理失败记录 + 删除选中
    assert store.clear_failed() == 1
    assert store.stats()["failed"] == 0
    assert store.delete_many([id3]) == 1
    assert len(store.list_items()) == 1
    assert store.clear_all() == 1
    assert store.list_items() == []


def test_new_api_presets_and_legacy_config_compat() -> None:
    defaults = cfg_mod.default_api_profiles()
    ids = [p.id for p in defaults]
    for expected_id in ("deepseek", "claude", "gemini_free", "gemini_paid", "openai", "dashscope", "kimi", "zhipu_free", "volcengine", "hunyuan", "openrouter", "siliconflow", "custom"):
        assert expected_id in ids

    # 模拟旧版 config.json 只有 deepseek（无 reasoning_effort/timeout/claude/kimi）
    legacy_raw = {
        "active_profile_id": "deepseek",
        "profiles": [
            {
                "id": "deepseek",
                "name": "DeepSeek（推荐，性价比高）",
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "api_key": "sk-user-keep-me",
                "qps": 10,
            }
        ],
    }
    cfg = cfg_mod.AppConfig.from_dict(legacy_raw)
    assert cfg.active_profile_id == "deepseek"
    ds = cfg.active_profile()
    assert ds.api_key == "sk-user-keep-me"
    assert ds.qps == 10
    assert ds.reasoning_effort == "default"
    assert ds.timeout == 90
    # 自动补齐新增预设
    all_ids = {p.id for p in cfg.profiles}
    assert {"claude", "kimi", "volcengine", "hunyuan", "openrouter"}.issubset(all_ids)


def test_runner_command_passes_anthropic_reasoning_and_timeout(tmp_path: Path) -> None:
    src_pdf = tmp_path / "demo.pdf"
    src_pdf.write_bytes(b"%PDF-1.4")
    cfg = cfg_mod.AppConfig()
    cfg.active_profile_id = "claude"
    prof = cfg.active_profile()
    prof.api_key = "sk-ant-test"
    prof.reasoning_effort = "none"
    prof.timeout = 120

    cmd = runner_mod.build_pdf2zh_command(src_pdf, tmp_path, cfg, executable="worker")
    assert "--api-protocol" in cmd and cmd[cmd.index("--api-protocol") + 1] == "anthropic"
    assert "--reasoning-effort" in cmd and cmd[cmd.index("--reasoning-effort") + 1] == "none"
    assert "--request-timeout" in cmd and cmd[cmd.index("--request-timeout") + 1] == "120"


def test_reasoning_param_builders_and_anthropic_redirect_strip() -> None:
    assert ew._build_openai_reasoning_extra_body("https://dashscope.aliyuncs.com/compatible-mode/v1", "none") == {
        "enable_thinking": False
    }
    assert ew._build_openai_reasoning_extra_body("https://api.deepseek.com/v1", "none") == {
        "thinking": {"type": "disabled"}
    }
    assert ew._build_openai_reasoning_extra_body("https://api.openai.com/v1", "low") == {
        "reasoning_effort": "low"
    }
    assert ew._is_reasoning_param_rejected("Unknown parameter: 'reasoning_effort'", ["reasoning_effort"])
    assert not ew._is_reasoning_param_rejected("Unknown parameter: 'other_field'", ["reasoning_effort"])
    assert "api.anthropic.com" in ew._OVERSEAS_HOSTS

    # 错误正文脱敏（不回显 API Key）
    sanitized = cfg_mod.sanitize_error_text(
        "Invalid key sk-secret-abcdef123456 with Bearer tok_9876543210",
        "sk-secret-abcdef123456",
    )
    assert "sk-secret-abcdef123456" not in sanitized
    assert "tok_9876543210" not in sanitized

    anth_payload: dict = {"model": "claude-haiku-5-5", "max_tokens": 1024, "temperature": 0.0}
    added = ew._apply_anthropic_reasoning_payload(anth_payload, "medium")
    assert "thinking" in added and "output_config" in added
    assert anth_payload["thinking"] == {"type": "adaptive"}
    assert anth_payload["output_config"] == {"effort": "medium"}
    assert anth_payload["max_tokens"] >= 4096
    assert "temperature" not in anth_payload

    # 跨源重定向时同样剥离 Anthropic x-api-key 头
    handler = cfg_mod._SafeAuthRedirectHandler()
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/models",
        headers={"x-api-key": "sk-ant-secret"},
    )
    redirected = handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/v1/models")
    assert redirected is not None
    assert "x-api-key" not in {k.lower() for k in redirected.headers}


def test_gui_api_key_badge_reasoning_and_history_tab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    monkeypatch.setenv("PBT_DATA_DIR", str(tmp_path))

    from PySide6.QtWidgets import QApplication
    import main_window as mw
    from main_window import MainWindow, QueueTask

    # 显式确认动态配置路径指向临时测试目录，绝不触碰真实用户 config.json
    assert cfg_mod.get_default_config_path() == tmp_path / "config.json"

    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    try:
        # 1. 第 5 页翻译历史存在且使用临时数据库
        assert win.tabs.count() == 5
        assert "翻译历史" in win.tabs.tabText(4)
        assert win.history_store is not None
        assert win.history_store.db_path == tmp_path / "history.db"

        # 2. 编辑 DeepSeek Key 时下拉框实时标注 ✓ 已配 Key，但不提前改写共享运行配置
        ds_idx = win.combo_profile.findData("deepseek")
        assert ds_idx >= 0
        win.combo_profile.setCurrentIndex(ds_idx)
        orig_key = win.config.active_profile().api_key
        win.edit_prof_key.setText("sk-demo-key")
        win._on_api_key_text_edited("sk-demo-key")
        assert "✓ 已配 Key" in win.combo_profile.itemText(ds_idx)
        assert win.config.active_profile().api_key == orig_key

        # 3. 思考强度、超时与系统托盘控件在保存后落盘至临时配置
        r_idx = win.combo_reasoning_effort.findData("none")
        win.combo_reasoning_effort.setCurrentIndex(r_idx)
        win.spin_timeout.setValue(135)
        assert win.chk_minimize_to_tray.isChecked() is True
        win.chk_minimize_to_tray.setChecked(False)
        saved = win._save_ui_to_config()
        assert saved.active_profile().reasoning_effort == "none"
        assert saved.active_profile().timeout == 135
        assert saved.minimize_to_tray is False
        assert (tmp_path / "config.json").is_file()

        # QSpinBox 上下箭头样式与缓存图标文件已生成
        assert "QSpinBox::up-arrow" in win.styleSheet()
        assert (tmp_path / "ui_cache" / "spin_up_v1.png").is_file()
        assert (tmp_path / "ui_cache" / "spin_down_v1.png").is_file()

        # 4. 任务完成后自动写入翻译历史并支持工具栏按钮真实点击（防止 clicked(bool) 误传）
        src_pdf = tmp_path / "hist_sample.pdf"
        dual_pdf = tmp_path / "hist_sample.dual.pdf"
        src_pdf.write_bytes(b"%PDF-1.4")
        dual_pdf.write_bytes(b"%PDF-1.4")

        task = QueueTask(task_id="t_hist_1", pdf_path=src_pdf, title="Sample Paper", source="本地")
        win.tasks.append(task)
        win._on_task_finished(
            "t_hist_1",
            runner_mod.TranslationResult(
                success=True,
                dual_pdf=dual_pdf,
                duration_sec=18.6,
            ),
        )
        assert win.history_table.rowCount() >= 1
        assert win.history_table.item(0, 1).text() == "Sample Paper"
        assert win.history_table.item(0, 4).text() == "已完成"

        opened_paths: list[Path] = []
        popups: list[str] = []
        monkeypatch.setattr(mw, "open_path_in_os", lambda p: opened_paths.append(Path(p)))
        monkeypatch.setattr(mw.QMessageBox, "information", lambda *a, **kw: popups.append("info"))
        monkeypatch.setattr(mw.QMessageBox, "warning", lambda *a, **kw: popups.append("warn"))

        # 选中第 0 行后依次真实触发各按钮 .click()
        win.history_table.selectRow(0)
        win.btn_hist_open.click()
        win.btn_hist_open_src.click()
        win.btn_hist_dir.click()
        assert opened_paths == [dual_pdf, src_pdf, dual_pdf.parent]
        assert popups == []

        before_q = len(win.tasks)
        win.btn_hist_requeue.click()
        assert len(win.tasks) == before_q + 1

        win.history_table.selectRow(0)
        before_rows = win.history_table.rowCount()
        win.btn_hist_del.click()
        assert win.history_table.rowCount() == before_rows - 1
    finally:
        win.close()


def test_staging_blocks_history_db(tmp_path: Path) -> None:
    staging = tmp_path / "stage"
    (staging / "data").mkdir(parents=True)
    (staging / "data" / "history.db").write_bytes(b"sqlite")
    with pytest.raises(RuntimeError, match="隐私安全阻断"):
        build_release.assert_staging_clean(staging)


def test_trim_cn_en_font_families_uses_only_bundled_fonts() -> None:
    from babeldoc.assets import embedding_assets_metadata as meta

    ew._trim_cn_en_font_families()
    assert len(ew.BUNDLED_CN_EN_FONTS) == 12
    assert "LXGWWenKaiGB-Regular.1.520.ttf" not in ew.BUNDLED_CN_EN_FONTS
    assert "GoNotoKurrent-Regular.ttf" not in ew.BUNDLED_CN_EN_FONTS
    for family in (meta.CN_FONT_FAMILY, meta.EN_FONT_FAMILY):
        for group, fonts in family.items():
            assert fonts, f"{group} 字体组不应为空"
            assert set(fonts).issubset(ew.BUNDLED_CN_EN_FONTS), f"{group} 包含未内置字体：{fonts}"


def test_pdf_reference_and_running_header_index_skips_sage_layout(tmp_path: Path) -> None:
    import fitz

    pdf_path = tmp_path / "sage_dual_col_refs.pdf"
    doc = fitz.open()

    # 第 1 页：正文 + Funding + 页眉
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((36, 36), "Roiser et al. 335", fontsize=9)
    p1.insert_textbox(
        fitz.Rect(36, 80, 280, 300),
        "Hydrogen internal combustion engines exhibit near-zero carbon emissions under lean operation.",
        fontsize=10,
    )
    p1.insert_textbox(
        fitz.Rect(310, 80, 560, 260),
        "Funding\nThe authors received financial support from the Austrian research promotion agency.",
        fontsize=10,
    )

    # 第 2 页：双栏（左栏正文 + 右栏中下部 References + 数字点号参考文献）
    p2 = doc.new_page(width=595, height=842)
    p2.insert_text((36, 36), "336 International J of Engine Research 25(2)", fontsize=9)
    p2.insert_textbox(
        fitz.Rect(36, 80, 280, 300),
        "Conclusions\nTransient tests confirmed low NOx emissions after the SCR catalyst reached light-off.",
        fontsize=10,
    )
    p2.insert_text((310, 340), "References", fontsize=11)
    p2.insert_textbox(
        fitz.Rect(310, 360, 560, 760),
        (
            "1. Klell M, Eichlseder H and Trattner A. Hydrogen in automotive engineering. "
            "1st ed. Wiesbaden: Springer Vieweg, 2023.\n"
            "2. Seboldt D, Lejsek D, Kopp C, et al. Heavy-duty hydrogen engines. "
            "SAE technical paper 2021-01-0525, 2021.\n"
            "3. Sommermann A, Schloz M and Kufferath A. Hydrogen combustion system development. "
            "MTZ Worldw 2021; 82: 18-24."
        ),
        fontsize=9,
    )

    # 第 3 页：延续参考文献（含跨栏残句与无年份专利条目）+ 偶数/奇数页眉
    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((36, 36), "Roiser et al. 337", fontsize=9)
    p3.insert_textbox(
        fitz.Rect(36, 80, 280, 400),
        (
            "10. Alastair L. Selective catalytic reduction of NOx emissions in lean-burn engines. "
            "Int J Engine Res 2022; 23(4): 512-520."
        ),
        fontsize=9,
    )
    p3.insert_textbox(
        fitz.Rect(310, 80, 560, 480),
        (
            "ed. Wiesbaden: Springer Vieweg, 2023.\n"
            "11. Alastair L. Exhaust gas aftertreatment fundamentals.\n"
            "14. Kühberger G and W H. Patent A 50650, AUT.\n"
            "15. Schutting E, Eichlseder H and Roiser S. Emission behaviour of hydrogen engines."
        ),
        fontsize=9,
    )
    doc.save(pdf_path)
    doc.close()

    ref_idx = ew._build_pdf_reference_index(pdf_path)
    assert ref_idx is not None
    ew._set_active_reference_index(ref_idx)
    try:
        # 1. 重复页眉与无年份期刊页眉均被精准跳过（含页码与标题间带单个换行符的 PDF 提取形态）
        assert ew._looks_like_running_header("Roiser et al. 335")
        assert ew._looks_like_running_header("Roiser et al.\n335")
        assert ew._looks_like_running_header("Roiser et al. 337")
        assert ew._looks_like_running_header("336 International J of Engine Research 25(2)")
        assert ew._looks_like_running_header("336\nInternational J of Engine Research 25(2)")

        # 2. 参考文献区域内各类块（数字点号、跨栏残句、无年份专利、带公式占位符）均被跳过
        assert ew._looks_like_reference_block(
            "1. Klell M, Eichlseder H and Trattner A. Hydrogen in automotive engineering. 1st ed. Wiesbaden: Springer Vieweg, 2023."
        )
        assert ew._looks_like_reference_block(
            "ed. Wiesbaden: Springer Vieweg, 2023.\n11. Alastair L. Exhaust gas aftertreatment fundamentals.\n14. Kühberger G and W H. Patent A 50650, AUT."
        )
        assert ew._looks_like_reference_block(
            "14. Kuhberger G and W H. Patent A {v1}, AUT.\n15. Schutting E, Eichlseder H and Roiser S. Emission behaviour of hydrogen engines."
        )

        # 3. 正文、Funding 及 References 标题本身不得被误杀
        assert not ew._looks_like_reference_block("References")
        assert not ew._looks_like_reference_block(
            "Hydrogen internal combustion engines exhibit near-zero carbon emissions under lean operation."
        )
        assert not ew._looks_like_reference_block(
            "The authors received financial support from the Austrian research promotion agency."
        )
    finally:
        ew._set_active_reference_index(None)


def test_mendeley_uuid_title_extraction_and_gui_keeps_pymupdf(tmp_path: Path) -> None:
    import fitz
    import library_scanner as ls

    # 防止未来瘦身再次误删 PyMuPDF 导致打包版 Mendeley 标题自动还原失效
    assert "pymupdf" not in build_release.GUI_ONLY_EXCLUDES
    assert "fitz" not in build_release.GUI_ONLY_EXCLUDES

    # 1. 带连字符的标准 UUID 文件名 -> 从 PDF 首页大字号标题提取真实论文名
    uuid_pdf = tmp_path / "f3c2c0e2-8b91-4f5a-9b22-1a2b3c4d5e6f.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Emission behaviour of hydrogen engines", fontsize=18)
    page.insert_text((72, 140), "Stefan Roiser, Helmut Eichlseder", fontsize=11)
    doc.save(uuid_pdf)
    doc.close()
    assert ls.extract_pdf_display_title(uuid_pdf) == "Emission behaviour of hydrogen engines"

    # 2. 32 位无连字符十六进制文件名 -> 从 PDF 元数据标题提取真实论文名
    hex_pdf = tmp_path / "0123456789abcdef0123456789abcdef.pdf"
    doc2 = fitz.open()
    doc2.new_page()
    doc2.set_metadata({"title": "Transient Hydrogen Combustion Control"})
    doc2.save(hex_pdf)
    doc2.close()
    assert ls.extract_pdf_display_title(hex_pdf) == "Transient Hydrogen Combustion Control"


def test_history_primary_fallback_and_mono_search(tmp_path):
    store = hist_mod.HistoryStore(tmp_path / "history.db")
    dual = tmp_path / "bilingual.pdf"
    mono = tmp_path / "only-monolingual.pdf"
    store.add(title="Example", source_pdf="source.pdf", dual_pdf=dual, mono_pdf=mono)
    item, = store.list_items(search="only-monolingual")
    assert item.primary_output_pdf == str(dual)
    mono.touch()
    assert item.primary_output_pdf == str(mono)
    dual.touch()
    assert item.primary_output_pdf == str(dual)


def test_config_bad_fields_one_time_migration_and_backup(tmp_path, monkeypatch):
    raw = {
        "profiles": [
            {"id": "google_free", "qps": 4},
            {"id": "b", "qps": 999, "timeout": float("inf")},
            {"id": "c", "qps": "oops"},
            {"id": "d", "qps": -1},
            {"id": "e", "qps": None},
        ],
        "bridge_port": "70000", "selected_glossaries": "abc.csv",
    }
    cfg = cfg_mod.AppConfig.from_dict(raw)
    assert cfg.config_version == 2 and cfg.active_profile().qps == 2
    profiles = {p.id: p for p in cfg.profiles}
    assert [profiles[k].qps for k in ("b", "c", "d", "e")] == [60, 15, 1, 15]
    assert profiles["b"].timeout == 90
    assert cfg.bridge_port == 65535 and cfg.selected_glossaries == []
    assert cfg_mod.AppConfig.from_dict({"bridge_port": 0}).bridge_port == 1024
    assert cfg_mod.AppConfig.from_dict({"bridge_port": []}).bridge_port == 18890
    cfg.active_profile().qps = 4
    path = tmp_path / "config.json"
    cfg_mod.save_config(cfg, path)
    assert cfg_mod.load_config(path).active_profile().qps == 4

    for payload in ("[]", "null", "42", '"text"', "{invalid"):
        path.write_text(payload, encoding="utf8")
        assert cfg_mod.load_config(path).config_version == 2
        assert payload in [p.read_text(encoding="utf8") for p in tmp_path.glob("config.json.corrupt.*")]
    path.write_text("{}", encoding="utf8")
    for error in (TypeError, OverflowError):
        def fail(raw):
            raise error()

        monkeypatch.setattr(cfg_mod.AppConfig, "from_dict", fail)
        assert cfg_mod.load_config(path).config_version == 2
    assert len(list(tmp_path.glob("config.json.corrupt.*"))) == 7


@pytest.mark.parametrize("base_url", [
    "file:///tmp/file", "ftp://example.com/v1", "http:///v1", "https://[bad", "http://bad host",
    "http://localhost:0", "http://localhost:", "http://localhost:abc/v1", "https://localhost:99999",
])
def test_api_rejects_bad_urls_before_request(monkeypatch, base_url):
    profile = cfg_mod.ApiProfile("x", "x", base_url, "model", api_key="test-key")
    monkeypatch.setattr(urllib.request, "Request", lambda *a, **kw: pytest.fail("不能构造请求"))
    assert not cfg_mod.fetch_openai_models(profile)[0]
    assert not cfg_mod.test_openai_connection(profile)[0]


def test_request_creation_failure_returns_diagnostic(monkeypatch):
    profile = cfg_mod.ApiProfile("x", "x", "http://[::1]:8080/v1", "model", api_key="my-secret")
    calls = []

    def fail(url, **kwargs):
        calls.append(url)
        raise ValueError("invalid my-secret")

    monkeypatch.setattr(urllib.request, "Request", fail)
    for result in (cfg_mod.fetch_openai_models(profile), cfg_mod.test_openai_connection(profile)):
        assert result[0] is False and "invalid" in result[-1] and "my-secret" not in result[-1]
    assert len(calls) == 2


def test_translator_cache_endpoint_and_registration_warning(monkeypatch, caplog):
    from babeldoc.translator.translator import OpenAITranslator

    secret = "sk-example-secret"
    url = f"https://name:password@Example.COM:443/v1/{secret}/?key={secret}#info"
    tr = ew.create_safe_openai_translator("en", "zh-CN", "m", base_url=url, api_key=secret)
    try:
        assert tr.cache.params["base_url"] == "https://example.com/v1/***"
        assert secret not in tr.cache.translate_engine_params
        assert ew._cache_endpoint("http://[::1]:8080/v1/", secret) == "http://[::1]:8080/v1"
    finally:
        tr.client.close()
    original = OpenAITranslator.add_cache_impact_parameters

    def broken(self, key, value):
        if key == "base_url":
            raise RuntimeError(secret)
        original(self, key, value)

    monkeypatch.setattr(OpenAITranslator, "add_cache_impact_parameters", broken)
    tr = ew.create_safe_openai_translator("en", "zh-CN", "m", base_url="http://localhost/v1", api_key=secret)
    try:
        assert "base_url" in caplog.text and secret not in caplog.text
        assert tr.cache.params["api_protocol"] == "openai"
    finally:
        tr.client.close()


def test_reference_title_doi_and_unicode_regressions():
    for title in ("Results and Discussion", "Materials and Methods", "Data and Code", "Safety and Efficacy"):
        assert not ew._looks_like_running_header(title)
        assert not ew._looks_like_reference_block(title)
    for header in ("Yi and Wang 23", "32 Smith and Wang", "A. Smith and Wang", "Smith et al."):
        assert ew._looks_like_running_header(header)
    text = "The complete dataset is available at https://doi.org/10.1234/AbC.001."
    assert len(ew._DOI_URL_RE.findall(text)) == 1
    assert not ew._looks_like_reference_block(text)
    assert not ew._looks_like_reference_block(text + " DOI: 10.1234/abc.001")
    assert ew._looks_like_reference_block(text + " https://doi.org/10.1234/different")
    assert ew._looks_like_reference_block("10.1234/a 10.1234/b")
    prompt = "Now translate the following text:\n" + "A long source sentence with meaningful content. " * 3
    for output in ("Результаты исследования", "دراسة النتائج", "यात्रा विज्ञान"):
        assert ew._validate_llm_translation_output(prompt, output) == output


def test_reference_fingerprints_require_evidence_and_local_order():
    title = "Hydrogen combustion strategies"
    raw = f"Johnson A. {title} in 2021. Further experimental observations."
    blob = ew._normalize_ref_fingerprint(raw)
    index = ew._PdfReferenceIndex(blob)
    assert not index.matches_reference(title)
    assert index.matches_reference(title + " in 2021")
    index.ref_lines.add(ew._normalize_ref_fingerprint(title))
    assert index.matches_reference(title)
    parts = ["abcdefghijklmno" * 5, "pqrstuvwxyz" * 7, "0123456789" * 8]
    query = "".join(parts)
    assert ew._PdfReferenceIndex(query).matches_reference(query)
    assert ew._PdfReferenceIndex("abc".join(parts)).matches_reference(query)
    assert not ew._PdfReferenceIndex(("z" * 800).join(parts)).matches_reference(query)
    assert not ew._PdfReferenceIndex("".join(reversed(parts))).matches_reference(query)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_reference_margin_and_middle_heading(tmp_path, rotation):
    import pymupdf as pdf

    def add(page, x, y, text, size=10):
        page.insert_text(pdf.Point(x, y) * page.derotation_matrix, text, fontsize=size, rotate=rotation)

    path = tmp_path / f"refs-{rotation}.pdf"
    with pdf.open() as doc:
        for i in range(2):
            w, h = (800, 600) if rotation in (90, 270) else (600, 800)
            page = doc.new_page(width=w, height=h)
            page.set_rotation(rotation)
            add(page, 40, 20, f"Common Journal Banner {i + 1}")
            if i == 0:
                add(page, 40, 140, "Left body before references")
                add(page, 318, 245, "Right body before references")
                add(page, 170, 430, "References", 48)
                add(page, 315, 520, "Right column citation alpha")
                add(page, 45, 640, "Left column citation beta")
                add(page, 320, 781, "Unique bottom margin citation")
            else:
                add(page, 38, 52, "Unique top margin citation")
                add(page, 38, 330, "Appendix A")
                add(page, 38, 410, "Unrelated appendix materials")
        doc.save(path)
    index = ew._build_pdf_reference_index(path)
    assert index.matches_header("Common Journal Banner 23")
    assert "commonjournal" not in index.ref_blob
    assert "before" not in index.ref_blob and "appendix" not in index.ref_blob
    assert index.ref_blob.index("leftcolumn") < index.ref_blob.index("rightcolumn")
    for line in ("Unique top margin citation", "Unique bottom margin citation"):
        assert index.matches_reference(line)
        assert ew._normalize_ref_fingerprint(line) in index.ref_lines

    with pdf.open() as doc:
        page = doc.new_page()
        page.set_rotation(rotation)
        add(page, 30, 25, "References")
        add(page, 30, 100, "Single citation without initials")
        for _ in range(3):
            doc.new_page()
        doc.save(tmp_path / "edge.pdf")
    assert ew._build_pdf_reference_index(tmp_path / "edge.pdf").matches_reference("Single citation without initials")


def test_ocr_writes_unicode_at_display_coordinates(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import pymupdf as pdf
    import rapidocr

    src = tmp_path / "rotated-scans.pdf"
    target = tmp_path / "searchable"
    target.mkdir()
    angles = [0, 90, 180, 270]
    with pdf.open() as doc:
        for rotation in angles:
            page = doc.new_page(width=300, height=600)
            pix = pdf.Pixmap(pdf.csRGB, pdf.IRect(0, 0, 60, 120), False)
            pix.clear_with(255)
            page.insert_image(page.rect, pixmap=pix)
            page.set_rotation(rotation)
        doc.save(src)
    assert ew._inspect_pdf_scan_state(src) == (4, 4, [0, 1, 2, 3])
    # 固定识别框，实际调用 PyMuPDF 渲染、写入、保存并回读每页文字和坐标。
    texts = ["科研术语中文回读", "English text", "Русский текст"]
    boxes = [[(80, y), (420, y), (420, y + 32), (80, y + 32)] for y in (100, 200, 300)]
    result = SimpleNamespace(boxes=boxes, txts=texts, scores=None)
    monkeypatch.setattr(rapidocr, "RapidOCR", lambda: lambda image: result)
    saved, count = ew._build_rapidocr_searchable_pdf(src, list(range(4)), target, dpi=144)
    assert count == 12
    with pdf.open(saved) as doc, pdf.open(src) as original:
        for page, angle in zip(doc, angles):
            assert page.rotation == angle and page.get_text().splitlines() == texts
            assert page.get_pixmap().samples == original[page.number].get_pixmap().samples
            blocks = page.get_text("dict", flags=pdf.TEXTFLAGS_DICT & ~pdf.TEXT_PRESERVE_IMAGES)["blocks"]
            lines = [line for block in blocks for line in block["lines"]]
            for i, line in enumerate(lines):
                rect = pdf.Rect(line["bbox"]) * page.rotation_matrix
                direction = pdf.Point(line["dir"]) * page.rotation_matrix - pdf.Point(0, 0) * page.rotation_matrix
                assert tuple(direction) == pytest.approx((1, 0), abs=0.01)
                assert rect.x0 == pytest.approx(40, abs=0.1)
                assert (rect.y0 + rect.y1) / 2 == pytest.approx(58 + 50 * i, abs=2)
                assert rect.x1 <= 210.1


@pytest.mark.parametrize("total, expected_rc", [(1, 1), (2, 0)])
def test_zero_line_ocr_only_stops_fully_scanned_pdf(tmp_path, monkeypatch, total, expected_rc):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import babeldoc.docvision.doclayout as layout
    import babeldoc.format.pdf.high_level as high_level
    import babeldoc.format.pdf.translation_config as configuration
    import babeldoc.translator.translator as translator

    events = []
    inputs = []
    src = tmp_path / "mixed.pdf"
    src.touch()

    async def translate(config):
        inputs.append(config.input_file)
        assert config.skip_scanned_detection and not config.ocr_workaround
        yield {"type": "finish"}

    monkeypatch.setattr(ew, "_emit", events.append)
    monkeypatch.setattr(ew, "_ensure_core_assets", AsyncMock())
    monkeypatch.setattr(ew, "_trim_cn_en_font_families", lambda: None)
    monkeypatch.setattr(ew, "_inspect_pdf_scan_state", lambda *a: (total, 1, [0]))
    monkeypatch.setattr(ew, "_build_rapidocr_searchable_pdf", lambda *a: (tmp_path / "empty.pdf", 0))
    monkeypatch.setattr(ew, "create_safe_openai_translator", lambda **kw: object())
    monkeypatch.setattr(layout.DocLayoutModel, "load_available", lambda: None)
    monkeypatch.setattr(translator, "set_translate_rate_limiter", lambda *a: None)
    monkeypatch.setattr(configuration, "TranslationConfig", SimpleNamespace)
    monkeypatch.setattr(high_level, "async_translate", translate)
    args = [str(src), "--output", str(tmp_path), "--openai-model", "local", "--translate-references"]
    assert asyncio.run(ew._run(args)) == expected_rc
    if total == 1:
        assert not inputs and events[-1]["type"] == "error"
    else:
        assert inputs == [str(src)]
        assert any("继续翻译原 PDF" in event.get("message", "") for event in events)


@pytest.fixture
def gui_app(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("PBT_DATA_DIR", str(tmp_path))
    import main_window as mw

    assert cfg_mod.get_default_config_path().parent == tmp_path
    app = mw.QApplication.instance() or mw.QApplication([])
    monkeypatch.setattr(mw.QMessageBox, "information", Mock())
    monkeypatch.setattr(mw.QMessageBox, "warning", Mock())
    monkeypatch.setattr(mw.QMessageBox, "question", Mock(return_value=mw.QMessageBox.StandardButton.Yes))
    return app


@pytest.fixture
def gui(gui_app):
    import main_window as mw
    from PySide6.QtCore import QEvent

    cfg = cfg_mod.AppConfig(bridge_enabled=False, active_profile_id="deepseek")
    cfg.active_profile().api_key = "test-private-value"
    cfg_mod.save_config(cfg)
    win = mw.MainWindow()
    try:
        yield win
    finally:
        win.close()
        gui_app.processEvents()
        win.deleteLater()
        gui_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _process_until(app, done):
    deadline = time.monotonic() + 4
    while not done():
        assert time.monotonic() < deadline, "等待 Qt 信号超时"
        app.processEvents()
        time.sleep(0.005)


def test_gui_loading_preserves_watch_key_and_reference_setting(gui_app, monkeypatch):
    import main_window as mw

    cfg = cfg_mod.AppConfig(
        bridge_enabled=False, active_profile_id="deepseek", use_mendeley_watch_dir=True,
        custom_prompt="preserve prompt", pages="1-3", keep_mono=True, skip_references=False,
    )
    cfg.active_profile().api_key = "test-key-to-preserve"
    cfg_mod.save_config(cfg)
    save = Mock(wraps=cfg_mod.save_config)
    monkeypatch.setattr(mw, "save_config", save)
    win = mw.MainWindow()
    try:
        save.assert_not_called()
        assert win.chk_mendeley_watch.isChecked() and win.chk_keep_mono.isChecked()
        assert win.edit_prof_key.text() == cfg.active_profile().api_key
        assert win.edit_custom_prompt.toPlainText() == cfg.custom_prompt
        assert not win.chk_skip_references.isChecked()
        win.chk_skip_references.setChecked(True)
        win._save_ui_to_config()
        saved = cfg_mod.load_config()
        assert saved.skip_references and saved.pages == "1-3"
        assert saved.active_profile().api_key == cfg.active_profile().api_key

        def interrupted_load():
            assert win._loading_config
            assert win._save_ui_to_config() is win.config
            raise RuntimeError("load failed")

        monkeypatch.setattr(win, "_reload_profile_combo", interrupted_load)
        with pytest.raises(RuntimeError, match="load failed"):
            win._load_config_to_ui()
        assert not win._loading_config and not win.chk_mendeley_watch.signalsBlocked()
        save.assert_called_once()
    finally:
        win.close()


def test_gui_queue_atomic_claim_exceptions_and_late_bridge_job(gui, gui_app, tmp_path, monkeypatch):
    import main_window as mw
    from shiboken6 import isValid
    from PySide6.QtCore import QEvent

    paths = [tmp_path / f"{i}.pdf" for i in range(4)]
    for path in paths:
        path.touch()
    for path in paths[:3]:
        assert gui._enqueue_pdf(path)
    assert gui._has_pending_task() and all(t.status == "等待中" for t in gui.tasks)
    calls = []

    def translate(self, source_pdf, **kwargs):
        calls.append(source_pdf)
        if len(calls) > 4:
            return mw.TranslationResult(False, cancelled=True)
        if source_pdf == paths[0]:
            raise OSError("cannot create output")
        return mw.TranslationResult(True, skipped=source_pdf == paths[1])

    monkeypatch.setattr(mw.TranslationRunner, "run_single", translate)
    gui._start_queue()
    worker = gui._worker
    assert worker.wait(3000)
    # 暂不处理 GUI 信号，快速失败、跳过也不能重复领取。
    assert calls == paths[:3] and not gui._has_pending_task()
    assert [t.status for t in gui.tasks] == ["翻译中"] * 3
    gui._on_clear_all_tasks()
    assert len(gui.tasks) == 3
    job = gui.bridge_store.create(str(paths[-1]), "late")
    gui._on_bridge_job_received(job)
    assert gui._worker is worker and gui._has_pending_task()
    _process_until(gui_app, lambda: gui._worker is None and not gui._has_pending_task())
    assert calls == paths
    assert [t.status for t in gui.tasks] == ["失败", "已跳过", "已完成", "已完成"]
    assert gui.tasks[0].error == "cannot create output"
    assert gui.history_store.stats()["total"] == 4
    assert gui.bridge_store.get(job.job_id).status == "done"
    assert gui._active_batch_config is None and gui.btn_start.isEnabled()
    assert not gui.btn_stop.isEnabled()
    gui_app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(worker)


def test_gui_queue_cancel_after_claim_and_stale_finish(gui, gui_app, tmp_path, monkeypatch):
    import main_window as mw

    gui.tasks = [mw.QueueTask(str(i), tmp_path / f"{i}.pdf", str(i)) for i in range(2)]
    worker = mw.QueueWorkerThread(gui._claim_next_pending_task, lambda: gui.config, gui)
    gui._worker = worker
    gui._active_batch_config = copy.deepcopy(gui.config)
    gui.btn_start.setEnabled(False)
    stale = mw.QueueWorkerThread(lambda: None, lambda: gui.config)
    gui._on_worker_finished(stale)
    assert gui._worker is worker and gui._active_batch_config and not gui.btn_start.isEnabled()
    assert worker._runner._cancel_event is worker._cancel_event
    worker._runner.run_single = Mock()
    worker._runner.cancel = Mock()
    finished = []
    worker.task_started.connect(lambda _: worker.stop_processing())
    worker.task_finished.connect(lambda tid, result: finished.append((tid, result)))
    worker.run()
    worker.run()  # 已中止的批次不能领取下一篇。
    worker._runner.run_single.assert_not_called()
    worker._runner.cancel.assert_called_once()
    assert len(finished) == 1 and finished[0][0] == "0" and finished[0][1].cancelled
    assert gui.tasks[1].status == "等待中"
    monkeypatch.setattr(gui, "_start_queue", Mock())
    gui._on_worker_finished(worker)
    gui_app.processEvents()
    gui._start_queue.assert_not_called()


@pytest.mark.parametrize("exit_method", ["close", "_quit_for_update"])
def test_gui_exit_detaches_and_retains_running_thread(gui, gui_app, monkeypatch, tmp_path, exit_method):
    import main_window as mw

    entered, release = threading.Event(), threading.Event()

    def translate(self, **kwargs):
        entered.set()
        release.wait(4)
        return mw.TranslationResult(False, cancelled=True)

    monkeypatch.setattr(mw.TranslationRunner, "run_single", translate)
    gui.tasks = [mw.QueueTask("id", tmp_path / "a.pdf", "a")]
    gui._start_queue()
    worker = gui._worker
    try:
        assert entered.wait(2)
        getattr(gui, exit_method)()
        assert worker.stop_requested and worker.isRunning()
        assert worker.parent() is None and worker in mw._RETAINED_THREADS
    finally:
        release.set()
        assert worker.wait(2000)
    _process_until(gui_app, lambda: gui._worker is None and worker not in mw._RETAINED_THREADS)
    assert gui.tasks[0].status == "已中止"


def test_gui_installer_gets_live_translation_pid(gui, tmp_path, monkeypatch):
    import main_window as mw
    from updater import UpdateAsset, UpdateCheckResult, UpdateInfo

    worker = mw.QueueWorkerThread(lambda: None, lambda: gui.config, gui)
    gui._worker = worker
    assert worker.active_worker_pid == 0
    proc = Mock(pid=3456)
    worker._runner._proc = proc
    proc.poll.return_value = 0
    assert worker.active_worker_pid == 0
    launch = Mock()
    monkeypatch.setattr(mw, "can_auto_install", lambda: True)
    monkeypatch.setattr(mw, "launch_installer_after_exit", launch)
    info = UpdateInfo("2.0.0", "v2.0.0", "", "", 1, UpdateAsset("test.exe", "", "a" * 64))

    def complete(dialog):
        dialog.show()
        proc.poll.return_value = None
        dl = Mock()
        dl.is_cancelled.return_value = False
        dialog._dl_worker = dl
        dialog._on_download_done(dl, dialog._download_generation, str(tmp_path / "test.exe"))

    monkeypatch.setattr(mw.UpdateDialog, "exec", complete)
    gui._on_update_checked(UpdateCheckResult(True, "1.0.0", info))
    launch.assert_called_once()
    assert launch.call_args.kwargs["worker_pid"] == 3456 and gui._shutting_down


def test_gui_exit_cancels_open_download_without_installing(gui, gui_app, tmp_path, monkeypatch):
    import main_window as mw
    from updater import UpdateAsset, UpdateCheckResult, UpdateInfo

    entered, release = threading.Event(), threading.Event()

    def download(*args, **kwargs):
        entered.set()
        release.wait(4)
        return tmp_path / "never-install.exe"

    def close_during_download(dialog):
        dialog.show()
        dialog._on_primary_clicked()
        worker = dialog._dl_worker
        try:
            assert entered.wait(2)
            gui.quit_application()
            assert worker.is_cancelled() and worker in mw._RETAINED_THREADS
            assert not dialog.isVisible()
        finally:
            release.set()
            assert worker.wait(2000)
        _process_until(gui_app, lambda: worker not in mw._RETAINED_THREADS)

    monkeypatch.setattr(mw, "can_auto_install", lambda: True)
    monkeypatch.setattr(mw, "launch_installer_after_exit", Mock())
    monkeypatch.setattr(mw, "download_update_asset", download)
    monkeypatch.setattr(mw.UpdateDialog, "exec", close_during_download)
    info = UpdateInfo("2.0.0", "v2.0.0", "", "", 1, UpdateAsset("test.exe", "", "a" * 64))
    gui._on_update_checked(UpdateCheckResult(True, "1.0.0", info))
    mw.launch_installer_after_exit.assert_not_called()
    assert gui._update_dialog is None


def test_gui_bridge_removal_duplicate_and_failed_enqueue(gui, tmp_path, monkeypatch):
    monkeypatch.setattr(gui, "_start_queue", Mock())
    path = tmp_path / "input.pdf"
    path.touch()
    store = gui.bridge_store
    jobs = [store.create(str(path), str(i)) for i in range(4)]
    for job in jobs:
        gui._on_bridge_job_received(job)
    gui._on_bridge_job_received(jobs[0])
    assert len(gui.tasks) == 4 and store.active_count() == 4
    gui.queue_table.selectRow(0)
    gui._on_remove_selected()
    removed = store.get(jobs[0].job_id)
    assert removed.status == "cancelled" and removed.message == "已从队列移除"
    running = gui._claim_next_pending_task()
    gui._on_task_started(running.task_id)
    store.update(jobs[2].job_id, status="done")
    gui._on_clear_all_tasks()
    assert gui.tasks == [running]
    assert [store.get(j.job_id).status for j in jobs] == ["cancelled", "running", "done", "cancelled"]
    path.unlink()
    missing = store.create(str(path), "missing")
    gui._on_bridge_job_received(missing)
    assert store.get(missing.job_id).status == "failed"
    assert gui._start_queue.call_count == 4 and store.active_count() == 1


def test_gui_bridge_uses_frozen_config_and_redacts_errors(gui, tmp_path):
    import main_window as mw

    batch = copy.deepcopy(gui.config)
    batch.keep_mono = True
    gui._active_batch_config = batch
    secret = batch.active_profile().api_key
    gui.config.keep_mono = False
    gui.config.active_profile().api_key = "different-key"
    for status in ("done", "failed", "cancelled"):
        path = tmp_path / f"{status}.pdf"
        path.touch()
        job = gui.bridge_store.create(str(path), status)
        assert gui._enqueue_pdf(path, bridge_job_id=job.job_id)
        task = gui._claim_next_pending_task()
        result = mw.TranslationResult(
            status == "done", cancelled=status == "cancelled",
            error="" if status == "done" else f"failed with {secret}",
        )
        gui._on_task_finished(task.task_id, result)
        saved = gui.bridge_store.get(job.job_id)
        assert saved.status == status
        if result.success:
            assert saved.attach_mono
        else:
            assert saved.error == task.error == gui.history_items[0].error == "failed with ***"


def test_gui_history_selection_by_id_and_mono_fallback(gui, tmp_path, monkeypatch):
    import main_window as mw

    opened = []
    monkeypatch.setattr(mw, "open_path_in_os", opened.append)
    mono = tmp_path / "out" / "mono.pdf"
    mono.parent.mkdir()
    mono.touch()
    store = gui.history_store
    chosen = store.add(title="original", source_pdf=tmp_path / "a.pdf",
                       dual_pdf=tmp_path / "gone.pdf", mono_pdf=mono)
    gui._refresh_history_table()
    gui.history_table.selectRow(0)
    store.add(title="new", source_pdf=tmp_path / "b.pdf")
    gui._refresh_history_table()
    assert [item.id for item in gui._selected_history_items()] == [chosen]
    assert gui.history_table.item(1, 6).text() == mono.name
    gui._on_history_double_clicked(1, 6)
    gui.btn_hist_open.click()
    gui.btn_hist_dir.click()
    assert opened == [mono, mono, mono.parent]
    store.add(title="newer", source_pdf=tmp_path / "c.pdf")
    gui.edit_history_search.setText("new")
    gui._refresh_history_table()
    assert gui.history_table.rowCount() == 2 and not gui._selected_history_items()
    gui.btn_hist_del.click()
    assert store.stats()["total"] == 3


@pytest.mark.parametrize("edit", ["edit_prof_url", "edit_prof_key", "edit_prof_env", "profile", "engine"])
def test_gui_api_discards_stale_model_and_connection_results(gui, monkeypatch, edit):
    import main_window as mw

    pending = []
    monkeypatch.setattr(threading.Thread, "start", lambda thread: pending.append(thread))
    monkeypatch.setattr(mw, "fetch_openai_models", lambda p: (True, ["stale-model"], "stale"))
    monkeypatch.setattr(mw, "test_openai_connection", lambda p: (True, "stale"))
    gui._on_detect_models()
    gui._on_test_api()
    assert not gui.btn_detect_models.isEnabled() and not gui.btn_test_api.isEnabled()
    if edit == "profile":
        gui.combo_profile.setCurrentIndex(gui.combo_profile.findData("google_free"))
        assert not gui.btn_detect_models.isEnabled()
        gui.combo_profile.setCurrentIndex(gui.combo_profile.findData("deepseek"))
    elif edit == "engine":
        gui.config.active_profile().engine_type = "anthropic"
    else:
        field = getattr(gui, edit)
        old = field.text()
        field.setText("new-value")
        field.setText(old)  # 改回同值仍要作废旧请求。
    hint, model = gui.api_status_hint.text(), gui.combo_prof_model.currentText()
    save = Mock()
    monkeypatch.setattr(mw, "save_config", save)
    for thread in reversed(pending):
        thread.run()
    assert gui.api_status_hint.text() == hint and gui.combo_prof_model.currentText() == model
    assert gui.btn_detect_models.isEnabled() and gui.btn_test_api.isEnabled()
    mw.QMessageBox.information.assert_not_called()
    mw.QMessageBox.warning.assert_not_called()
    save.assert_not_called()


def test_gui_api_only_latest_request_restores_each_button(gui, monkeypatch):
    import main_window as mw

    pending = []
    monkeypatch.setattr(threading.Thread, "start", lambda thread: pending.append(thread))
    monkeypatch.setattr(mw, "fetch_openai_models", Mock(side_effect=[
        (True, ["obsolete"], "old"), (True, ["fresh"], "new"),
    ]))
    monkeypatch.setattr(mw, "test_openai_connection", Mock(side_effect=[(True, "obsolete"), (True, "OK")]))
    for _ in range(2):
        gui._on_detect_models(silent=True)
        gui._on_test_api()
    for thread in pending[:2]:
        thread.run()
    assert not gui.btn_detect_models.isEnabled() and not gui.btn_test_api.isEnabled()
    assert gui.combo_prof_model.currentText() != "obsolete"
    mw.QMessageBox.information.assert_not_called()
    for thread in pending[2:]:
        thread.run()
    assert gui.btn_detect_models.isEnabled() and gui.btn_test_api.isEnabled()
    assert cfg_mod.load_config().active_profile().model == "fresh"
    assert gui.api_status_hint.text() == "OK"
    mw.QMessageBox.information.assert_called_once()


@pytest.mark.parametrize("fail_on_start", [False, True])
def test_gui_api_background_exceptions_restore_buttons(gui, gui_app, monkeypatch, fail_on_start):
    import main_window as mw

    def fail(profile):
        raise RuntimeError(f"network exception {profile.api_key}")

    monkeypatch.setattr(mw, "fetch_openai_models", fail)
    monkeypatch.setattr(mw, "test_openai_connection", fail)
    if fail_on_start:
        monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("cannot start")))
    gui._on_detect_models()
    gui._on_test_api()
    _process_until(gui_app, lambda: gui.btn_detect_models.isEnabled() and gui.btn_test_api.isEnabled())
    assert gui.btn_detect_models.text() == "自动检测模型"
    assert gui.btn_test_api.text() == "测试接口连通性"
    assert mw.QMessageBox.warning.call_count == 2
    for call in mw.QMessageBox.warning.call_args_list:
        assert call.args[2] == ("cannot start" if fail_on_start else "network exception ***")


def test_gui_glossary_dynamic_dir_and_atomic_import(gui, tmp_path, monkeypatch):
    import main_window as mw

    original = gui.current_glossary_path
    assert original.parent == tmp_path / "glossaries"
    monkeypatch.setenv("PBT_DATA_DIR", str(tmp_path / "other"))
    root = cfg_mod.get_default_glossary_dir()
    root.mkdir(parents=True)
    dest = root / "sample.csv"
    dest.write_bytes(b"original,entry\n")
    src = tmp_path / dest.name
    monkeypatch.setattr(mw.QFileDialog, "getOpenFileName", lambda *args: (str(src), ""))
    for invalid in (b"source,target,tgt_lng\nmissing,,zh\n", b"\xff\xfe"):
        src.write_bytes(invalid)
        gui._on_import_glossary()
        assert dest.read_bytes() == b"original,entry\n"
    assert mw.QMessageBox.warning.call_count == 2
    mw.QMessageBox.question.assert_not_called()
    src.write_text(" Engine ,引擎\nengine,重复词\n", encoding="utf-8-sig")
    with monkeypatch.context() as ctx:
        def fail_after_write(path, entries):
            assert path.parent == root and path != dest
            path.write_bytes(b"partial")
            raise OSError("disk full")

        ctx.setattr(mw, "save_glossary_csv", fail_after_write)
        gui._on_import_glossary()
    assert list(root.iterdir()) == [dest] and dest.read_bytes() == b"original,entry\n"
    gui._on_import_glossary()
    assert dest.read_text(encoding="utf-8") == "source,target,tgt_lng\nEngine,引擎,zh\n"
    assert gui.current_glossary_path == dest and gui.glossary_table.rowCount() == 1
    assert gui.glossary_list.count() == 1
    gui.glossary_table.item(0, 1).setText("发动机")
    gui._on_save_glossary()
    assert mw.load_glossary_csv(dest)[0].target == "发动机"
    gui._on_delete_glossary()
    assert not dest.exists() and original.is_file()


def test_gui_glossary_rechecks_path_before_save_and_delete(gui, tmp_path, monkeypatch):
    import main_window as mw

    outside = tmp_path / "outside.csv"
    outside.write_bytes(b"original")
    link = cfg_mod.get_default_glossary_dir() / "link.csv"
    link.write_bytes(b"original")
    # Windows 非管理员环境也可模拟选择后文件被替换成符号链接。
    is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda p: p == link or is_symlink(p))
    for path in (outside, link):
        gui.current_glossary_path = path
        gui._on_save_glossary()
        gui._on_delete_glossary()
        assert path.read_bytes() == b"original"
    assert mw.QMessageBox.warning.call_count == 4


def test_gui_spin_icons_replace_corrupt_nonempty_png(gui_app, tmp_path, monkeypatch):
    import main_window as mw

    cache = tmp_path / "ui_cache"
    cache.mkdir()
    bad = cache / "spin_up_v1.png"
    bad.write_bytes(b"corrupted image")
    replace = Mock(wraps=os.replace)
    monkeypatch.setattr(os, "replace", replace)
    paths = mw._ensure_spin_arrow_icons()
    assert Path(paths[0]) == bad and all(not mw.QPixmap(p).isNull() for p in paths)
    assert replace.call_count == 4
    for call in replace.call_args_list:
        temp, dest = call.args
        assert temp != dest and temp.parent == dest.parent == cache and not temp.exists()
    assert mw._ensure_spin_arrow_icons() == paths and replace.call_count == 4


def test_gui_zotero_exact_categories_and_library_pdf_guard(gui, tmp_path, monkeypatch):
    import main_window as mw

    opened = []
    monkeypatch.setattr(mw, "open_path_in_os", opened.append)
    pdf, invalid, missing, directory = (tmp_path / n for n in ("a.PDF", "a.exe", "b.pdf", "dir.pdf"))
    pdf.touch()
    invalid.touch()
    directory.mkdir()
    gui.zotero_papers = [
        mw.LibraryPaper("zotero", "valid", pdf, "AI", collections=("AI",)),
        mw.LibraryPaper("zotero", "do not match", pdf, "AI Safety"),
        mw.LibraryPaper("zotero", "prefer tuple", pdf, "AI", collections=("AI Safety",)),
        mw.LibraryPaper("zotero", "legacy", invalid, "Math / AI"),
        mw.LibraryPaper("zotero", "missing", missing, "AI"),
        mw.LibraryPaper("zotero", "directory", directory, "AI"),
    ]
    gui.combo_z_collection.addItem("AI")
    gui.combo_z_collection.setCurrentText("AI")
    assert gui.zotero_table.rowCount() == 4
    for row in range(gui.zotero_table.rowCount()):
        gui._on_library_table_double_clicked(gui.zotero_table, row, 1)
    assert opened == [pdf] and mw.QMessageBox.warning.call_count == 3
