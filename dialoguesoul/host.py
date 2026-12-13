"""读取 AstrBot 宿主的会话级有效配置。

AstrBot 4.30 起按 UMO 解析生效配置（``context.get_config(umo=...)``），
唤醒前缀、额外 LLM 唤醒前缀都可能随会话不同。老版本宿主或缺少该接口时
这里返回 ``None``，调用方必须按"无法确认"保守处理，不要凭空放宽。
"""

from __future__ import annotations

import inspect


async def effective_config(context, umo: str | None):
    """返回该会话的宿主配置；无法获取时返回 ``None``。"""
    if context is None:
        return None
    getter = getattr(context, "get_config", None)
    if not callable(getter):
        return None
    try:
        value = getter(umo=umo) if umo else getter()
    except TypeError:
        try:
            value = getter(umo)
        except Exception:
            return None
    except Exception:
        return None
    if inspect.isawaitable(value):
        try:
            value = await value
        except Exception:
            return None
    if value is None or not hasattr(value, "get"):
        return None
    return value
