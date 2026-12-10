"""CUA 独立模型接进内部续跑（build_main_agent）的离线契约测试。

钉死用户口径的三分支：
1) 配置全空 ⇒ 与改造前完全一致：builder 的 kwargs 不含 provider，req.model 不动；
2) provider_id 有效且取到宿主 chat Provider ⇒ builder 收到 provider=<Provider 对象>（identity）；
3) provider_id 无效 / 取不到 / 宿主 API 缺失或抛错 / 老宿主无该参数 ⇒ 不传 provider、
   记 warning（含 provider_id）、绝不抛异常。
另钉两条查证结论：model_name 走宿主 per-request 覆写（req.model，而非 Provider.set_model），
temperature 在 builder 这条路径没有 per-request 入口 ⇒ 配了也只记日志、不改调用参数。

全程假 context / 假 builder，不 import astrbot、不联网。
运行：cd astrbot_plugin_pc_companion && python3 -m unittest tests.test_continue_model_wire -v
"""

from __future__ import annotations

import asyncio
import types
import unittest
from unittest import mock

from pc_plugin import continue_run


def _route(provider_id="", model_name="", temperature=None, explicit=None):
    """构造 resolve_model() 的返回形态；explicit 空 = uses_host_default=True。"""
    explicit = list(explicit or [])
    return {
        "provider_id": provider_id,
        "model_name": model_name,
        "temperature": temperature,
        "uses_host_default": not explicit,
        "explicit": explicit,
    }


class _Req:
    """ProviderRequest 的最小桩：只需要 model 可写。"""

    def __init__(self):
        self.model = None


class _Ctx:
    def __init__(self, providers=None, error=None):
        self._providers = dict(providers or {})
        self._error = error
        self.calls = []

    def get_provider_by_id(self, provider_id):
        self.calls.append(provider_id)
        if self._error is not None:
            raise self._error
        return self._providers.get(provider_id)


class _Plugin:
    def __init__(self, ctx):
        self.context = ctx


def _chat_provider():
    """宿主 chat Provider 的最小鸭子桩（text_chat 可调用；TTS/STT 没有它）。"""
    return types.SimpleNamespace(text_chat=lambda *a, **k: None,
                                 set_model=lambda *a, **k: None,
                                 get_model=lambda: "")


def _capturing_builder(captured):
    async def _build(**kwargs):
        captured.append(kwargs)
        return "built"

    return _build


def _invoke(plugin, api, req, route):
    return asyncio.run(continue_run._invoke_builder(
        plugin, api, "evt", "build_cfg", req, route=route))


class EmptyConfigKeepsHostDefaultTest(unittest.TestCase):
    """分支 1：空配置必须是「零行为变化」。"""

    def test_empty_route_passes_no_provider_and_no_log(self):
        captured = []
        ctx = _Ctx()
        plugin = _Plugin(ctx)
        req = _Req()
        with mock.patch.object(continue_run, "_log") as log:
            _invoke(plugin, {"builder": _capturing_builder(captured)},
                    req, _route(explicit=[]))
        self.assertEqual(len(captured), 1)
        self.assertNotIn("provider", captured[0], "空配置绝不允许传 provider=")
        self.assertEqual(set(captured[0]), {"event", "plugin_context", "config", "req"})
        self.assertIs(captured[0]["plugin_context"], ctx)
        self.assertIsNone(req.model, "空配置不许覆写 req.model")
        self.assertEqual(ctx.calls, [], "空配置不许查 provider")
        log.assert_not_called()  # 空配置不应产生新的日志

    def test_empty_route_ignores_uses_host_default_flag_shape(self):
        # uses_host_default=True 但显式字段都给空：仍必须走原路径（防止未来改 resolve_model 时漏判）
        captured = []
        req = _Req()
        _invoke(_Plugin(_Ctx()), {"builder": _capturing_builder(captured)}, req,
                {"provider_id": "", "model_name": "", "temperature": None,
                 "uses_host_default": True, "explicit": []})
        self.assertNotIn("provider", captured[0])
        self.assertIsNone(req.model)


class ValidProviderWiredTest(unittest.TestCase):
    """分支 2：配了 provider_id 且能取到 ⇒ 传对象（连带 model_name 覆写）。"""

    def test_valid_provider_object_is_passed_by_identity(self):
        provider = _chat_provider()
        ctx = _Ctx({"cua-model-1": provider})
        captured = []
        req = _Req()
        _invoke(_Plugin(ctx), {"builder": _capturing_builder(captured)}, req,
                _route(provider_id="cua-model-1", explicit=["model.provider_id"]))
        self.assertEqual(ctx.calls, ["cua-model-1"])
        self.assertIs(captured[0]["provider"], provider,
                      "必须传宿主 Provider 对象本身，而不是 id 字符串")

    def test_model_name_uses_per_request_override_not_set_model(self):
        provider = _chat_provider()
        req = _Req()
        captured = []
        with mock.patch.object(provider, "set_model", side_effect=AssertionError(
                "不许全局改宿主共享 Provider 的模型")):
            _invoke(_Plugin(_Ctx({"cua-model-1": provider})),
                    {"builder": _capturing_builder(captured)}, req,
                    _route(provider_id="cua-model-1", model_name="some-model",
                           explicit=["model.provider_id", "model.model_name"]))
        self.assertEqual(req.model, "some-model", "model_name 应写进 ProviderRequest.model")
        self.assertIs(captured[0]["provider"], provider)

    def test_model_name_with_host_default_provider(self):
        # 只配 model_name：不传 provider（宿主默认 provider），但 req.model 生效
        captured = []
        req = _Req()
        _invoke(_Plugin(_Ctx()), {"builder": _capturing_builder(captured)}, req,
                _route(model_name="some-model", explicit=["model.model_name"]))
        self.assertNotIn("provider", captured[0])
        self.assertEqual(req.model, "some-model")


class InvalidProviderFallbackTest(unittest.TestCase):
    """分支 3：配了但取不到 ⇒ warning + 回退，绝不抛。"""

    def _assert_fallback_with_warning(self, plugin, route, expected_reason):
        captured = []
        req = _Req()
        with mock.patch.object(continue_run, "_log") as log:
            result = _invoke(plugin, {"builder": _capturing_builder(captured)}, req, route)
        self.assertEqual(result, "built")
        self.assertNotIn("provider", captured[0])
        self.assertIsNone(req.model)
        rendered = [" ".join(str(a) for a in c.args) for c in log.call_args_list]
        warnings = [c for c in log.call_args_list if c.args and c.args[0] == "warning"]
        self.assertTrue(warnings, "取不到 provider 必须记 warning：%r" % (rendered,))
        text = " ".join(str(a) for a in warnings[0].args)
        self.assertIn("ghost-provider", text, "warning 必须含 provider_id")
        self.assertIn(expected_reason, text, "warning 必须含失败原因：%r" % (text,))

    def test_missing_provider_id_falls_back(self):
        self._assert_fallback_with_warning(
            _Plugin(_Ctx({})),
            _route(provider_id="ghost-provider", explicit=["model.provider_id"]),
            "不存在")

    def test_provider_lookup_raising_falls_back(self):
        self._assert_fallback_with_warning(
            _Plugin(_Ctx(error=RuntimeError("registry broken"))),
            _route(provider_id="ghost-provider", explicit=["model.provider_id"]),
            "获取失败")

    def test_context_without_provider_api_falls_back(self):
        self._assert_fallback_with_warning(
            _Plugin(types.SimpleNamespace()),  # 没有 get_provider_by_id
            _route(provider_id="ghost-provider", explicit=["model.provider_id"]),
            "缺失")

    def test_non_chat_provider_falls_back(self):
        # 比如误配成 TTS/STT provider：没有 text_chat，不许塞给 builder
        self._assert_fallback_with_warning(
            _Plugin(_Ctx({"ghost-provider": types.SimpleNamespace(speak=lambda: None)})),
            _route(provider_id="ghost-provider", explicit=["model.provider_id"]),
            "非 chat")

    def test_legacy_builder_without_provider_kwarg_falls_back(self):
        provider = _chat_provider()
        captured = []

        async def _old_builder(event, plugin_context, config, req):  # 老宿主：无 provider 形参
            captured.append({"event": event, "plugin_context": plugin_context,
                             "config": config, "req": req})
            return "built"

        req = _Req()
        with mock.patch.object(continue_run, "_log") as log:
            result = _invoke(_Plugin(_Ctx({"cua-model-1": provider})),
                             {"builder": _old_builder}, req,
                             _route(provider_id="cua-model-1", explicit=["model.provider_id"]))
        self.assertEqual(result, "built")
        self.assertNotIn("provider", captured[0])
        warnings = [c for c in log.call_args_list if c.args and c.args[0] == "warning"]
        self.assertTrue(warnings)
        self.assertIn("provider=", " ".join(str(a) for a in warnings[0].args))


class TemperatureLoggedOnlyTest(unittest.TestCase):
    """temperature 在 builder 路径无 per-request 入口：配了也不改调用参数。"""

    def test_temperature_configured_but_not_wired(self):
        captured = []
        req = _Req()
        with mock.patch.object(continue_run, "_log") as log:
            _invoke(_Plugin(_Ctx()), {"builder": _capturing_builder(captured)}, req,
                    _route(temperature=0.7, explicit=["model.temperature"]))
        self.assertNotIn("provider", captured[0])
        self.assertIsNone(req.model)
        infos = [c for c in log.call_args_list if c.args and c.args[0] == "info"]
        self.assertTrue(any("temperature" in " ".join(str(a) for a in c.args) for c in infos),
                        "配了 temperature 必须留下「本轮不生效」的日志")


if __name__ == "__main__":
    unittest.main()
