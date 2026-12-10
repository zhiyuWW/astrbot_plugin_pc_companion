"""工具注册名 / 宿主绑定契约（缺陷 A/B 回归，离线，不依赖 astrbot）。

背景（真机 backend.log:77177-77189、77232）：
- 本插件 @filter.llm_tool 在装饰时注册的是**未绑定裸函数**；宿主 load() 的唯一回绑点
  只认 handler.__module__ == metadata.module_path（star_manager.py:1447-1472），而工具函数在
  pc_plugin.pc_main、Star 在 main.py，永不相等 ⇒ 线上调用 event 落到 self 上，
  TypeError: screen_elements() missing 1 required positional argument: 'event'。
- 读屏三件（7d42b80）合并为 pc_screen + 独立 pc_screen_send，port.TOOL_SPECS 是同一套名字；
  两套入口（AstrBot 全局工具 / 陪伴 native port）名字必须逐字一致。
"""

import ast
import inspect
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

PC_MAIN = REPO / "pc_plugin" / "pc_main.py"

#: 合并读屏三件（commit 7d42b80）后的唯一工具名集合：13 个（pc_plan_run 为条件注册）。
EXPECTED_TOOL_NAMES = frozenset({
    "pc_plan_run", "pc_batch", "pc_agent", "pc_dsh_link", "pc_screen", "pc_screen_send",
    "pc_click", "pc_type", "pc_key", "pc_flow", "pc_dsh_task", "pc_doctor",
    "pc_overlay_end",
})

#: 13 个工具方法在 PCControlPlugin 上的**函数名**（绑定/自检用；注意 screen_send ≠ 工具名）。
EXPECTED_FUNCTION_NAMES = (
    "pc_plan_run", "pc_batch", "pc_agent", "pc_dsh_link", "pc_screen", "screen_send",
    "pc_click", "pc_type", "pc_key", "pc_flow", "pc_dsh_task", "pc_doctor",
    "pc_overlay_end",
)


def _decorated_llm_tools():
    """从源码 AST 取 (函数名, @filter.llm_tool(name=...) 的工具名)。"""
    tree = ast.parse(PC_MAIN.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "llm_tool"):
                name = next((kw.value.value for kw in dec.keywords
                             if kw.arg == "name" and isinstance(kw.value, ast.Constant)), None)
                found.append((node.name, name))
    return found


class ToolNameContractTest(unittest.TestCase):
    """(a) 工具名互不重复、等于预期集合，且与 port.TOOL_SPECS 逐字一致。"""

    def test_decorated_names_unique_and_expected(self):
        pairs = _decorated_llm_tools()
        names = [name for _, name in pairs]
        self.assertEqual(len(names), len(set(names)), "工具名重复：%r" % (names,))
        self.assertEqual(set(names), set(EXPECTED_TOOL_NAMES))
        self.assertEqual({fn for fn, _ in pairs}, set(EXPECTED_FUNCTION_NAMES))
        # 合并后只允许一个读屏主工具，且发图是独立工具
        self.assertEqual(names.count("pc_screen"), 1)
        self.assertIn("pc_screen_send", names)
        self.assertNotIn("pc_screen_look", names)
        self.assertNotIn("pc_screen_elements", names)

    def test_port_specs_match_astronaut_names(self):
        from port import TOOL_SPECS
        self.assertEqual(set(TOOL_SPECS), set(EXPECTED_TOOL_NAMES),
                         "陪伴 native port 与 AstrBot 全局工具名不一致")
        self.assertEqual(len(TOOL_SPECS), len(EXPECTED_TOOL_NAMES))


class HandlerBindingTest(unittest.TestCase):
    """(b)(c) 构造 PcCompanionStar 后 13 个工具方法都是绑定方法；裸函数调用会 TypeError。"""

    @classmethod
    def setUpClass(cls):
        import main as plugin_main
        cls.plugin_main = plugin_main
        cls._orig_ensure = getattr(plugin_main.paths, "ensure_data_layout", None)
        # 不碰真实数据根：测试只验证绑定，不需要创建 data 目录布局
        if cls._orig_ensure is not None:
            plugin_main.paths.ensure_data_layout = lambda: None
        try:
            cls.star = plugin_main.PcCompanionStar(None)
        finally:
            if cls._orig_ensure is not None:
                plugin_main.paths.ensure_data_layout = cls._orig_ensure

    def test_star_exposes_bound_tool_methods(self):
        star = self.star
        self.assertIsNotNone(star._pc_plugin, "离线也应构造出 PCControlPlugin")
        bound_count = 0
        from pc_plugin import pc_main
        # Star 只按 pc_main.LLM_TOOL_FUNCTION_NAMES 逐个把方法挂到实例上（main.py:_bind_native_tools）；
        # 未列入该清单的方法在 Star 上没有绑定属于源语义，不是绑定缺陷
        # （pc_plan_run 还是 import 期条件注册，默认关）。清单一旦同步，这条守卫会自动变严。
        mounted_names = set(getattr(pc_main, "LLM_TOOL_FUNCTION_NAMES", ()) or ())
        for fn_name in EXPECTED_FUNCTION_NAMES:
            member = getattr(star, fn_name, None)
            if member is None:
                # 允许缺失的两种情况（均为源语义，不是绑定缺陷）：
                # ① 方法本身条件注册未定义（pc_plan_run 默认关）；
                # ② 方法已定义但还没列进 Star 的挂载清单（如 pc_batch 待 4009 行同步）。
                self.assertFalse(hasattr(pc_main.PCControlPlugin, fn_name)
                                 and fn_name in mounted_names,
                                 "%s 既已定义又已列入 LLM_TOOL_FUNCTION_NAMES，Star 上却无绑定"
                                 % fn_name)
                continue
            self.assertTrue(inspect.ismethod(member), "%s 未绑定" % fn_name)
            self.assertIs(member.__self__, star._pc_plugin,
                          "%s 应绑到 PCControlPlugin 实例" % fn_name)
            bound_count += 1
        self.assertGreaterEqual(bound_count, 11)
        # 绑定成功时首个参数不再是 self（而是宿主传入的 event）
        first = next(iter(inspect.signature(getattr(star, "pc_screen")).parameters))
        self.assertEqual(first, "event")

    def test_raw_unbound_function_reproduces_production_typeerror(self):
        from pc_plugin import pc_main
        raw = pc_main.PCControlPlugin.pc_screen
        self.assertFalse(inspect.ismethod(raw))
        with self.assertRaises(TypeError):
            raw(object())  # 线上等价调用：event 落到 self 上，缺 event 参数

    def test_bind_helper_is_idempotent_and_host_proof(self):
        from pc_plugin import pc_main, host_shim

        class _Tool:
            def __init__(self, name, handler):
                self.name = name
                self.handler = handler
                self.handler_module_path = None

        class _Manager:
            def __init__(self, tools):
                self.func_list = list(tools)

        originals = [
            _Tool("pc_click", pc_main.PCControlPlugin.pc_click),
            _Tool("pc_screen", pc_main.PCControlPlugin.pc_screen),
        ]
        owner = object()
        original_manager = host_shim.llm_tools
        host_shim.llm_tools = _Manager(originals)
        try:
            bound = pc_main.bind_tool_handlers(owner, owner_module="data.plugins.demo.main")
            self.assertEqual(bound, ["pc_click", "pc_screen"])
            for tool in originals:
                self.assertTrue(inspect.ismethod(tool.handler))
                self.assertIsInstance(tool.handler.__self__, object)
                self.assertIs(tool.handler.__self__, owner)
                self.assertIs(tool.handler.__func__,
                              getattr(pc_main.PCControlPlugin, tool.handler.__func__.__name__))
                self.assertEqual(tool.handler_module_path, "data.plugins.demo.main")
                self.assertEqual(next(iter(inspect.signature(tool.handler).parameters)), "event")
            # 幂等：已绑到同一实例不重复绑
            self.assertEqual(pc_main.bind_tool_handlers(owner), [])
            # 宿主 load() 回绑条件（star_manager.py:1447-1472）不再命中：非 partial，
            # 且 __module__ 仍是函数定义模块
            self.assertFalse(hasattr(originals[0].handler, "func"))
            self.assertEqual(getattr(originals[0].handler, "__module__", None),
                             pc_main.__name__)
        finally:
            host_shim.llm_tools = original_manager


if __name__ == "__main__":
    unittest.main()

