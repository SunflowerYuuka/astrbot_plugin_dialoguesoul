from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass

from . import config as cfg
from .context.components import collect_text
from .models import ChatKey

_QUESTION = re.compile(r"[?？]|^(吗|呢|怎么|为什么|如何|什么|谁|哪|几|多少|是不是|能不能|可不可以)")
_RATE_WINDOW = 60.0


def plain_text(event) -> str:
    """去掉 At/Reply 等非文本段后的可见文本。"""
    components = getattr(getattr(event, "message_obj", None), "message", None) or []
    if components:
        return collect_text(components).strip()
    return (event.get_message_outline() or "").strip()


def _words(values) -> list[str]:
    """过滤掉空白关键词，避免空字符串命中所有消息。"""
    if not values:
        return []
    return [word for word in (str(value).strip() for value in values) if word]


def consumed_wake_prefix(event) -> str:
    """AstrBot 从 ``message_str`` 里吞掉的唤醒前缀（未唤醒时为空串）。

    只读 4.30 起记录的事件附加数据 ``_consumed_wake_prefix``；更早的宿主
    （4.29.x）没有这个值，也没有任何同名事件属性。读不到就当没有。
    """
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return ""
    try:
        value = getter("_consumed_wake_prefix")
    except Exception:
        return ""
    return str(value) if value else ""


def _platform_name(event) -> str:
    getter = getattr(event, "get_platform_name", None)
    if not callable(getter):
        return ""
    try:
        return str(getter() or "").lower()
    except Exception:
        return ""


def host_text(event) -> str:
    """``event.message_str``，即 AstrBot 自己比较前缀时用的那段文本。

    ``WakingCheckStage`` 已就地删掉唤醒前缀（除 Lark "post" 外还会
    ``.strip()``），因此这正是宿主交给 ``matches_provider_wake_prefix`` 的
    字符串。读它、而不是用 Plain 消息段重建文本，才能在"非机器人 At 夹在
    唤醒前缀和聊天前缀之间"时与宿主保持一致：那个 At 会被渲染进
    ``message_str``（形如 `` @昵称(QQ号) ``），宿主因此不认为这是聊天。
    """
    text = getattr(event, "message_str", "") or ""
    if _platform_name(event) == "lark":
        # 宿主的 provider 前缀比较对 Lark 会先 lstrip（保留排版用）
        text = text.lstrip()
    return text


def provider_enabled(host) -> bool:
    """宿主是否启用了默认 LLM；读不到配置按"未启用"保守处理。"""
    if host is None or not hasattr(host, "get"):
        return False
    settings = host.get("provider_settings")
    if not hasattr(settings, "get"):
        return False
    return bool(settings.get("enable", True))


def provider_chat_prefix(host) -> str | None:
    """宿主为默认 LLM 配置的额外唤醒前缀；无法确认时返回 ``None``。

    与 4.30.3 ``AgentRequestSubStage.process`` 一致：额外前缀里若含机器人
    唤醒前缀，先把它去掉再比较（``/c`` 会变成 ``c``）。

    未配置（空串）同样返回 ``None``：空前缀意味着宿主会接纳**任何**消息，
    无法据此区分"普通聊天"和"被派发的指令"，调用方必须保持保守。
    """
    if host is None or not hasattr(host, "get"):
        return None
    settings = host.get("provider_settings")
    if not hasattr(settings, "get"):
        return None
    prefix = str(settings.get("wake_prefix", "") or "")
    if not prefix:
        return None
    for bot_prefix in host.get("wake_prefix", []) or []:
        bot_prefix = str(bot_prefix or "")
        if bot_prefix and prefix.startswith(bot_prefix):
            prefix = prefix[len(bot_prefix) :]
    return prefix or None


def _bot_wake_prefixes(host) -> list[str] | None:
    """宿主的机器人唤醒前缀；读不到返回 ``None``。"""
    if host is None or not hasattr(host, "get"):
        return None
    values = host.get("wake_prefix")
    if values is None or isinstance(values, str):
        return None
    return [str(value) for value in values if str(value)]


_COMMAND_FILTERS = frozenset({"CommandFilter", "CommandGroupFilter", "RegexFilter"})


def command_dispatched(event) -> bool | None:
    """宿主有没有为这条消息派发指令 handler。

    ``WakingCheckStage`` 在插件运行前就把活跃 handler 写进
    ``activated_handlers`` 附加数据。这里只看 filter 的类名，不 import 宿主
    内部模块。返回 ``None`` 表示拿不到这份元信息，调用方必须保守处理。

    覆盖三种会抢走消息的指令过滤器（与 4.30.3 对齐）：

    * ``CommandFilter``：``/help`` 这类单条命令。
    * ``CommandGroupFilter``：``/ds help`` 这类命令组。
    * ``RegexFilter``：正则 handler。它**不受 wake_prefix 约束**（宿主
      ``regex.py`` 自己写明了这点），所以一条不带任何前缀的普通文字也可能
      被它派发；WebChat 上尤其明显，因为宿主本来就回复一切输入。

    只看 handler 自己是否带指令 filter：本插件自己的消息类型 handler 也在
    这个列表里，用它区分不了"是不是指令"。
    """
    getter = getattr(event, "get_extra", None)
    if not callable(getter):
        return None
    try:
        handlers = getter("activated_handlers")
    except Exception:
        return None
    if handlers is None:
        return None
    for handler in handlers:
        for event_filter in getattr(handler, "event_filters", ()) or ():
            if type(event_filter).__name__ in _COMMAND_FILTERS:
                return True
    return False


def is_native_chat(event, host) -> bool:
    """这条消息是否是 AstrBot 默认 LLM 会接住的那条聊天。

    这里是"宿主会不会自己回"，不是"这条消息该归谁"，所以判断必须贴着
    4.30 的实现走：

    * 通用平台看 ``event.message_str`` 是否以额外聊天前缀开头。唤醒前缀已被
      宿主剥离，因此 ``/c 你好`` 读到的是 ``c 你好``；而 ``/ds help`` 读到
      ``ds help``，不算聊天。用 Plain 消息段重建会忽略 At 的渲染文本，
      在 At 夹在两者中间时把宿主会丢弃的消息误判成聊天。
    * WebChat 走另一条分支：``matches_provider_wake_prefix`` 对它直接返回
      True，额外前缀根本不参与判断。所以这里在"确认没有派发指令"时才放手；
      拿不到 ``activated_handlers`` 就保守地不放手。
    * 额外前缀为空时宿主同样接纳一切，但那样无法区分普通聊天与指令，按保守
      策略继续抑制（见 README 的取舍说明）。
    """
    if not provider_enabled(host):
        return False
    if _platform_name(event) == "webchat":
        return command_dispatched(event) is False
    prefix = provider_chat_prefix(host)
    if not prefix:
        return False
    return host_text(event).startswith(prefix)


def ignored_prefix_match(event, config, host=None) -> tuple[str, str] | None:
    """命中的忽略前缀及其类型：``("core", "specific")`` / ``("/", "broad")``。

    两类前缀的含义不同，必须区分：

    * ``broad``：命中的条目就是宿主的机器人唤醒前缀（``wake_prefix``，通常
      是 ``/``）。它只说明"这是一条发往机器人的消息"，不说明消息归属于谁，
      所以还要再看 ``is_native_chat``。
    * ``specific``：用户显式列出的指令族前缀（``core``、``/core`` 等）。它们
      优先于宽泛的 ``/``，命中就一律忽略——哪怕剩下的文本恰好以宿主的额外
      聊天前缀开头。

    同时比对原始 Plain 文本和宿主视角的 ``message_str``：后者已被剥离唤醒
    前缀，``/core帮助`` 因此能命中具体条目 ``core``，不必再从原始文本里推算
    被吞掉的前缀。拿不到宿主配置时不认定任何宽泛前缀，一律按具体前缀忽略。
    """
    prefixes = _words(cfg.get(config, "trigger.ignored_prefixes", []))
    if not prefixes:
        return None
    raw = plain_text(event).lstrip()
    seen = host_text(event).lstrip()
    if not raw and not seen:
        return None
    broad = _bot_wake_prefixes(host) or []

    def hits(prefix: str) -> bool:
        return (bool(raw) and raw.startswith(prefix)) or (
            bool(seen) and seen.startswith(prefix)
        )

    specific = [prefix for prefix in prefixes if prefix not in broad and hits(prefix)]
    if specific:
        # 命中多条时取最长的一条，结果稳定且更贴近用户意图
        return max(specific, key=len), "specific"
    matched_broad = [prefix for prefix in prefixes if prefix in broad and hits(prefix)]
    if matched_broad:
        return max(matched_broad, key=len), "broad"
    return None


def is_ignored_prefix(event, config, host=None) -> bool:
    """消息是否落在忽略前缀里（``Gate.is_ignored_prefix`` 的模块级版本）。"""
    return ignored_prefix_match(event, config, host) is not None


@dataclass(frozen=True)
class GateResult:
    action: str
    reason: str
    trigger: str = "none"
    priority: int = 0


class Gate:
    """硬门控与触发判定。

    ``hard_check`` 只做与触发无关的硬性拦截；``check`` 在其结果之上再做
    直接呼唤、关键词、提问与概率判定。
    """

    def __init__(self):
        self._last_reply: dict[tuple, float] = {}
        self._reply_times: dict[tuple, list[float]] = {}
        self._seen: dict[str, float] = {}
        self._mutes: dict[tuple, float] = {}
        self._seen_ttl = 300.0

    def reset(self):
        self._last_reply.clear()
        self._reply_times.clear()
        self._seen.clear()
        self._mutes.clear()

    def mute(self, key, until: float) -> None:
        self._mutes[tuple(key)] = float(until)

    def unmute(self, key) -> None:
        self._mutes.pop(tuple(key), None)

    def muted(self, key, now: float) -> bool:
        until = self._mutes.get(tuple(key))
        if until is None:
            return False
        if until <= now:
            self._mutes.pop(tuple(key), None)
            return False
        return True

    @staticmethod
    def is_ignored_prefix(event, config) -> bool:
        """消息是否落在忽略前缀里。

        同时比对消息段原文和 ``event.message_str``：宿主会把唤醒前缀从后者
        就地删除（例如唤醒前缀为 ``c`` 时，``core帮助`` 会变成 ``ore帮助``），
        所以只看其中任何一个都会漏判。
        """
        return ignored_prefix_match(event, config) is not None

    @staticmethod
    def is_direct_address(event) -> bool:
        self_id = str(event.get_self_id())
        components = getattr(getattr(event, "message_obj", None), "message", None) or []
        for component in components:
            if str(getattr(component, "qq", "")) == self_id:
                return True
            if str(getattr(component, "sender_id", "")) == self_id:
                return True
        return False

    def _limited(self, key, config, bypass: bool, now: float) -> str | None:
        if bypass:
            return None
        cooldown = cfg.get(config, "decision.cooldown_ms", 3000) / 1000
        if now - self._last_reply.get(key, 0) < cooldown:
            return "cooldown"
        times = [t for t in self._reply_times.get(key, []) if now - t < _RATE_WINDOW]
        self._reply_times[key] = times
        if len(times) >= cfg.get(config, "decision.max_replies_per_minute", 6):
            return "rate_limited"
        return None

    def hard_check(self, event, config, now: float | None = None) -> GateResult | None:
        """只做硬门控；通过返回 ``None``，被拦截返回 skip 结果。"""
        now = time.time() if now is None else now
        key = ChatKey.from_event(event)
        if not cfg.chat_enabled(event, config):
            return GateResult("skip", "chat_disabled")
        if self.muted(key.as_tuple(), now):
            return GateResult("skip", "muted")
        direct = self.is_direct_address(event)
        text = (event.get_message_outline() or "").strip()
        if not text and not direct:
            return GateResult("skip", "empty")
        if self.is_ignored_prefix(event, config):
            return GateResult("skip", "command_prefix")
        if str(event.get_sender_id()) == str(event.get_self_id()):
            return GateResult("skip", "self")

        message_id = str(getattr(getattr(event, "message_obj", None), "message_id", "") or "")
        seen_key = (
            f"{event.get_platform_name()}:{event.get_self_id()}"
            f":{event.get_group_id() or event.get_sender_id()}:{message_id}"
        )
        self._seen = {k: t for k, t in self._seen.items() if now - t < self._seen_ttl}
        if message_id and seen_key in self._seen:
            return GateResult("skip", "duplicate")

        blacklist = _words(cfg.get(config, "trigger.blacklist_keywords", []))
        if any(word in text for word in blacklist):
            return GateResult("skip", "blacklist_keyword")

        limited = self._limited(key.as_tuple(), config, bypass=direct, now=now)
        if limited:
            return GateResult("skip", limited)
        # 仅在真正通过硬门控后才记入去重表，避免被冷却/限流拦下的消息被误判为重复
        if message_id:
            self._seen[seen_key] = now
        return None

    def check(self, event, config, now: float | None = None) -> GateResult:
        """硬门控 + 触发判定；并发拦截由调用方的 per-chat 锁负责。"""
        hard = self.hard_check(event, config, now)
        if hard is not None:
            return hard
        text = plain_text(event)
        if self.is_direct_address(event):
            return GateResult("candidate", "mentioned", "mention", 2)
        keywords = _words(cfg.get(config, "trigger.keywords", []))
        if any(word in text for word in keywords):
            return GateResult("candidate", "keyword", "keyword", 1)
        if _QUESTION.search(text):
            return GateResult("candidate", "question", "question", 1)
        probability = float(cfg.get(config, "trigger.probability", 0.0) or 0.0)
        if probability > 0 and random.random() < probability:
            return GateResult("candidate", "random", "random", 0)
        return GateResult("skip", "no_trigger")

    def record_reply(self, event, now: float | None = None) -> float:
        now = time.time() if now is None else now
        key = ChatKey.from_event(event).as_tuple()
        self._last_reply[key] = now
        # 顺带裁剪过期记录：直接呼唤会绕过 _limited，若只在那里裁剪，列表会无界增长
        times = [t for t in self._reply_times.get(key, []) if now - t < _RATE_WINDOW]
        times.append(now)
        self._reply_times[key] = times
        return now
