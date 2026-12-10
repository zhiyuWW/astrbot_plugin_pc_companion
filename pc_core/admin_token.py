"""进程内管理员凭证（round20 缺陷1）：只给「自主续跑」合成的内部事件用。

为什么是 object() 单例，而不是消息文本 / 用户 id / 环境变量：
这三样都能被外部入站消息伪造（改一句话、抄一个 QQ 号、甚至让模型自己写出来）。
本模块的凭证只存在于当前进程内存里，外部入站事件没有任何路径能把它挂上 event。

放行判定只认 `is` 身份：把私有属性改成任意字符串 / 数字 / 别的对象都不算；
任何模块只要 import 到同一个 admin_token（包内相对导入）就拿同一个单例。
"""
from __future__ import annotations

from typing import Any

INTERNAL_ADMIN_TOKEN = object()
ATTR = "_bl_internal_admin_token"


def mark_internal_admin(event: Any) -> bool:
    """给续跑合成事件盖凭证；失败返回 False（fail-closed，不误放行）。"""
    try:
        object.__setattr__(event, ATTR, INTERNAL_ADMIN_TOKEN)
        return True
    except Exception:  # noqa: BLE001 - __slots__ 等特殊事件对象：盖不上就不放行
        return False


def is_internal_admin(event: Any) -> bool:
    """事件是否带本进程的内部管理员凭证（只认单例身份）。"""
    try:
        return getattr(event, ATTR, None) is INTERNAL_ADMIN_TOKEN
    except Exception:  # noqa: BLE001
        return False


def is_admin_event(event: Any, uid: str, allowed: Any, is_admin_fn: Any = None) -> bool:
    """管理员门禁的放行判定：内部凭证放行，否则按 uid 白名单判（fail-closed）。

    main.py 的 _deny 调这个函数；把判定收在这里，drill 才能直接测到真闸门。
    """
    if is_internal_admin(event):
        return True
    if is_admin_fn is None:
        return False
    try:
        return bool(is_admin_fn(uid, allowed))
    except Exception:  # noqa: BLE001
        return False
