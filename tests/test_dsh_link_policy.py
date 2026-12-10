"""问题③④离线单测：链接发送形态单选 / 各自独立成败，DSH 工作空间 fail-closed 与文件边界 argv。

问题③（发链接可单选）：pc_plugin/dsh_link_policy.py 是纯 stdlib 模块，这里覆盖
local / remote / both / 公网关闭时 local 仍发出 / dsh 未运行时先调起再发（顺序断言）。
问题④（会话只能在工作空间内）：pc_core/dsh_task.py 的 prepare/make_cwd/build_argv，
覆盖不存在 / 非目录 / 相对路径拒绝建会话、合法工作空间时 cwd 落在其下、
默认受限 argv 含 --permission-mode workspace-write 与 --add-dir <workspace_dir>。

全部离线：不真起 DSH、不发消息、不调起 App。
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from pc_core import dsh_task
from pc_plugin import cfg, dsh_link_policy

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL = "http://192.168.1.10:43111/p/deadbeefcafe"
PUBLIC = "https://example.trycloudflare.com/p/deadbeefcafe"


class LinkModeTest(unittest.TestCase):
    """问题③：both / local / remote 各自独立生成，公网关闭不连带局域网。"""

    def test_local_only(self):
        p = dsh_link_policy.plan("local", True)
        self.assertEqual(p["mode"], "local")
        self.assertTrue(p["want_local"])
        self.assertFalse(p["want_remote"])
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan")
        self.assertEqual(pieces[0], dsh_link_policy.GREETING_OK)  # 一句很短招呼
        self.assertEqual(pieces[1], LOCAL)                        # 链接单独一条
        out = dsh_link_policy.outcome(mode="local", local_link=LOCAL, delivered=True)
        self.assertTrue(out["ok"])
        self.assertTrue(out["local"])
        self.assertFalse(out["remote"])

    def test_remote_only(self):
        p = dsh_link_policy.plan("remote", True)
        self.assertFalse(p["want_local"])
        self.assertTrue(p["want_remote"])
        pieces = dsh_link_policy.messages(public_link=PUBLIC)
        self.assertEqual(pieces[0], dsh_link_policy.GREETING_OK)
        self.assertEqual(pieces[1], PUBLIC)
        out = dsh_link_policy.outcome(mode="remote", public_link=PUBLIC, delivered=True)
        self.assertTrue(out["ok"])
        self.assertFalse(out["local"])
        self.assertTrue(out["remote"])
        self.assertEqual(out["mode"], "remote")

    def test_both(self):
        p = dsh_link_policy.plan("both", True)
        self.assertTrue(p["want_local"])
        self.assertTrue(p["want_remote"])
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan",
                                          public_link=PUBLIC)
        self.assertEqual(pieces, [dsh_link_policy.GREETING_OK, LOCAL, PUBLIC])
        out = dsh_link_policy.outcome(mode="both", local_link=LOCAL, public_link=PUBLIC)
        self.assertTrue(out["ok"])
        self.assertTrue(out["local"])
        self.assertTrue(out["remote"])

    def test_public_off_local_still_sent(self):
        """旧缺陷：公网关闭时连局域网链接也发不出（delivered=bool(public) and send）。"""
        p = dsh_link_policy.plan("both", False)
        self.assertTrue(p["want_local"])
        self.assertFalse(p["want_remote"])
        self.assertIn("关闭", p["remote_reason"])
        errors = {"remote": p["remote_reason"]}
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="lan", errors=errors)
        self.assertEqual(pieces[1], LOCAL)                             # 局域网链接照样发
        self.assertEqual(pieces[0], dsh_link_policy.GREETING_LAN_ONLY)  # 只一句最短原因
        out = dsh_link_policy.outcome(mode="both", local_link=LOCAL, errors=errors,
                                      delivered=True)
        self.assertTrue(out["ok"])
        self.assertTrue(out["delivered"])
        self.assertTrue(out["local"])
        self.assertFalse(out["remote"])
        self.assertIn("remote_error", out)

    def test_invalid_mode_falls_back_to_both(self):
        for raw in ("", None, "  ", "weird", "BOTH "):
            self.assertEqual(dsh_link_policy.normalize_mode(raw), "both", raw)
        self.assertEqual(dsh_link_policy.normalize_mode("local"), "local")

    def test_partial_failure_does_not_block_other_kind(self):
        """remote 没建成但 local 成功 ⇒ 成功发出 local，并独立上报 remote 原因。"""
        errors = {"remote": "公网隧道没建成（cloudflared 未就绪或自检没过）"}
        pieces = dsh_link_policy.messages(local_link=LOCAL, local_kind="loopback",
                                          errors=errors)
        self.assertEqual(pieces[1], LOCAL)
        self.assertEqual(pieces[0], dsh_link_policy.GREETING_LOOPBACK)
        out = dsh_link_policy.outcome(mode="both", local_link=LOCAL, errors=errors)
        self.assertTrue(out["ok"])
        self.assertEqual(out["local_error"] if "local_error" in out else "", "")


class EnsureReadyTest(unittest.TestCase):
    """问题③：dsh 未运行时先调起、等就绪，链接必须在就绪后才生成/发送。"""

    @staticmethod
    def _run(coro):
        return asyncio.run(coro)

    def test_launch_then_ready_then_send(self):
        order = []

        async def alive():
            order.append("alive")
            return False

        async def start_app():
            order.append("start")
            return True, ""

        async def wait_ready():
            order.append("wait")
            return True

        async def send_link():
            order.append("send")
            return True

        async def flow():
            launched, ok, note = await dsh_link_policy.ensure_ready(
                alive=alive, start_app=start_app, wait_ready=wait_ready)
            self.assertTrue(launched)
            self.assertTrue(ok)
            self.assertEqual(note, "")
            if ok:  # 调用方契约：只有 ensure_ready 说就绪，才允许生成/发送链接
                await send_link()

        self._run(flow())
        self.assertEqual(order, ["alive", "start", "wait", "send"])
        self.assertLess(order.index("wait"), order.index("send"))

    def test_already_alive_skips_launch(self):
        started = []

        async def alive():
            return True

        async def start_app():
            started.append(1)
            return True, ""

        async def wait_ready():
            return True

        launched, ok, note = self._run(dsh_link_policy.ensure_ready(
            alive=alive, start_app=start_app, wait_ready=wait_ready))
        self.assertFalse(launched)
        self.assertTrue(ok)
        self.assertEqual(note, "")
        self.assertEqual(started, [])

    def test_wait_timeout_reports_not_ready(self):
        async def alive():
            return False

        async def start_app():
            return True, ""

        async def wait_ready():
            return False

        launched, ok, note = self._run(dsh_link_policy.ensure_ready(
            alive=alive, start_app=start_app, wait_ready=wait_ready))
        self.assertTrue(launched)
        self.assertFalse(ok)
        self.assertIn("没就绪", note)


class WorkspaceGuardTest(unittest.TestCase):
    """问题④：工作空间不存在 / 非目录 / 相对路径一律拒绝建会话（fail-closed）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.cli = os.path.join(self.ws, "dsh-fake")
        Path(self.cli).write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.cli, 0o755)

    def _prepare(self, workspace, **kw):
        args = dict(probe=lambda: {"ids": []}, full_access=False)
        args.update(kw)
        from unittest import mock

        with mock.patch.object(dsh_task, "find_cli", return_value=self.cli):
            return dsh_task.prepare("写一个测试", workspace, "sk-test", **args)

    def test_missing_workspace_rejected(self):
        missing = os.path.join(self.ws, "does-not-exist")
        prep = self._prepare(missing)
        self.assertFalse(prep["ok"])
        self.assertEqual(prep["error"], "WORKSPACE_NOT_FOUND")
        self.assertEqual(prep["argv"], [])
        self.assertIn("WORKSPACE_NOT_FOUND", dsh_task.ERROR_HINTS)

    def test_non_directory_workspace_rejected(self):
        a_file = os.path.join(self.ws, "plain.txt")
        Path(a_file).write_text("x", encoding="utf-8")
        prep = self._prepare(a_file)
        self.assertFalse(prep["ok"])
        self.assertEqual(prep["error"], "WORKSPACE_NOT_DIR")

    def test_relative_workspace_rejected(self):
        prep = self._prepare("relative/workspace")
        self.assertFalse(prep["ok"])
        self.assertEqual(prep["error"], "WORKSPACE_NOT_ABSOLUTE")

    def test_valid_workspace_cwd_under_it(self):
        prep = self._prepare(self.ws)
        self.assertTrue(prep["ok"], prep)
        root = os.path.join(os.path.realpath(self.ws), dsh_task.WS_SUBDIR) + os.sep
        cwd = os.path.realpath(prep["cwd"])
        self.assertTrue(cwd.startswith(root), cwd)
        self.assertTrue(os.path.isdir(cwd))
        # 每次会话仍是唯一子目录
        prep2 = self._prepare(self.ws)
        self.assertNotEqual(prep["cwd"], prep2["cwd"])

    def test_make_cwd_rejects_missing_workspace(self):
        with self.assertRaises(ValueError):
            dsh_task.make_cwd(os.path.join(self.ws, "nope"))


class FileBoundaryArgvTest(unittest.TestCase):
    """问题④：默认受限 argv = workspace-write + --add-dir <workspace_dir>；显式开关才退回。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.cli = os.path.join(self.ws, "dsh-fake")
        Path(self.cli).write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.cli, 0o755)
        self.ws_real = os.path.realpath(self.ws)

    def _prepare(self, **kw):
        from unittest import mock

        args = dict(probe=lambda: {"ids": []})
        args.update(kw)
        with mock.patch.object(dsh_task, "find_cli", return_value=self.cli):
            return dsh_task.prepare("写一个测试", self.ws, "sk-test", **args)

    def test_restricted_argv_has_workspace_write_and_add_dir(self):
        prep = self._prepare(full_access=False)
        self.assertTrue(prep["ok"], prep)
        argv = prep["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "workspace-write")
        self.assertIn("--add-dir", argv)
        self.assertEqual(argv[argv.index("--add-dir") + 1], self.ws_real)

    def test_full_access_switch_restores_danger_full_access(self):
        prep = self._prepare(full_access=True)
        argv = prep["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "danger-full-access")
        self.assertNotIn("--add-dir", argv)

    def test_default_is_restricted(self):
        # 问题④：默认行为必须是受限 —— 配置默认 full_access=False，schema 同步
        self.assertIs(cfg.DEFAULTS["advanced.dsh.full_access"], False)
        schema = json.loads((REPO_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertIs(schema["advanced"]["items"]["dsh"]["items"]["full_access"]["default"], False)
        # 新增工作空间键：默认就是用户指定的绝对路径
        self.assertEqual(cfg.DEFAULTS["advanced.dsh.workspace_dir"],
                         "~/Documents/AstrBot工作区")
        self.assertEqual(schema["advanced"]["items"]["dsh"]["items"]["workspace_dir"]["default"],
                         "~/Documents/AstrBot工作区")


if __name__ == "__main__":
    unittest.main()
