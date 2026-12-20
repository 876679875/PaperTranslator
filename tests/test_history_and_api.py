"""新增主流 API 服务商预设、Anthropic/思考强度透传与翻译历史 SQLite 持久化单元测试。"""

from __future__ import annotations

import os
import sys
import urllib.request
from pathlib import Path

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

        # 3. 思考强度与超时控件在保存后落盘至临时配置
        r_idx = win.combo_reasoning_effort.findData("none")
        win.combo_reasoning_effort.setCurrentIndex(r_idx)
        win.spin_timeout.setValue(135)
        saved = win._save_ui_to_config()
        assert saved.active_profile().reasoning_effort == "none"
        assert saved.active_profile().timeout == 135
        assert (tmp_path / "config.json").is_file()

        # 4. 任务完成后自动写入翻译历史并支持按 ID 查询与重入队列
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

        # 选中历史记录并点击重新加入队列
        win.history_table.selectRow(0)
        before_q = len(win.tasks)
        win._on_history_requeue()
        assert len(win.tasks) == before_q + 1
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

