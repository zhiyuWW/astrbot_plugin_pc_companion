"""r72：操作电脑的调度信号读取（唯一信号源）；让路判定统一在 runtime/voice_gate。

本文件只回答一个问题：**操作电脑会话是否活跃**——读 BL 既有调度组件的状态，不新增状态机：

  ① continue_run.overlay_snapshot()：overlay daemon 的单真源
     （overlay_daemon.state_active_fresh：state.json mode=active 且心跳新鲜、最后动作
     未超过 idle；active_for_hint 兜底进程内会话）。pc_* 前台操作与 bg_lease 后台租约
     经 renew 刷新的是同一份 overlay 会话。
  ② bg_lease.status()：后台租约仍握着（active/owned）—— 覆盖 overlay 关闭 / 写盘失败窗口。

多原因合并、引用计数、恢复时机、日志全部在 runtime/voice_gate.py（r72 统一闸）：
  · voice_guard 把本函数注册成闸门的 pc_operation 探针；PC 会话结束时状态自然消失，
    不需要 release，下一回合自动恢复语音；
  · 翻唱侧 cover_job 是显式引用计数（heavy_gate.cover_tts_suspend/resume 兼容壳）。

只读、不写任何状态；组件缺失或异常一律 False（fail-open：保持原语音行为，绝不因判定
失败把语音误杀）。text_only_active() 名字保留（r71 drill / 旧调用方兼容），语义仍是
「PC 操作进行中」，不含翻唱等其它原因。
"""
from __future__ import annotations

import logging

logger = logging.getLogger("bb.pc_control.voice_hold")


def _overlay_active() -> bool:
    try:
        from . import continue_run

        active, _t_begin, _t_last = continue_run.overlay_snapshot()
        return bool(active)
    except Exception:  # noqa: BLE001 - 组件不可用按不活跃
        return False


def _lease_active() -> bool:
    try:
        from . import bg_lease

        snap = bg_lease.status() or {}
        return bool(snap.get("active")) or bool(snap.get("owned"))
    except Exception:  # noqa: BLE001 - 组件不可用按不活跃
        return False


def text_only_active() -> bool:
    """PC 操作会话进行中 ⇒ True（本回合只发文字）。唯一 PC 信号源，fail-open。

    注意：这是**单个原因**的信号，不是全局让路结论；全局结论用
    runtime.voice_gate.is_held()（voice_guard 唯一判定入口）。
    """
    try:
        return bool(_overlay_active() or _lease_active())
    except Exception:  # noqa: BLE001 - 判定失败绝不改变语音行为
        return False


def snapshot() -> dict:
    """诊断快照（drill / 排查用）：两个调度信号 + PC 合并结论。只读、fail-open。"""
    try:
        overlay = _overlay_active()
    except Exception:  # noqa: BLE001
        overlay = False
    try:
        lease = _lease_active()
    except Exception:  # noqa: BLE001
        lease = False
    return {"overlay_active": overlay, "lease_active": lease,
            "text_only": bool(overlay or lease)}
