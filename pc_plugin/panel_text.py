"""CUA 用到的 5 个提示词键（中文原文照搬；P1 为常量，P2 接面板）。

来源核对（grep 源插件全仓后确认「被 cua/ 用到」的恰好 5 个键）：
- cua/capability_hint.py:283 `pc_hint_text`   → 默认 = capability_hint.py:97-106 TEXT
- cua/capability_hint.py:288 `pc_hint_short`  → 默认 = capability_hint.py:113-119 SHORT
- cua/capability_hint.py:812 `overlay_contract` → 默认 = capability_hint.py:800-804
- cua/capability_hint.py:893 `step_reminder`   → 默认 = capability_hint.py:886-888
- cua/dsh_link_state.py:40   `no_link_text`    → 默认 = dsh_link_state.py:30-31 _NO_LINK
面板侧真源：runtime/panel_schema.py:441-445（voice_guard.*，默认文案与上述常量逐字一致）。

P1 没有面板配置文件（_conf_schema.json 仍为 {}，P2 再做），因此这里就是「代码常量 +
可覆盖内存表」；get_text/text 的签名与源 runtime/panel_text.py:99-113 保持一致，
dsh_link_state.py 搬进来后无需改逻辑。
"""

from __future__ import annotations

from typing import Dict, Tuple

DEFAULTS: Dict[str, str] = {
    "pc_hint_text": (
        "他让你看屏/操作电脑时：别说看不见，先一句确认，立刻调 pc_screen(action=elements)"
        "（别用 companion_v2_screen_capture）。读屏优先其文本（≈400token）；"
        "确需画面才 pc_screen(action=look) 截一次（降采样图，读数×ratio 才是逻辑坐标），每轮≤3（点后可多 1 次复核）；"
        "禁止 shell screencapture/cliclick/读图文件绕行。"
        "读屏幕文字先看 AX，没有就 look 读图一次；读不到如实说，别拿发消息代替读。"
        "点/输入用 pc_click、pc_type，每步汇报；点后 front_app 不符就停下重读。"
        "收尾调 pc_overlay_end。"
    ),
    "pc_hint_short": (
        "读屏先 pc_screen(action=elements)（文本≈400token）；确需画面才 pc_screen(action=look) 一次、"
        "读数×ratio 才是逻辑坐标；每轮取图≤3（点后复核可多 1 次）；禁止 shell screencapture/cliclick/读图绕行；"
        "读屏幕文字先看 AX，读不到就如实说、别拿发消息代替读；点后 front_app 不符就停下重读。"
    ),
    "overlay_contract": (
        "【操作契约·仅本轮】你正在操作他的电脑（叠加层会话活跃）。1) 任务没真正完成前不要用文字收尾，"
        "继续调工具，完成后才总结；2) 每一步都走 看(pc_screen(action=elements)/screen_changed)→做(pc_click/pc_type)→验证；"
        "3) 连续 2 次 changed/screen_changed 为 false 必须换手段（换 ref/坐标、pc_screen(action=look) 复核、滚动或键盘），"
        "禁止同参数重试；4) 只有任务真正完成或他叫停才 pc_overlay_end；5) 卡住就用一句话报进度并继续，不要原地等。"
    ),
    "step_reminder": (
        "（操作契约提醒）每一步都要 看→做→验证：先读上一步的 screen_changed/控件树再决定下一步；"
        "连续 2 次无变化就换手段（换 ref/坐标、滚动、读屏），别原地重复同一参数；"
        "任务没完成前不要用文字收尾。"
    ),
    "no_link_text": (
        "现在没有有效链接；对方要在手机/外网打开 DSH 时，"
        "调用一次 pc_dsh_link（会自动调起服务并直发给他）"
    ),
}

KEYS: Tuple[str, ...] = tuple(DEFAULTS)
_overrides: Dict[str, str] = {}


def get_text(key: str) -> str:
    """读一个提示词键：显式覆盖 > 内置默认；缺键/非字符串 → ""，两侧 strip。"""
    try:
        raw = _overrides.get(key, DEFAULTS.get(key, ""))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(raw, str):
        return ""
    try:
        return raw.strip()
    except Exception:  # noqa: BLE001
        return ""


def text(key: str, default: str = "") -> str:
    """面板值优先；空/读失败 → default（调用方内置默认）。"""
    value = get_text(key)
    return value if value else default


def set_text(key: str, value: str) -> None:
    """运行期覆盖一个键（P2 面板保存后调用；未声明的键忽略）。"""
    if key in DEFAULTS:
        _overrides[key] = str(value or "")


def reset_text() -> None:
    """清空运行期覆盖（测试/诊断用）。"""
    _overrides.clear()


__all__ = ["DEFAULTS", "KEYS", "get_text", "text", "set_text", "reset_text"]
