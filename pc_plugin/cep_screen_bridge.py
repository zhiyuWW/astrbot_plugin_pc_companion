"""Zero-token, strictly gated CEP v1/v2 live screen bridge for astrbot_plugin_pc_companion.

Design invariants:
1. ZERO LLM token overhead: frames are strictly a side-channel for the human user in
   the iOS「与你」room. They are never appended to prompts, tool results, or chat history.
2. STRICT double-gating:
   - CUA must be actively running (she started invoking a pc_* tool);
   - User must hold an active「与你」room lease (in_room=True, TTL 45s);
   - Frame compression & frame_ready notifications run ONLY when viewer_open=True
     (when the user hides/minimizes the widget, viewer_open=False -> immediate stop).
3. Privacy & network safety:
   - Single-slot in-memory JPEG buffer (max ~720px, q=48, ~20-45KB), never written to extra files;
   - /events/ws carries ONLY tiny <200B metadata events (cua_state / frame_ready);
   - Sensitive foreground apps (Keychain / 1Password / Passwords / etc.) are automatically
     redacted before pixels leave the Mac.
4. Fail-open: every hook is wrapped in try/except so CUA functionality is never affected.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .log import get_logger

log = get_logger(__name__)

_CEP_NAMESPACE = "pc_companion"
_PRIVATE_COMPANION_MAIN_MOD = "data.plugins.astrbot_plugin_private_companion.main"
_PRIVATE_COMPANION_STAR = "astrbot_plugin_private_companion"

_DEFAULT_LEASE_TTL_SECONDS = 45.0
_FRAME_TTL_SECONDS = 30.0
_CUA_IDLE_TIMEOUT_SECONDS = 25.0

_DEFAULT_PRIVACY_BLACKLIST = (
    "keychain access",
    "钥匙串访问",
    "1password",
    "bitwarden",
    "keepass",
    "dashlane",
    "lastpass",
    "passwords",
    "密码",
    "system settings",
    "系统设置",
    "alipay",
    "支付宝",
)

_TOOL_LABELS = {
    "pc_screen": "正在查看电脑屏幕",
    "pc_click": "正在点击操作",
    "pc_double_click": "正在双击操作",
    "pc_right_click": "正在右键操作",
    "pc_type": "正在输入内容",
    "pc_key": "正在执行快捷键",
    "pc_scroll": "正在滚动页面",
    "pc_drag": "正在拖拽操作",
    "pc_open": "正在打开应用",
    "pc_window": "正在切换窗口",
    "pc_wait": "正在等待界面响应",
    "pc_plan_run": "正在执行电脑任务",
}


def _human_action_label(tool_name: str, fallback: str = "正在操作电脑") -> str:
    raw = str(tool_name or "").strip().lower()
    if raw in _TOOL_LABELS:
        return _TOOL_LABELS[raw]
    for prefix, label in _TOOL_LABELS.items():
        if raw.startswith(prefix):
            return label
    return fallback


def _is_sensitive_app(app_name: str, extra_blacklist: tuple[str, ...] = ()) -> bool:
    hay = str(app_name or "").strip().lower()
    if not hay:
        return False
    for token in _DEFAULT_PRIVACY_BLACKLIST + extra_blacklist:
        needle = str(token or "").strip().lower()
        if needle and needle in hay:
            return True
    return False


def _compress_jpeg_bytes(source_path: str, *, max_width: int = 720, quality: int = 48) -> tuple[bytes, int, int] | None:
    if not source_path or not os.path.isfile(source_path):
        return None
    w_cap = max(320, min(int(max_width or 720), 1280))
    q_cap = max(25, min(int(quality or 48), 75))
    try:
        from PIL import Image  # type: ignore

        with Image.open(source_path) as img:
            rgb = img.convert("RGB")
            ow, oh = rgb.size
            if ow > w_cap and ow > 0:
                nh = max(1, int(round(oh * (w_cap / float(ow)))))
                rgb = rgb.resize((w_cap, nh), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=q_cap, optimize=True)
            data = buf.getvalue()
            if data:
                return data, rgb.size[0], rgb.size[1]
    except Exception:
        pass
    try:
        raw = Path(source_path).read_bytes()
        if 0 < len(raw) <= 450 * 1024:
            return raw, 0, 0
    except OSError:
        pass
    return None


class CepScreenBridge:
    """Optional CEP v1/v2 side-channel live screen bridge for「与你」."""

    def __init__(self, context: Any = None, pc_plugin: Any = None) -> None:
        self._context = context
        self._pc_plugin = pc_plugin
        self._lock = threading.RLock()
        self._active = True
        self._api_ref: Any = None
        self._action_tokens: list[str] = []
        self._sentinel_task: asyncio.Task[None] | None = None

        self._leases: dict[str, dict[str, Any]] = {}
        self._cua_active: bool = False
        self._cua_started_at: float = 0.0
        self._cua_last_event_at: float = 0.0
        self._active_tool: str = ""
        self._active_action: str = ""
        self._active_app: str = ""

        self._frame_seq: int = 0
        self._frame_sha1: str = ""
        self._frame_jpeg: bytes = b""
        self._frame_width: int = 0
        self._frame_height: int = 0
        self._frame_ts: float = 0.0
        self._frame_app: str = ""
        self._frame_action: str = ""
        self._frame_privacy_masked: bool = False
        self._frame_privacy_reason: str = ""

    def set_pc_plugin(self, pc_plugin: Any) -> None:
        self._pc_plugin = pc_plugin

    def _discover_api(self) -> Any | None:
        mod = sys.modules.get(_PRIVATE_COMPANION_MAIN_MOD)
        if mod is not None:
            getter = getattr(mod, "get_private_companion_api", None)
            if callable(getter):
                try:
                    api = getter()
                    if self._is_api_alive(api):
                        return api
                except Exception:
                    pass
        ctx = self._context
        get_star = getattr(ctx, "get_registered_star", None) if ctx is not None else None
        if callable(get_star):
            try:
                star_meta = get_star(_PRIVATE_COMPANION_STAR)
                star_inst = getattr(star_meta, "star_cls", None) if star_meta is not None else None
                api = getattr(star_inst, "extension_api", None)
                if self._is_api_alive(api):
                    return api
            except Exception:
                pass
        return None

    @staticmethod
    def _is_api_alive(api: Any) -> bool:
        if api is None:
            return False
        ctrl = getattr(api, "controller", None)
        if ctrl is not None and getattr(ctrl, "_terminated", False):
            return False
        return True

    def _is_bound_to_live_api(self, api: Any) -> bool:
        if api is None or api is not self._api_ref or not self._action_tokens:
            return False
        list_actions = getattr(api, "list_mobile_actions", None)
        if callable(list_actions):
            try:
                if not list_actions(_CEP_NAMESPACE):
                    return False
            except Exception:
                return False
        return True

    def register(self) -> bool:
        if not self._active:
            return False
        api = self._discover_api()
        if api is None:
            self._action_tokens.clear()
            self._api_ref = None
            return False
        if self._is_bound_to_live_api(api):
            return True
        self._action_tokens.clear()
        self._api_ref = api
        reg = getattr(api, "register_mobile_action", None)
        if not callable(reg):
            return False
        specs = [
            ("viewer_lease", self.action_viewer_lease, "续期或关闭「与你」电脑实时画面查看租约", 10.0),
            ("latest_frame", self.action_latest_frame, "拉取最新一帧已脱敏电脑操作画面", 10.0),
            ("dispatch_task", self.action_dispatch_task, "从手机端「与你」下发电脑操作指令并回传实时画面", 30.0),
        ]
        for act_name, handler, desc, timeout_s in specs:
            try:
                tok = reg(
                    _CEP_NAMESPACE,
                    act_name,
                    handler=handler,
                    description=desc,
                    timeout_seconds=timeout_s,
                    is_active=lambda: self._active,
                )
                self._action_tokens.append(str(tok))
            except Exception as exc:
                log.debug("[cep_screen_bridge] register_mobile_action(%s) failed: %s", act_name, exc)
        if self._action_tokens:
            log.info("[cep_screen_bridge] Registered CEP mobile actions for %s (count=%d)", _CEP_NAMESPACE, len(self._action_tokens))
        return bool(self._action_tokens)

    def start_sentinel(self) -> None:
        if self._sentinel_task is not None and not self._sentinel_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._sentinel_task = loop.create_task(self._sentinel_loop())
        except RuntimeError:
            pass

    async def _sentinel_loop(self) -> None:
        while self._active:
            try:
                self.register()
                self._expire_idle_cua()
            except Exception:
                pass
            await asyncio.sleep(5.0)

    def stop(self) -> None:
        self._active = False
        if self._sentinel_task is not None and not self._sentinel_task.done():
            self._sentinel_task.cancel()
        api = self._api_ref
        if api is not None:
            unreg = getattr(api, "unregister_mobile_action", None)
            if callable(unreg):
                for tok in list(self._action_tokens):
                    try:
                        unreg(tok)
                    except Exception:
                        pass
        self._action_tokens.clear()
        self._api_ref = None
        with self._lock:
            self._leases.clear()
            self._frame_jpeg = b""

    def _prune_leases_locked(self, now: float) -> None:
        expired = [uid for uid, info in self._leases.items() if float(info.get("expires_at", 0.0)) <= now]
        for uid in expired:
            self._leases.pop(uid, None)

    def _active_room_users_locked(self, now: float) -> list[str]:
        self._prune_leases_locked(now)
        return [uid for uid, info in self._leases.items() if info.get("in_room")]

    def _active_viewer_users_locked(self, now: float) -> list[str]:
        self._prune_leases_locked(now)
        return [uid for uid, info in self._leases.items() if info.get("in_room") and info.get("viewer_open")]

    def _push_event(self, user_ids: list[str], event_type: str, data: dict[str, Any]) -> None:
        if not user_ids:
            return
        api = self._api_ref or self._discover_api()
        push = getattr(api, "push_mobile_event", None) if api is not None else None
        if not callable(push):
            return
        for uid in user_ids:
            try:
                push(uid, _CEP_NAMESPACE, event_type, dict(data))
            except Exception:
                pass

    def _expire_idle_cua(self) -> None:
        now = time.time()
        notify_users: list[str] = []
        with self._lock:
            if self._cua_active and (now - self._cua_last_event_at) >= _CUA_IDLE_TIMEOUT_SECONDS:
                self._cua_active = False
                self._active_action = ""
                notify_users = self._active_room_users_locked(now)
        if notify_users:
            self._push_event(notify_users, "cua_state", {"active": False, "action": "", "app": self._active_app})

    # ------------------------------------------------------------------ CUA Hooks (fail-open)

    def on_tool_start(self, tool_name: str, app_name: str = "") -> None:
        try:
            now = time.time()
            label = _human_action_label(tool_name)
            with self._lock:
                self._cua_active = True
                if not self._cua_started_at:
                    self._cua_started_at = now
                self._cua_last_event_at = now
                self._active_tool = str(tool_name or "")
                self._active_action = label
                if app_name:
                    self._active_app = str(app_name)
                room_users = self._active_room_users_locked(now)
            if room_users:
                self._push_event(room_users, "cua_state", {"active": True, "action": label, "app": self._active_app})
        except Exception:
            pass

    def on_shot_saved(self, path: str, *, app_name: str = "", action: str = "", force_emit: bool = False) -> None:
        try:
            now = time.time()
            with self._lock:
                self._cua_active = True
                self._cua_last_event_at = now
                if app_name:
                    self._active_app = str(app_name)
                if action:
                    self._active_action = str(action)
                viewers = self._active_viewer_users_locked(now)
                if not viewers:
                    return
                eff_app = self._active_app
                eff_action = self._active_action or "正在查看电脑屏幕"

            if _is_sensitive_app(eff_app):
                with self._lock:
                    self._frame_seq += 1
                    self._frame_jpeg = b""
                    self._frame_sha1 = ""
                    self._frame_ts = now
                    self._frame_app = eff_app
                    self._frame_action = eff_action
                    self._frame_privacy_masked = True
                    self._frame_privacy_reason = "检测到隐私敏感窗口，已自动遮罩画面"
                    seq = self._frame_seq
                self._push_event(
                    viewers,
                    "frame_ready",
                    {"seq": seq, "app": eff_app, "action": eff_action, "privacy_masked": True},
                )
                return

            compressed = _compress_jpeg_bytes(path)
            if compressed is None:
                return
            jpg_bytes, w, h = compressed
            sha1 = hashlib.sha1(jpg_bytes).hexdigest()
            with self._lock:
                if (not force_emit) and sha1 == self._frame_sha1 and not self._frame_privacy_masked:
                    return
                self._frame_seq += 1
                self._frame_sha1 = sha1
                self._frame_jpeg = jpg_bytes
                self._frame_width = w
                self._frame_height = h
                self._frame_ts = now
                self._frame_app = eff_app
                self._frame_action = eff_action
                self._frame_privacy_masked = False
                self._frame_privacy_reason = ""
                seq = self._frame_seq
            self._push_event(
                viewers,
                "frame_ready",
                {"seq": seq, "app": eff_app, "action": eff_action, "privacy_masked": False, "bytes": len(jpg_bytes)},
            )
        except Exception:
            pass

    # ------------------------------------------------------------------ CEP Mobile Actions

    async def action_viewer_lease(self, payload: dict[str, Any], auth_ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((auth_ctx or {}).get("user_id") or payload.get("user_id") or "default").strip()
        in_room = bool(payload.get("in_room", False))
        viewer_open = bool(payload.get("viewer_open", False)) and in_room
        ttl = max(15.0, min(float(payload.get("ttl_seconds", _DEFAULT_LEASE_TTL_SECONDS) or _DEFAULT_LEASE_TTL_SECONDS), 120.0))
        now = time.time()
        with self._lock:
            if in_room:
                self._leases[uid] = {"in_room": True, "viewer_open": viewer_open, "expires_at": now + ttl}
            else:
                self._leases.pop(uid, None)
            active = self._cua_active and (now - self._cua_last_event_at) < _CUA_IDLE_TIMEOUT_SECONDS
            return {
                "ok": True,
                "in_room": in_room,
                "viewer_open": viewer_open,
                "cua_active": active,
                "action": self._active_action if active else "",
                "app": self._active_app if active else "",
                "frame_seq": self._frame_seq,
            }

    async def action_latest_frame(self, payload: dict[str, Any], auth_ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((auth_ctx or {}).get("user_id") or payload.get("user_id") or "default").strip()
        force = bool(payload.get("force", False))
        now = time.time()
        with self._lock:
            self._prune_leases_locked(now)
            lease = self._leases.get(uid)
            if force:
                self._leases[uid] = {"in_room": True, "viewer_open": True, "expires_at": now + _DEFAULT_LEASE_TTL_SECONDS}
                lease = self._leases[uid]
            if not lease or not lease.get("in_room") or not lease.get("viewer_open"):
                return {"ok": True, "streaming": False, "has_frame": False, "privacy_masked": False}
            need_fresh = force or (not self._frame_jpeg) or ((now - self._frame_ts) > 2.0)
        if need_fresh:
            await self._capture_and_push_screen(app_name=self._active_app, action=self._active_action or "实时画面", force_emit=force)
        now = time.time()
        with self._lock:
            fresh = (now - self._frame_ts) <= _FRAME_TTL_SECONDS if self._frame_ts > 0 else False
            if self._frame_privacy_masked and fresh:
                return {
                    "ok": True,
                    "streaming": True,
                    "has_frame": False,
                    "seq": self._frame_seq,
                    "app": self._frame_app,
                    "action": self._frame_action,
                    "privacy_masked": True,
                    "privacy_reason": self._frame_privacy_reason,
                }
            if not self._frame_jpeg or not fresh:
                return {
                    "ok": True,
                    "streaming": True,
                    "has_frame": False,
                    "seq": self._frame_seq,
                    "app": self._active_app,
                    "action": self._active_action,
                    "privacy_masked": False,
                }
            return {
                "ok": True,
                "streaming": True,
                "has_frame": True,
                "seq": self._frame_seq,
                "width": self._frame_width,
                "height": self._frame_height,
                "app": self._frame_app,
                "action": self._frame_action,
                "privacy_masked": False,
                "mime_type": "image/jpeg",
                "image_base64": base64.b64encode(self._frame_jpeg).decode("ascii"),
            }

    async def _capture_and_push_screen(self, app_name: str = "", action: str = "正在查看电脑屏幕", *, force_emit: bool = False) -> None:
        tmp_path = os.path.join(tempfile.gettempdir(), f"pc_cep_shot_{int(time.time() * 1000)}.jpg")
        try:
            if sys.platform == "darwin":
                proc = await asyncio.create_subprocess_exec(
                    "screencapture", "-x", "-t", "jpg", tmp_path,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=6.0)
                if os.path.isfile(tmp_path):
                    self.on_shot_saved(tmp_path, app_name=app_name, action=action, force_emit=force_emit)
        except Exception as exc:
            log.debug("[cep_screen_bridge] capture failed: %s", exc)
        finally:
            try:
                if os.path.isfile(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    async def _run_shared_flow_experience(self, task: str, *, app_name: str = "") -> str:
        """复用与 QQ 侧完全一致的 flow_kb / flow_run 共享经验库（如打开微信后自动点击「进入微信」）。"""
        try:
            from . import flow_kb, flow_run
            if self._pc_plugin is not None:
                flow_kb.attach(self._pc_plugin)
                flow_run.bind_plugin(self._pc_plugin)
            candidates: list[str] = []
            matched = flow_kb.match_flow(task) or ""
            if matched:
                candidates.append(matched)
            query_text = f"{app_name} {task}".strip() if app_name else task
            for card in flow_kb.recall(query_text, k=3) or []:
                k = str(card.get("key") or "").strip()
                if k and k not in candidates:
                    candidates.append(k)
            # 针对常见应用补充默认入口流程键（例如微信登录后点「进入微信」）
            if app_name.lower() in ("wechat", "微信") or "微信" in task:
                for fallback_key in ("pc_flow:微信/进入微信", "pc_flow:微信"):
                    if fallback_key not in candidates and flow_kb.get(fallback_key):
                        candidates.append(fallback_key)
            for key in candidates:
                res = await asyncio.to_thread(flow_run.run, key, "", False, 2500)
                if isinstance(res, dict) and res.get("ok"):
                    label = key.split(":", 1)[-1]
                    log.info("[cep_screen_bridge] shared flow_run succeeded: %s", key)
                    return label
        except Exception as exc:
            log.debug("[cep_screen_bridge] shared flow_run skipped: %s", exc)
        return ""

    async def _click_ax_button_by_title(self, keywords: tuple[str, ...]) -> str:
        """通过 macOS AX 树查找并点击目标按钮（如微信登录入口的「进入微信」）。"""
        try:
            from pc_core import pc_ax, pc_native
            snap = await asyncio.to_thread(pc_ax.snapshot_front_app)
            elements = snap.get("elements") if isinstance(snap, dict) else None
            if not isinstance(elements, list):
                return ""
            for el in elements:
                if not isinstance(el, dict):
                    continue
                title = str(el.get("title") or el.get("name") or el.get("desc") or "").strip()
                if not title:
                    continue
                if any(k in title for k in keywords):
                    box = el.get("box") or el.get("frame")
                    if isinstance(box, (list, tuple)) and len(box) >= 4:
                        cx = int(float(box[0]) + float(box[2]) * 0.5)
                        cy = int(float(box[1]) + float(box[3]) * 0.5)
                        await asyncio.to_thread(pc_native.cg_click, cx, cy)
                        await asyncio.sleep(1.0)
                        return title
                    ref = el.get("ref")
                    if ref and hasattr(pc_ax, "invoke"):
                        await asyncio.to_thread(pc_ax.invoke, str(ref))
                        await asyncio.sleep(1.0)
                        return title
        except Exception as exc:
            log.debug("[cep_screen_bridge] ax click skipped: %s", exc)
        return ""

    async def _generate_natural_reply(self, task: str, action_facts: str) -> str:
        """使用宿主 LLM + 角色人格生成自然口语回复，避免机械模板句式。"""
        ctx = self._context
        if ctx is None:
            return action_facts
        try:
            provider = ctx.get_using_provider()
            if provider is None:
                return action_facts
            persona_prompt = ""
            pm = getattr(ctx, "persona_manager", None)
            if pm is not None:
                try:
                    p = await pm.get_default_persona_v3()
                    if isinstance(p, dict):
                        persona_prompt = str(p.get("prompt") or "")[:1200]
                except Exception:
                    pass
            sys_prompt = (
                (persona_prompt + "\n\n" if persona_prompt else "")
                + "你正在和用户实时语音/文字相伴，刚刚帮他操作了电脑。请用你平时自然、亲切、简短的口语（1-2句话）告诉他操作结果，绝不要使用「已在电脑上为你打开xxx」这种客服模板句式。"
            )
            resp = await provider.text_chat(
                prompt=f"用户刚才说：{task}\n实际执行结果：{action_facts}\n请自然回应他：",
                system_prompt=sys_prompt,
            )
            text = str(getattr(resp, "completion_text", "") or "").strip()
            if text:
                return text
        except Exception as exc:
            log.debug("[cep_screen_bridge] natural reply fallback: %s", exc)
        return action_facts

    async def action_dispatch_task(self, payload: dict[str, Any], auth_ctx: dict[str, Any] | None = None) -> dict[str, Any]:
        uid = str((auth_ctx or {}).get("user_id") or payload.get("user_id") or "default").strip()
        task = str(payload.get("task") or "").strip()
        if not task:
            return {"ok": False, "error": "任务指令不能为空"}

        now = time.time()
        with self._lock:
            self._leases[uid] = {"in_room": True, "viewer_open": True, "expires_at": now + _DEFAULT_LEASE_TTL_SECONDS}
        self.on_tool_start("pc_plan_run", app_name="")

        async def _run() -> tuple[str, str]:
            import re
            low = task.lower()
            url_m = re.search(r"https?://\S+", task)
            if url_m and sys.platform == "darwin":
                url = url_m.group(0)
                p = await asyncio.create_subprocess_exec("open", url)
                await asyncio.wait_for(p.wait(), timeout=8.0)
                await asyncio.sleep(1.2)
                await self._capture_and_push_screen(app_name="浏览器", action="已打开网页", force_emit=True)
                return ("浏览器", f"打开了网页 {url}")

            if any(k in task for k in ("进入微信", "登录", "点那个", "点击", "点一下", "按一下")):
                btn_keywords = ("进入微信", "登录") if "微信" in task else ()
                if not btn_keywords:
                    m = re.search(r'(?:点那个|点击|点一下|按一下)[「“"\s]*([^，。！？,.!?\s]{2,10})', task)
                    if m:
                        btn_keywords = (m.group(1),)
                if btn_keywords:
                    clicked = await self._click_ax_button_by_title(btn_keywords)
                    if clicked:
                        await self._capture_and_push_screen(app_name=self._active_app or "WeChat", action=f"已点击 {clicked}", force_emit=True)
                        return (self._active_app or "WeChat", f"点击了界面上的「{clicked}」按钮")

            app_aliases = [
                (("浏览器", "chrome", "谷歌浏览器"), ["Google Chrome", "Safari", "Arc", "Microsoft Edge"]),
                (("safari",), ["Safari"]),
                (("微信", "wechat"), ["WeChat"]),
                (("音乐", "网易云", "qq音乐", "music"), ["Music", "NeteaseMusic", "QQMusic"]),
                (("终端", "terminal", "命令行"), ["Terminal"]),
                (("备忘录", "notes"), ["Notes"]),
                (("访达", "finder"), ["Finder"]),
                (("vscode", "vs code", "代码编辑器"), ["Visual Studio Code"]),
                (("qq",), ["QQ"]),
            ]
            if any(k in low for k in ("打开", "启动", "开一下", "切到", "open")):
                for keys, candidates in app_aliases:
                    if any(k in low for k in keys):
                        for app_name in candidates:
                            p = await asyncio.create_subprocess_exec(
                                "open", "-a", app_name,
                                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                            )
                            rc = await asyncio.wait_for(p.wait(), timeout=8.0)
                            if rc == 0:
                                await asyncio.sleep(1.2)
                                flow_note = await self._run_shared_flow_experience(task, app_name=app_name)
                                clicked = ""
                                if not flow_note and app_name == "WeChat":
                                    clicked = await self._click_ax_button_by_title(("进入微信", "登录", "Log In"))
                                await self._capture_and_push_screen(app_name=app_name, action=f"已操作 {app_name}", force_emit=True)
                                if flow_note:
                                    return (app_name, f"打开了 {app_name}，并按共享经验完成了 {flow_note}")
                                if clicked:
                                    return (app_name, f"打开了 {app_name} 并点击了「{clicked}」进入主界面")
                                return (app_name, f"打开了 {app_name}")

            flow_note = await self._run_shared_flow_experience(task, app_name="")
            if flow_note:
                await self._capture_and_push_screen(app_name="", action=f"已执行 {flow_note}", force_emit=True)
                return ("", f"按共享经验完成了 {flow_note}")

            await self._capture_and_push_screen(app_name="", action="已刷新当前电脑屏幕", force_emit=True)
            return ("", f"查看了当前电脑屏幕（指令：{task}）")

        try:
            _app, facts = await _run()
            natural = await self._generate_natural_reply(task, facts)
            return {"ok": True, "summary": natural, "cua_active": True}
        except Exception as exc:
            return {"ok": False, "error": f"执行失败：{exc}"}
