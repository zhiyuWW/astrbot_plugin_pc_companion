"""收尾轮回归测试：协程 await、面板取值链路、P0 文案残留。

三个真实缺陷各锁一条：
1. main.py 的 terminate 同步调用 async 的 PCControlPlugin._stop_pc_control
   → "coroutine was never awaited" 且子进程/后台 task 从不被清理；
2. 面板前端 unwrap 把「页面桥接已剥过一层」的概览数据再剥一层
   → 概览本体的 data 字段被当成信封，plugin/enabled/port/screen 全丢；
3. 端口/屏幕探测失败时 reason 为空，面板只能显示 unknown。
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import types
import unittest
import warnings
from pathlib import Path
from unittest import mock

from pc_plugin import panel_api

ROOT = Path(__file__).resolve().parent.parent
APP_JS = ROOT / "views" / "panel" / "app.js"
METADATA = ROOT / "metadata.yaml"
MAIN_PY = ROOT / "main.py"


class _FakePort:
    """端口替身：记录 close，manifest 可配置为抛错。"""

    def __init__(self, manifest=None, error=None):
        self.closed = False
        self._manifest = manifest or {
            "provider_id": "pc_companion.native",
            "generation": "g1",
            "tools": [{"action": "pc_screen"}],
        }
        self._error = error

    def close(self):
        self.closed = True

    def manifest(self):
        if self._error is not None:
            raise self._error
        return self._manifest


class TerminateAwaitsAsyncStopTest(unittest.TestCase):
    """修复点：terminate 必须 await _stop_pc_control（pc_main.py:3569 是 async）。"""

    def _make_star(self, stopper):
        import main

        plugin = types.SimpleNamespace()
        plugin._stop_pc_control = stopper
        port = _FakePort()
        star = object.__new__(main.PcCompanionStar)  # 不跑 __init__，避免碰真实数据根
        star._pc_plugin = plugin
        star.extension_api = types.SimpleNamespace(companion_v2_native=lambda: port)
        return star, port

    def test_async_stopper_is_awaited(self):
        calls = []

        async def _stop():
            calls.append("stopped")

        star, port = self._make_star(_stop)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            asyncio.run(star.terminate())
        self.assertEqual(calls, ["stopped"], "async 收尾函数没有被 await 执行")
        self.assertTrue(port.closed, "端口未关闭")
        leaked = [item for item in caught if "never awaited" in str(item.message)]
        self.assertEqual(leaked, [], "仍存在 coroutine never awaited 警告")

    def test_sync_stopper_still_supported(self):
        calls = []

        def _stop():
            calls.append("stopped")

        star, port = self._make_star(_stop)
        asyncio.run(star.terminate())
        self.assertEqual(calls, ["stopped"])
        self.assertTrue(port.closed)


class OverviewReasonTest(unittest.TestCase):
    """修复点：拿不到数据时 reason 必须是具体值，不能留空让前端显示 unknown。"""

    def _service(self, **kwargs):
        return panel_api.PanelService(version="0.1.0", config={}, **kwargs)

    def test_port_manifest_error_reason_is_specific(self):
        service = self._service(port=_FakePort(error=ValueError("provider is closed")))
        status = service.overview()["port"]
        self.assertFalse(status["available"])
        self.assertEqual(status["reason"], "manifest_error:ValueError")
        self.assertIn("closed", status["detail"])

    def test_port_manifest_invalid_shape(self):
        service = self._service(port=_FakePort(manifest=["not-a-dict"]))
        self.assertEqual(service.overview()["port"]["reason"], "manifest_invalid")

    def test_screen_probe_without_reason_gets_explicit_one(self):
        service = self._service(screen_probe=lambda: {"available": False, "platform": "darwin"})
        self.assertEqual(service.overview()["screen"]["reason"], "probe_unspecified")

    def test_screen_probe_exception_reason_is_specific(self):
        def _boom():
            raise RuntimeError("boom")

        service = self._service(screen_probe=_boom)
        self.assertEqual(service.overview()["screen"]["reason"], "probe_failed:RuntimeError")

    def test_overview_fallback_has_reasons(self):
        service = self._service()
        with mock.patch.object(panel_api, "read_audit_rows", side_effect=OSError("boom")):
            overview = service.overview()
        self.assertEqual(overview["port"]["reason"], "overview_error")
        self.assertEqual(overview["screen"]["reason"], "overview_error")


class PanelBridgeUnwrapTest(unittest.TestCase):
    """修复点：页面桥接已剥掉外层信封，iframe 拿到的就是 data 本体。

    AstrBot 父页面处理 api:get 时取 a.data.data ?? a.data（webui PluginViewFrame），
    所以 app.js 的 unwrap 不能再按「有 data 字段就剥一层」判断 —— 概览本体自己就有
    data(root/audit/shots)，误剥会让 plugin/enabled/port/screen 全部丢失。
    """

    NODE_SCRIPT = r"""
const fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const start = src.indexOf('function unwrap(response)');
if (start < 0) { throw new Error('app.js 中找不到 unwrap()'); }
let depth = 0, end = -1;
for (let i = src.indexOf('{', start); i < src.length; i++) {
  const ch = src[i];
  if (ch === '{') depth++;
  else if (ch === '}') { depth--; if (depth === 0) { end = i + 1; break; } }
}
const unwrap = (0, eval)('(' + src.slice(start, end) + ')');
const payload = {
  plugin: { name: 'astrbot_plugin_pc_companion', version: '0.1.0' },
  enabled: true,
  port: { available: true, provider_id: 'pc_companion.native', tools: 12 },
  screen: { available: true, platform: 'darwin' },
  tasks: { running: 0, source: 'jobs_dir' },
  data: { root: '/tmp/x', audit: { count: 3 }, shots: { count: 1 } },
  generated_at: '2026-12-09T00:00:00+0800'
};
const out = unwrap(payload);
if (out !== payload) {
  throw new Error('概览本体被多剥了一层: ' + JSON.stringify(out));
}
if (unwrap(payload).plugin.version !== '0.1.0' || unwrap(payload).enabled !== true) {
  throw new Error('关键字段丢失');
}
const envelope = { status: 'ok', data: payload };
if (unwrap(envelope) !== payload) { throw new Error('旧格式信封未被剥开'); }
let threw = false;
try { unwrap({ status: 'error', code: 'not_admin', message: 'x', data: {} }); }
catch (e) { threw = e.code === 'not_admin'; }
if (!threw) { throw new Error('error 信封没有抛出带 code 的错误'); }
console.log('ok');
"""

    def test_unwrap_keeps_host_payload_intact(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node 不可用，跳过前端行为回归")
        proc = subprocess.run(
            [node, "-e", self.NODE_SCRIPT, str(APP_JS)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ok", proc.stdout)


class MetadataCopyTest(unittest.TestCase):
    """修复点：P0 时代文案（含阶段标记）不得留在 metadata / register。"""

    def test_metadata_desc_and_register_desc_match(self):
        text = METADATA.read_text(encoding="utf-8")
        desc = ""
        for line in text.splitlines():
            if line.startswith("desc:"):
                desc = line.split(":", 1)[1].strip()
        self.assertTrue(desc)
        self.assertNotIn("P0", desc)
        self.assertNotIn("P4b", desc)
        self.assertIn("电脑操作", desc)
        self.assertIn(desc, MAIN_PY.read_text(encoding="utf-8"),
                      "main.py 的 @register desc 与 metadata.yaml 不一致")

    def test_no_phase_marker_in_register_title(self):
        source = MAIN_PY.read_text(encoding="utf-8")
        self.assertNotIn("我来帮你实现AGI（P4b）", source)


if __name__ == "__main__":
    unittest.main()
