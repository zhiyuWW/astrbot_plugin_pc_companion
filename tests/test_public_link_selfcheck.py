"""公网链路自检的离线判据（2026-12-10 真机缺陷回归）。

真机证据（backend.log 00:09:16）：
    [pc_main:2583] 公网链接自检没过，已关代理与隧道
    remote_error="公网链接自检没过（隧道地址的 /healthz 不可用）"
旧实现：失败分支先 kill cloudflared，而把输出读干净的 _drain 只在成功路径才挂 ⇒
stderr 整段丢弃，日志只有「自检没过」，永远定不了性是「没连上边缘 / 边缘 502 / DNS 未生效」。

本文件只测**离线可判**的三件事（不联网、不起 cloudflared、不碰 AstrBot）：
  ① classify_tunnel_output 能/不能从输出里认出致命错；
  ② health_check_backoff 的退避预算；
  ③ probe_http 显式绕开系统代理（ProxyHandler({})）且返回契约不变。
"""

from __future__ import annotations

import os
import types
import unittest
import urllib.request
from unittest import mock

from pc_plugin import pc_link, pc_main


class ClassifyTunnelOutputTest(unittest.TestCase):
    """致命错识别：只认明确的失败行，正常输出不得误判。"""

    def test_fatal_line_is_returned(self):
        fatal = "2026-12-10T00:09:16Z ERR failed to connect to edge: dial tcp: i/o timeout"
        self.assertEqual(pc_link.classify_tunnel_output([fatal]), fatal)

    def test_healthy_output_is_not_fatal(self):
        lines = [
            "INF Thank you for trying Cloudflare Tunnel.",
            "INF Requesting new quick Tunnel on trycloudflare.com...",
            "INF |  https://error-prone-words.trycloudflare.com  |",
            "INF Registered tunnel connection connIndex=0 location=HKG",
        ]
        self.assertIsNone(pc_link.classify_tunnel_output(lines))

    def test_first_fatal_line_wins(self):
        lines = [
            "INF starting",
            "ERR failed to serve tunnel: context canceled",
            "ERR context canceled",
        ]
        self.assertEqual(pc_link.classify_tunnel_output(lines),
                         "ERR failed to serve tunnel: context canceled")

    def test_blank_and_empty_are_none(self):
        self.assertIsNone(pc_link.classify_tunnel_output([]))
        self.assertIsNone(pc_link.classify_tunnel_output(["", "   "]))


class RateLimit429Test(unittest.TestCase):
    """Cloudflare quick tunnel provisioning 限流（真机 2026-12-10 cloudflared 2026.10.7）。"""

    #: 真机输出的那两行：第二行不带 ERR 前缀，旧判据整段漏判 ⇒ 被归类成
    #: 「进程退出/25s 无地址」，用户看不到 429。
    REAL_LINES = [
        "INF Requesting new quick Tunnel on trycloudflare.com...",
        "quick tunnel provisioning failed with status 429",
    ]

    def test_real_429_output_is_fatal_and_rate_limited(self):
        fatal = pc_link.classify_tunnel_output(self.REAL_LINES)
        self.assertEqual(fatal, self.REAL_LINES[1])  # 必须被认出是致命错（无 ERR 前缀）
        self.assertEqual(pc_link.provision_status_code(fatal), 429)
        self.assertTrue(pc_link.is_rate_limited(fatal))

    def test_non_429_fatal_lines_are_not_misjudged(self):
        cases = {
            "ERR failed to connect to edge: dial tcp: i/o timeout": 0,
            "ERR failed to serve tunnel: context canceled": 0,
            "quick tunnel provisioning failed with status 503": 503,
            "INF Requesting new quick Tunnel on trycloudflare.com...": 0,
            "INF |  https://error-prone-words.trycloudflare.com  |": 0,
        }
        for line, code in cases.items():
            with self.subTest(line=line):
                self.assertEqual(pc_link.provision_status_code(line), code)
                self.assertFalse(pc_link.is_rate_limited(line))

    def test_blank_reason_is_not_rate_limited(self):
        for blank in ("", "   ", None):
            with self.subTest(blank=blank):
                self.assertFalse(pc_link.is_rate_limited(blank))


class HealthCheckBackoffTest(unittest.TestCase):
    """退避表：替换旧 6s 预热 + 40s 硬预算，总预算约 90s。"""

    def test_backoff_table_and_budget(self):
        waits = pc_link.health_check_backoff()
        self.assertEqual(waits, [5, 10, 20, 30])
        # 65s 退避 + 前方最多 25s 等隧道地址 ≈ 90s（旧实现 6s + 40s = 46s）
        self.assertEqual(sum(waits) + 25, 90)

    def test_backoff_returns_fresh_list(self):
        waits = pc_link.health_check_backoff()
        waits.append(999)
        self.assertEqual(pc_link.health_check_backoff(), [5, 10, 20, 30])


class ProbeDirectTest(unittest.TestCase):
    """探测显式直连：系统代理（若存在）不得影响 /healthz 判定。"""

    def test_direct_opener_suppresses_env_proxy(self):
        """env 里设了代理时：默认 opener 会带一个激活的 ProxyHandler，直连 opener 没有。

        ProxyHandler({}) 不注册任何 *_open 钩子，所以它根本不会进 handler 链 ——
        这正是「探测不受系统代理影响」的机制。旧实现用 urlopen（默认 opener），
        这里会看到 env 代理被挂上去。
        """
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9",
                                          "https_proxy": "http://127.0.0.1:9"}):
            default_handlers = [h for h in urllib.request.build_opener().handlers
                                if isinstance(h, urllib.request.ProxyHandler)]
            direct_handlers = [h for h in pc_link.build_direct_opener().handlers
                               if isinstance(h, urllib.request.ProxyHandler)]
        self.assertEqual(len(default_handlers), 1)  # 前提：env 代理确实会生效
        self.assertEqual(default_handlers[0].proxies["http"], "http://127.0.0.1:9")
        self.assertEqual(direct_handlers, [])  # 直连 opener：代理钩子整条摘掉

    def test_probe_http_uses_the_direct_opener(self):
        seen = {}

        class _Resp:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        class _Opener:
            def open(self, url, timeout=None):
                seen["url"] = url
                return _Resp()

        with mock.patch.object(pc_link, "_PROBE_OPENER", _Opener()):
            self.assertEqual(pc_link.probe_http("http://127.0.0.1:1/healthz", 0.1), 204)
        self.assertEqual(seen["url"], "http://127.0.0.1:1/healthz")

    def test_probe_http_keeps_zero_on_error(self):
        class _Boom:
            def open(self, url, timeout=None):
                raise OSError("no route to host")

        with mock.patch.object(pc_link, "_PROBE_OPENER", _Boom()):
            self.assertEqual(pc_link.probe_http("http://127.0.0.1:1/healthz", 0.1), 0)


class RedactTunnelLinesTest(unittest.TestCase):
    """失败日志脱敏：一次性口令码只留前 8 位。"""

    def test_one_time_code_is_redacted(self):
        code = "0123456789abcdef0123456789abcdef"
        line = "ERR url=http://127.0.0.1:58091/p/" + code
        shown = pc_link.redact_tunnel_lines([line])[0]
        self.assertNotIn(code, shown)
        self.assertIn("/p/01234567…", shown)


class PublicBaseUrlTest(unittest.TestCase):
    """外部隧道模式的公网基址校验（纯函数，离线可判）。"""

    def test_valid_base_urls_are_normalized(self):
        cases = {
            "https://pc.example.com": "https://pc.example.com",
            "https://pc.example.com/": "https://pc.example.com",
            "http://1.2.3.4:8080/": "http://1.2.3.4:8080",
            "  https://pc.example.com  ": "https://pc.example.com",
            "": "",
            None: "",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(pc_link.normalize_public_base_url(raw), (expected, ""))

    def test_invalid_base_urls_are_rejected(self):
        # 非 http(s) / 带路径 / 带查询串 / 带片段 / 带用户信息 —— 全部必须拒绝
        for raw in ("pc.example.com", "ftp://pc.example.com", "https://pc.example.com/foo",
                    "https://pc.example.com/?x=1", "https://pc.example.com/#frag",
                    "https://user:pass@pc.example.com"):
            with self.subTest(raw=raw):
                base, err = pc_link.normalize_public_base_url(raw)
                self.assertEqual(base, "")
                self.assertTrue(err)


class _FakePlugin:
    """只装配 _public_link 需要的成员：反代/子进程全部伪造，不碰网络与 cloudflared。"""

    def __init__(self, cfg_values=None, proxy_result="ok"):
        self.cfg = cfg_values or {}
        self.tunnel = None
        self._tasks = set()
        self._last_public_error = ""
        self._public_cooldown_until = 0.0
        self._proxy_result = proxy_result
        self.calls = {"start_proxy": [], "public_fail": [], "spawn": 0}
        # 真实方法直接绑到假对象上：测的是 pc_main 的分支逻辑，不是重新实现一遍。
        self._cfg_read = types.MethodType(pc_main.PCControlPlugin._cfg_read, self)
        self._public_link = types.MethodType(pc_main.PCControlPlugin._public_link, self)
        self._public_link_external = types.MethodType(
            pc_main.PCControlPlugin._public_link_external, self)

    async def _start_proxy(self, port, code_ttl, listen=None, lan_ttl=0):
        self.calls["start_proxy"].append(
            {"port": port, "code_ttl": code_ttl, "listen": listen})
        if self._proxy_result is None:  # 模拟固定端口被占用 / 绑定失败
            return None
        if self._proxy_result == "wrong-port":
            return (object(), 9999, "b" * 32, None)
        return (object(), listen if listen else 54321, "a" * 32, None)

    async def _public_fail(self, cproc, pproc, tlog, headline, status=0, fatal=None):
        self.calls["public_fail"].append(headline)
        return None

    def _kill_proc(self, proc):
        pass

    def _pc_spawn(self, coro):
        self.calls["spawn"] += 1
        coro.close()  # 不真调度后台任务，避免未 await 的协程告警

    async def _drain(self, proc):
        pass

    async def _tunnel_expire(self, ttl):
        pass

    def _close_tunnel(self):
        self.tunnel = None


def _external_cfg(base_url, port=18779):
    return {"remote": {"public_base_url": base_url, "public_proxy_port": port}}


class ExternalTunnelModeTest(unittest.IsolatedAsyncioTestCase):
    """外部隧道模式（2026-12-10）：固定端口 + 配置公网基址，不启 cloudflared。"""

    def _no_cloudflared(self):
        return mock.patch.object(
            pc_link, "find_cloudflared",
            side_effect=AssertionError("外部隧道模式不得探测/启动 cloudflared"))

    async def test_base_url_mode_composes_link_and_skips_cloudflared(self):
        fake = _FakePlugin(_external_cfg("https://pc.example.com/"))
        with self._no_cloudflared(), mock.patch(
                "asyncio.create_subprocess_exec",
                side_effect=AssertionError("外部隧道模式不得起 cloudflared 子进程")):
            link = await fake._public_link(8765, 2)
        self.assertEqual(link, "https://pc.example.com/p/" + "a" * 32)  # 尾部 / 已去掉
        self.assertEqual(fake.calls["start_proxy"],
                         [{"port": 8765, "code_ttl": 120, "listen": 18779}])
        self.assertEqual(fake.calls["public_fail"], [])
        self.assertEqual(fake.tunnel["url"], "https://pc.example.com")

    async def test_invalid_base_url_fails_without_fallback(self):
        for bad in ("pc.example.com", "ftp://pc.example.com",
                    "https://pc.example.com/foo", "https://pc.example.com/?x=1"):
            with self.subTest(bad=bad):
                fake = _FakePlugin(_external_cfg(bad))
                with self._no_cloudflared():
                    link = await fake._public_link(8765, 2)
                self.assertIsNone(link)
                self.assertTrue(fake.calls["public_fail"])
                self.assertIn("非法", fake._last_public_error)
                self.assertEqual(fake.calls["start_proxy"], [])  # 不得回落到临时端口

    async def test_fixed_port_bind_failure_fails_without_fallback(self):
        fake = _FakePlugin(_external_cfg("https://pc.example.com"), proxy_result=None)
        with self._no_cloudflared():
            link = await fake._public_link(8765, 2)
        self.assertIsNone(link)
        self.assertTrue(fake.calls["public_fail"])
        self.assertIn("18779", fake._last_public_error)  # 指出是固定端口起不来
        self.assertIn("端口被占用或绑定失败", fake._last_public_error)

    async def test_proxy_listening_on_wrong_port_is_rejected(self):
        fake = _FakePlugin(_external_cfg("https://pc.example.com"), proxy_result="wrong-port")
        with self._no_cloudflared():
            link = await fake._public_link(8765, 2)
        self.assertIsNone(link)
        self.assertTrue(fake.calls["public_fail"])
        self.assertIn("不一致", fake._last_public_error)

    async def test_unset_base_url_keeps_cloudflared_path(self):
        fake = _FakePlugin({})
        with mock.patch.object(pc_link, "find_cloudflared", return_value=None):
            link = await fake._public_link(8765, 2)
        self.assertIsNone(link)
        self.assertIn("找不到 cloudflared", fake._last_public_error)
        # 老路径：反代用临时端口（listen=None → 由 find_free_port 分配），不是固定端口
        self.assertEqual(fake.calls["start_proxy"],
                         [{"port": 8765, "code_ttl": 120, "listen": None}])


if __name__ == "__main__":
    unittest.main()
