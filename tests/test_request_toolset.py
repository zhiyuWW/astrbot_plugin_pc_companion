from types import SimpleNamespace as NS
from pc_plugin import capability_hint as hint


class Plugin:
    def pc_screen(self):
        pass


def test_request_local_selection_preserves_other_handlers():
    plugin = Plugin()
    other = Plugin()
    original = NS(tools=[NS(name="pc_screen", handler=obj.pc_screen) for obj in (plugin, other)])
    req = NS(func_tool=original)
    hint._omit_idle_pc_tools(req, plugin)
    assert req.func_tool.tools == [original.tools[1]]
    assert len(original.tools) == 2
    assert req.func_tool is not original
