"""DSH 会话创建参数（工作区 / 完全访问 / PTC / 子代理团队）离线单测。

不真起 DSH：用 monkeypatch 拦截命令拼装（find_cli / 联网探测），只断言 argv 与 cwd。
对照 headless CLI 选项规范验证 argv 组装与顺序。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pc_core import dsh_task
from pc_plugin import cfg

REPO_ROOT = Path(__file__).resolve().parent.parent


class WorkspaceTest(unittest.TestCase):
    """① 工作区路径取自配置；② 为空时回落；③ 三开关默认值。"""

    def tearDown(self):
        cfg.reset()

    def test_workspace_from_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg.reset()
            cfg.load({"advanced": {"dsh": {"workspace": tmp}}})
            self.assertEqual(cfg.get("advanced.dsh.workspace"), tmp)
            ws, fallback = dsh_task.resolve_workspace(cfg.get("advanced.dsh.workspace"))
            self.assertEqual(ws, os.path.abspath(tmp))
            self.assertFalse(fallback)

    def test_empty_workspace_falls_back(self):
        default = os.path.abspath(os.path.expanduser(dsh_task.DEFAULT_WORKSPACE))
        for empty in ("", None, "   "):
            ws, fallback = dsh_task.resolve_workspace(empty)
            self.assertEqual(ws, default)
            self.assertTrue(fallback)

    def test_three_switches_defaults(self):
        # 问题④（2026-12-09）：完全访问是「显式退回」开关，默认关 = 默认受限；
        # PTC / 子代理团队仍默认开。
        self.assertIs(cfg.DEFAULTS["advanced.dsh.full_access"], False)
        self.assertIs(cfg.DEFAULTS["advanced.dsh.ptc"], True)
        self.assertIs(cfg.DEFAULTS["advanced.dsh.agent_teams"], True)

    def test_schema_and_cfg_agree(self):
        schema = json.loads((REPO_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        items = schema["advanced"]["items"]["dsh"]["items"]
        for leaf in ("full_access", "ptc", "agent_teams"):
            self.assertIs(items[leaf]["default"], cfg.DEFAULTS["advanced.dsh." + leaf])

    def test_pc_main_uses_configured_workspace_key(self):
        # 接线：主键 advanced.dsh.workspace_dir，另有 advanced.dsh.workspace 兜底
        src = (REPO_ROOT / "pc_plugin" / "pc_main.py").read_text(encoding="utf-8")
        self.assertIn('"advanced.dsh.workspace_dir"', src)
        self.assertIn('"advanced.dsh.workspace"', src)
        self.assertIn('"advanced.dsh.full_access"', src)
        self.assertIn('"advanced.dsh.agent_teams"', src)
        self.assertIn("full_access=", src)
        self.assertIn("agent_teams=", src)


class ArgvTest(unittest.TestCase):
    """④ 参数拼装正确（官方 CLI 参数名；--patch 必须在 --profile 之前）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ws = self.tmp.name
        self.cli = os.path.join(self.ws, "dsh-fake")
        Path(self.cli).write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.cli, 0o755)

    def _prep(self, **kw):
        args = dict(ptc=True, full_access=True, agent_teams=True,
                    timeout_sec=60, default_timeout=600, max_timeout=1800,
                    probe=lambda: {"ids": []})
        args.update(kw)
        with mock.patch.object(dsh_task, "find_cli", return_value=self.cli):
            return dsh_task.prepare("写一个测试", self.ws, "sk-test", **args)

    def test_argv_defaults(self):
        prep = self._prep(session_id="session-abc")
        self.assertTrue(prep["ok"], prep)
        argv = prep["argv"]
        self.assertEqual(argv[0], self.cli)
        self.assertEqual(argv[argv.index("--profile") + 1], "headless")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "danger-full-access")
        self.assertEqual(argv[argv.index("--approval-policy") + 1], "never")
        self.assertIn("--json", argv)
        self.assertEqual(argv[argv.index("--session-id") + 1], "session-abc")
        # patch = 团队 + PTC（联网探测为空，无 no-net patch）
        names = [os.path.basename(argv[i + 1]) for i, v in enumerate(argv) if v == "--patch"]
        self.assertEqual(sorted(names), ["headless-ptc.yml", "headless-team.yml"])
        # 启动器参数 --patch 必须全部排在 --profile 之前
        profile_at = argv.index("--profile")
        for pos in (i for i, v in enumerate(argv) if v == "--patch"):
            self.assertLess(pos, profile_at)
        # 新会话 cwd = <工作区>/dsh/<stamp>-<tid>，即落在配置的工作区里
        cwd = os.path.realpath(prep["cwd"])
        root = os.path.join(os.path.realpath(self.ws), "dsh") + os.sep
        self.assertTrue(cwd.startswith(root), cwd)
        self.assertTrue(os.path.isdir(cwd))
        self.assertFalse(prep["workspace_fallback"])

    def test_switches_off(self):
        prep = self._prep(ptc=False, agent_teams=False, full_access=False)
        self.assertTrue(prep["ok"], prep)
        argv = prep["argv"]
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "workspace-write")
        self.assertNotIn("--patch", argv)
        self.assertFalse(prep["full_access"])
        self.assertFalse(prep["agent_teams"])

    def test_team_patch_official_contract(self):
        text = (REPO_ROOT / "pc_core" / "headless-team.yml").read_text(encoding="utf-8")
        self.assertIn("- id: agent-team", text)
        self.assertIn("defaultEnabled: true", text)
        # 官方文档：patch 替换整个 config，必须保留 profile 原有 maxTasks
        self.assertIn("maxTasks: 256", text)

    def test_empty_workspace_prepare_marks_fallback(self):
        with mock.patch.object(dsh_task, "find_cli", return_value=self.cli), mock.patch.object(
                dsh_task, "DEFAULT_WORKSPACE", self.ws):
            prep = dsh_task.prepare("写一个测试", "", "sk-test", probe=lambda: {"ids": []})
        self.assertTrue(prep["ok"], prep)
        self.assertTrue(prep["workspace_fallback"])
        self.assertTrue(prep["cwd"].startswith(os.path.join(os.path.realpath(self.ws), "dsh")))


if __name__ == "__main__":
    unittest.main()
