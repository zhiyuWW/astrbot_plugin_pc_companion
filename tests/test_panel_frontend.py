"""面板前端接线回归测试。

背景：P3 交付了配置后端（GET/POST /panel/config），但前端 app.js / index.html
对 panel/config 的引用为 0 —— 面板上根本没有「配置」入口。本测试锁死这条接线，
防止后端路由存在、前端却调不到的情况再次出现。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML = ROOT / "views" / "panel" / "index.html"
JS = ROOT / "views" / "panel" / "app.js"


class PanelFrontendWiringTest(unittest.TestCase):
    def setUp(self):
        self.assertTrue(HTML.is_file(), "缺少 " + str(HTML))
        self.assertTrue(JS.is_file(), "缺少 " + str(JS))
        self.html = HTML.read_text(encoding="utf-8")
        self.js = JS.read_text(encoding="utf-8")

    def test_config_page_entry_exists(self):
        """页面里必须有「配置」入口和承载容器。"""
        for marker in (
            'id="page-btn-config"',
            'id="page-btn-data"',
            'id="page-config"',
            'id="config-form"',
            'id="config-save"',
            'id="config-reload"',
            'id="config-meta"',
            'id="config-status"',
            'id="config-error"',
        ):
            self.assertIn(marker, self.html, "index.html 缺少 " + marker)

    def test_config_page_is_hidden_until_clicked(self):
        """配置页默认隐藏，避免首屏就发配置请求。"""
        block = re.search(r'<div id="page-config"[^>]*>', self.html)
        self.assertIsNotNone(block)
        self.assertIn("hidden", block.group(0))

    def test_js_calls_config_endpoints(self):
        """前端必须真的调这两个路由，且与后端常量一致。"""
        from pc_plugin import panel_config_api

        get_rel = panel_config_api.ROUTE_CONFIG.split("/panel/", 1)[1]
        save_rel = panel_config_api.ROUTE_CONFIG_SAVE.split("/panel/", 1)[1]
        self.assertEqual(get_rel, "config")
        self.assertEqual(save_rel, "config/save")
        self.assertIn('"panel/' + get_rel + '"', self.js, "app.js 没有 GET panel/config")
        self.assertIn('"panel/' + save_rel + '"', self.js, "app.js 没有 POST panel/config/save")

    def test_js_uses_post_for_save(self):
        """保存必须走 apiPost，且请求体是 {values: {...}}（后端契约）。"""
        self.assertIn("apiPost", self.js)
        self.assertRegex(self.js, r"\{ values: [A-Za-z0-9_.]+ \}")
        self.assertIn("collectValues", self.js)

    def test_js_renders_all_schema_field_types(self):
        """schema 的 7 种标量类型都要渲染分支，避免出现无法编辑的字段。"""
        for ftype in ("bool", "int", "float", "string", "text", "list", "object"):
            self.assertIn('"' + ftype + '"', self.js, "app.js 缺少类型 " + ftype + " 的渲染分支")

    def test_handles_secret_and_options(self):
        """敏感项留空不修改、下拉框优先用 options。"""
        self.assertIn('data-secret', self.js)
        self.assertIn("field.options", self.js)

    def test_surfaces_field_level_errors(self):
        """后端 invalid_values 带 data.errors，前端要能标红到具体字段。"""
        self.assertIn("markFieldError", self.js)
        self.assertIn("error.data", self.js)

    def test_panel_stays_offline(self):
        """面板是离线页面，不得引用外部域名/资源。"""
        for name, text in (("index.html", self.html), ("app.js", self.js)):
            self.assertNotRegex(text, r"https?://", name + " 出现了外部 URL")
            self.assertNotIn("cdn.", text, name + " 引用了 CDN")

    def test_script_tag_points_to_local_app_js(self):
        self.assertIn('<script src="app.js"></script>', self.html)


if __name__ == "__main__":
    unittest.main()
