import asyncio
import time
import types
import unittest
from unittest.mock import patch

from tests._helpers import (
    RequestLLMMixin,
    _At,
    _Image,
    _Plain,
    install_astrbot_stub,
)

install_astrbot_stub()

from dialoguesoul.gate import plain_text
from dialoguesoul.models import ChatKey, ChatMessage
from dialoguesoul.plugin import DialoguesSoulPlugin
from dialoguesoul.wake import WakeLimits


class _FakeHandler:
    """Carries an event_filters list whose filter class name matches."""

    def __init__(self, filter_name):
        self.event_filters = [type(filter_name, (), {})()]


def _base_config():
    return {
        "enabled": True,
        "enable_all_groups": True,
        "trigger": {
            "strategy": "every_message",
            "proactive_delay_seconds": 0,
            "probability": 0.0,
            "keywords": [],
            "blacklist_keywords": [],
            "ignored_prefixes": [],
        },
        "decision": {"cooldown_ms": 0, "max_replies_per_minute": 99},
        "context": {
            "history_limit": 5,
            "image_caption": {"enabled": False},
            "forward": {"parse": False},
            "summary": {"enabled": False},
        },
        "persona": {"enabled": False},
        "wake": {"enabled": False},
    }


class FakeRepo:
    def __init__(self, history=None):
        self.history = list(history or [])
        self.appended = []
        self.recent_calls = []

    async def recent(self, *args, **kwargs):
        self.recent_calls.append(args)
        return list(self.history)

    async def append(self, message):
        self.appended.append(message)


class FakeJudge:
    def __init__(self, result=True):
        self.result = result
        self.calls = []

    async def __call__(self, event, history_text=""):
        self.calls.append((event, history_text))
        return self.result


class GrowingRepo(FakeRepo):
    async def append(self, message):
        await super().append(message)
        self.history.append(message)


class BlockingRepo(FakeRepo):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def recent(self, *args, **kwargs):
        self.recent_calls.append(args)
        self.calls += 1
        if self.calls == 1:
            self.entered.set()
            await self.release.wait()
        return []


class FakeEvent(RequestLLMMixin):
    def __init__(
        self, text="hello", message_id="m1", components=None, private=False
    ):
        self.private = private
        self.unified_msg_origin = "p:private:u" if private else "p:group:1"
        self.message_obj = types.SimpleNamespace(
            message=list(components)
            if components is not None
            else [_Plain(text=text)],
            message_id=message_id,
        )
        self.text = text
        self._extra = {}
        self._has_send_oper = True
        self.request = None
        self.call_llm = False

    def get_platform_name(self):
        return "p"

    def get_self_id(self):
        return "bot"

    def get_group_id(self):
        return None if self.private else "1"

    def get_sender_id(self):
        return "u"

    def get_sender_name(self):
        return "U"

    def is_private_chat(self):
        return self.private

    def get_message_outline(self):
        return self.text

    def set_extra(self, key, value):
        self._extra[key] = value

    def get_extra(self, key, default=None):
        return self._extra.get(key, default)


class UpstreamWakeEvent(FakeEvent):
    """Event with the extra state AstrBot's pipeline touches."""

    def __init__(self, original_text="core帮助", private=True):
        super().__init__(
            text=original_text,
            components=[_Plain(text=original_text)],
            private=private,
        )
        self.message_str = original_text
        self.is_at_or_wake_command = False
        self.is_wake = False
        self._has_send_oper = False
        self._stopped = False
        self._result = None
        self._consumed_wake_prefix = ""

    def should_call_llm(self, call_llm):
        self.call_llm = call_llm

    def stop_event(self):
        self._stopped = True

    def is_stopped(self):
        return self._stopped

    def get_result(self):
        return self._result


def apply_upstream_waking_check(event, wake_prefixes=("c",), record_consumed=True):
    """Mirror AstrBot 4.30.3 ``WakingCheckStage``.

    The stage strips the *bot* wake prefix from ``message_str`` in place, and
    leaves ``message_obj.message`` untouched, so the plugin still sees the raw
    Plain text. 4.30 additionally records the consumed prefix through
    ``set_extra("_consumed_wake_prefix", ...)``; ``record_consumed=False``
    models 4.29.1, which strips the same way but records nothing.

    Private messages are woken even without a prefix, which is why a handler
    that yields nothing falls through to the default LLM.
    """
    message_str = event.message_str.strip()
    event.message_str = message_str
    is_wake = event.is_wake
    for wake_prefix in [] if is_wake else wake_prefixes:
        if message_str.startswith(wake_prefix):
            if (
                not event.is_private_chat()
                and event.message_obj.message
                and isinstance(event.message_obj.message[0], _At)
                and str(event.message_obj.message[0].qq) not in ("bot", "all")
            ):
                break
            is_wake = True
            event.is_at_or_wake_command = True
            event.is_wake = True
            event.message_str = message_str[len(wake_prefix) :].strip()
            if wake_prefix and record_consumed:
                event.set_extra("_consumed_wake_prefix", wake_prefix)
            break
    if not is_wake and event.is_private_chat():
        is_wake = True
        event.is_wake = True
        event.is_at_or_wake_command = True
    return event


def default_llm_would_run(event):
    """Mirror ProcessStage's fall-through condition in AstrBot 4.30.3."""
    return (
        not event._has_send_oper
        and event.is_at_or_wake_command
        and not event.call_llm
        and (
            (event.get_result() and not event.is_stopped())
            or not event.get_result()
        )
    )


async def _collect(plugin, event):
    return [item async for item in plugin.handle_message(event)]


class FakeHostConfig(dict):
    """Stands in for AstrBot's effective per-session configuration."""


class FakeContext:
    """Minimal stand-in for AstrBot's ``Context`` with ``get_config(umo=...)``."""

    def __init__(self, host_config=None, per_umo=None):
        self.host_config = host_config
        self.per_umo = dict(per_umo or {})
        self.calls = []

    def get_config(self, umo=None):
        self.calls.append(umo)
        if umo in self.per_umo:
            return self.per_umo[umo]
        if self.host_config is None:
            raise KeyError(umo)
        return self.host_config


def upstream_host_config(
    wake_prefix=("/",), provider_wake_prefix="c", provider_enable=True
):
    """AstrBot core wake prefix plus the provider's extra chat prefix."""
    return FakeHostConfig(
        {
            "wake_prefix": list(wake_prefix),
            "provider_settings": {
                "enable": provider_enable,
                "wake_prefix": provider_wake_prefix,
            },
        }
    )


class PluginFlowTest(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, config=None, repo=None, context=None):
        return DialoguesSoulPlugin(
            context=context if context is not None else object(),
            config=config or _base_config(),
            repo=repo or FakeRepo(),
        )

    async def test_every_message_produces_decision_request(self):
        plugin = self._plugin()
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertIs(requests[0], event.request)
        self.assertEqual(event.get_extra("ds_request_kind"), "decision")
        self.assertTrue(event.call_llm)
        self.assertIsNone(event.request.func_tool)
        self.assertIn("tool_set", event.request_llm_kwargs)

    def _private_config(self, ignored_prefixes):
        config = _base_config()
        config["enabled_private"] = True
        config["trigger"]["ignored_prefixes"] = ignored_prefixes
        return config

    async def test_ignored_prefix_after_upstream_wake_strip_suppresses_default_llm(
        self,
    ):
        plugin = self._plugin(config=self._private_config(["core"]))
        event = apply_upstream_waking_check(UpstreamWakeEvent("core帮助"))

        # Upstream consumed the configured wake prefix "c" from message_str
        # only, so the visible text the plugin must match is still the Plain
        # component. Without a guard the default LLM fall-through runs.
        self.assertEqual(event.message_str, "ore帮助")
        self.assertEqual(event.message_obj.message[0].text, "core帮助")
        self.assertEqual(event.get_extra("_consumed_wake_prefix"), "c")
        self.assertTrue(default_llm_would_run(event))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    async def test_ignored_prefix_suppresses_default_llm_before_chat_lock(self):
        plugin = self._plugin(config=self._private_config(["core"]))
        event = apply_upstream_waking_check(UpstreamWakeEvent("core帮助"))
        key = ChatKey.from_event(event).as_tuple()
        lock = asyncio.Lock()
        await lock.acquire()
        plugin._locks[key] = lock
        try:
            requests = await _collect(plugin, event)
        finally:
            lock.release()

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    async def test_ignored_prefix_keeps_default_llm_when_scope_disabled(self):
        config = _base_config()
        config["enabled_private"] = False
        config["trigger"]["ignored_prefixes"] = ["core"]
        plugin = self._plugin(config=config)
        event = apply_upstream_waking_check(UpstreamWakeEvent("core帮助"))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertTrue(default_llm_would_run(event))

    async def test_ignored_ds_command_suppresses_default_llm_without_stopping(self):
        plugin = self._plugin(config=self._private_config(["/"]))
        event = apply_upstream_waking_check(UpstreamWakeEvent("/ds help"))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    async def test_ordinary_private_chat_still_yields_request_after_upstream_wake(
        self,
    ):
        plugin = self._plugin(config=self._private_config(["/"]))
        event = apply_upstream_waking_check(UpstreamWakeEvent("你好"))

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    # --- AstrBot 原生聊天链路（唤醒前缀 '/' + 额外聊天前缀 'c'）不应被截断 ---

    def _host_plugin(self, ignored_prefixes, private=True):
        config = self._private_config(ignored_prefixes) if private else self._group_config(
            ignored_prefixes
        )
        if private:
            config["trigger"]["strategy"] = "every_message"
        return self._plugin(config=config, context=FakeContext(upstream_host_config()))

    def _group_config(self, ignored_prefixes):
        config = _base_config()
        config["trigger"]["ignored_prefixes"] = ignored_prefixes
        return config

    def _private_woken(self, text, **kwargs):
        return apply_upstream_waking_check(
            UpstreamWakeEvent(text, private=True), wake_prefixes=("/",), **kwargs
        )

    def _group_woken(self, text, **kwargs):
        event = UpstreamWakeEvent(text, private=False)
        event.get_group_id = lambda: "1"
        event.unified_msg_origin = "p:group:1"
        return apply_upstream_waking_check(event, wake_prefixes=("/",), **kwargs)

    async def test_private_native_chat_is_left_to_astrbot(self):
        """`/c 你好`：'/' 被吞，剩下 'c 你好' 命中宿主的额外聊天前缀。"""
        plugin = self._host_plugin(["/"])
        event = self._private_woken("/c 你好")

        self.assertEqual(event.message_str, "c 你好")
        self.assertEqual(event.get_extra("_consumed_wake_prefix"), "/")
        self.assertTrue(default_llm_would_run(event))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertIsNone(event.request)
        # 关键：不设 call_llm、不终止事件，ProcessStage 才会照常走默认 LLM
        self.assertFalse(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertTrue(default_llm_would_run(event))

    async def test_group_native_chat_is_left_to_astrbot(self):
        plugin = self._host_plugin(["/"], private=False)
        event = self._group_woken("/c 你好")

        self.assertEqual(event.message_str, "c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertTrue(default_llm_would_run(event))

    async def test_private_native_chat_with_specific_core_entries(self):
        plugin = self._host_plugin(["core", "/core", "/"])
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertTrue(default_llm_would_run(event))

    async def test_group_native_chat_with_specific_core_entries(self):
        plugin = self._host_plugin(["core", "/core", "/"], private=False)
        event = self._group_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertTrue(default_llm_would_run(event))

    async def test_ds_help_stays_ignored_even_with_consumed_slash(self):
        """`/ds help` 剥离后是 'ds help'，不是宿主聊天，必须继续抑制回落。"""
        plugin = self._host_plugin(["/"])
        event = self._private_woken("/ds help")

        self.assertEqual(event.message_str, "ds help")
        self.assertEqual(event.get_extra("_consumed_wake_prefix"), "/")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    async def test_group_ds_help_stays_ignored(self):
        plugin = self._host_plugin(["core", "/core", "/"], private=False)
        event = self._group_woken("/ds help")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_core_help_ignored_despite_looking_like_chat_prefix(self):
        """`/core帮助` 剥离后以 'c' 开头，但显式条目 'core' 优先级更高。"""
        plugin = self._host_plugin(["core", "/"])
        event = self._private_woken("/core帮助")

        self.assertEqual(event.message_str, "core帮助")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    async def test_core_help_ignored_on_host_without_consumed_extra(self):
        """4.29.1 只剥离 message_str、不记录 consumed：core 前缀仍须忽略。

        v1.4.5 依赖"原始 Plain 文本"判断，因此在本用例下也能命中；这里锁定
        的是新实现不能因为读不到 consumed extra 就丢掉这条能力。
        """
        plugin = self._host_plugin(["core", "/"])
        event = self._private_woken("/core帮助", record_consumed=False)

        self.assertEqual(event.message_str, "core帮助")
        self.assertIsNone(event.get_extra("_consumed_wake_prefix"))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_native_chat_still_deferred_on_host_without_consumed_extra(self):
        """4.29.1 不写 consumed extra，但 message_str 同样被剥离，仍应放手。"""
        plugin = self._host_plugin(["/"])
        event = self._private_woken("/c 你好", record_consumed=False)

        self.assertEqual(event.message_str, "c 你好")
        self.assertIsNone(event.get_extra("_consumed_wake_prefix"))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertTrue(default_llm_would_run(event))

    async def test_ds_help_still_ignored_on_host_without_consumed_extra(self):
        plugin = self._host_plugin(["/"])
        event = self._private_woken("/ds help", record_consumed=False)

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_bare_core_help_is_ignored_not_treated_as_chat(self):
        plugin = self._host_plugin(["core", "/"])
        event = self._private_woken("core帮助")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_core_entry_after_broad_slash_still_wins(self):
        plugin = self._host_plugin(["/", "core"])
        event = self._private_woken("/core帮助")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_native_chat_keeps_ignoring_when_host_config_missing(self):
        """读不到宿主配置时保守处理：仍按忽略前缀抑制默认回落。"""
        plugin = self._plugin(
            config=self._private_config(["/"]), context=FakeContext(None)
        )
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_native_chat_keeps_ignoring_without_get_config(self):
        plugin = self._plugin(config=self._private_config(["/"]), context=object())
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)

    async def test_native_chat_needs_configured_provider_prefix(self):
        """未配置额外聊天前缀时 `/c 你好` 无法确认归属，保持抑制。"""
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        host = upstream_host_config(provider_wake_prefix="")
        plugin = self._plugin(config=config, context=FakeContext(host))
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)

    async def test_native_chat_needs_bot_wake_prefix_list(self):
        """宿主配置缺 wake_prefix（或写成字符串）时同样保守处理。"""
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        host = FakeHostConfig(
            {"provider_settings": {"enable": True, "wake_prefix": "c"}}
        )
        plugin = self._plugin(config=config, context=FakeContext(host))
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)

    async def test_native_chat_needs_provider_enabled(self):
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        host = upstream_host_config(provider_enable=False)
        plugin = self._plugin(config=config, context=FakeContext(host))
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)

    async def test_mention_between_wake_and_chat_prefix_is_not_deferred(self):
        """MEDIUM-1：aiocqhttp 把非机器人 At 渲染进 message_str，宿主不认聊天。

        `/c 你好` 前面带一个非 self 的 At 时，message_str 形如
        `` @路人(20001) 你好``，宿主的前缀判断因此不成立、本来会丢弃这条
        消息。若本插件改按"去掉 At 后的 Plain 文本"判断，就会误把事件让给
        宿主，结果谁都不回——比 v1.4.5 的额外回复更糟。
        """
        plugin = self._host_plugin(["/"])
        event = self._private_woken("@路人 /c 你好")
        event.message_obj.message = [_At(qq="20001"), _Plain(text="/c 你好")]
        event.message_str = " @路人(20001) 你好"
        event.set_extra("_consumed_wake_prefix", "/")

        self.assertTrue(plain_text(event).startswith("/c"))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_at_self_then_chat_prefix_is_still_native(self):
        """@ 机器人本身会被宿主从 message_str 里去掉，剩下仍是聊天前缀。"""
        plugin = self._host_plugin(["/"])
        event = self._private_woken("/c 你好")
        event.message_obj.message = [_At(qq="bot"), _Plain(text="/c 你好")]
        self.assertTrue(event.message_str.startswith("c"))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertTrue(default_llm_would_run(event))

    async def test_webchat_native_chat_is_left_to_astrbot(self):
        """WebChat 上宿主无视额外前缀，普通输入应由宿主回复。

        `/你好` 被唤醒阶段吞掉 `/` 后只剩 `你好`；宿主对 webchat 直接放行，
        会自己回复。若宽泛 `/` 的抑制照旧生效，这条聊天就没人回了。
        """
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        plugin = self._plugin(config=config, context=FakeContext(upstream_host_config()))
        event = self._private_woken("/你好")
        event.get_platform_name = lambda: "webchat"
        event.unified_msg_origin = "webchat:private:u"
        event.set_extra("activated_handlers", [])

        self.assertEqual(event.message_str, "你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertTrue(default_llm_would_run(event))

    async def test_webchat_dispatched_command_still_keeps_suppression(self):
        """WebChat 上被派发的指令不允许借"宿主会回"再触发一次默认 LLM。"""
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        plugin = self._plugin(config=config, context=FakeContext(upstream_host_config()))
        event = apply_upstream_waking_check(
            UpstreamWakeEvent("/ds help", private=True), wake_prefixes=()
        )
        event.get_platform_name = lambda: "webchat"
        event.unified_msg_origin = "webchat:private:u"
        event.set_extra("activated_handlers", [_FakeHandler("CommandGroupFilter")])

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(default_llm_would_run(event))

    async def test_webchat_dispatched_regex_filter_keeps_suppression(self):
        """WebChat：被 RegexFilter 派发的消息不能默认模型兜底。

        正则 handler 不受唤醒前缀约束，`/签到` 会被它接走。若不把
        ``RegexFilter`` 认作指令，`command_dispatched` 会误报"没有指令"，
        于是本插件放手、宿主再回一遍默认模型——同一条消息出现两次回复。
        """
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        plugin = self._plugin(config=config, context=FakeContext(upstream_host_config()))
        event = self._private_woken("/签到")
        event.get_platform_name = lambda: "webchat"
        event.unified_msg_origin = "webchat:private:u"
        event.set_extra("activated_handlers", [_FakeHandler("RegexFilter")])

        self.assertEqual(event.message_str, "签到")
        self.assertTrue(default_llm_would_run(event))

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertFalse(default_llm_would_run(event))

    async def test_webchat_regex_dispatch_without_ignored_prefix_is_unaffected(self):
        """没命中忽略前缀时照旧由本插件回复，正则派发不改变这条路径。"""
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        plugin = self._plugin(config=config, context=FakeContext(upstream_host_config()))
        event = self._private_woken("签到")
        event.get_platform_name = lambda: "webchat"
        event.unified_msg_origin = "webchat:private:u"
        event.set_extra("activated_handlers", [_FakeHandler("RegexFilter")])

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertTrue(event.call_llm)

    async def test_webchat_regex_dispatch_respects_per_session_prefixes(self):
        """换一套前缀配置，正则派发的判定不变。"""
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        context = FakeContext(
            per_umo={
                "webchat:private:u": upstream_host_config(("/",), "c"),
                "p:group:2": upstream_host_config(("!",), "ask"),
            }
        )
        plugin = self._plugin(config=config, context=context)

        dispatched = self._private_woken("/签到")
        dispatched.get_platform_name = lambda: "webchat"
        dispatched.unified_msg_origin = "webchat:private:u"
        dispatched.message_obj.message_id = "d1"
        dispatched.set_extra("activated_handlers", [_FakeHandler("RegexFilter")])

        chat = self._private_woken("/你好")
        chat.get_platform_name = lambda: "webchat"
        chat.unified_msg_origin = "webchat:private:u"
        chat.message_obj.message_id = "c1"
        chat.set_extra("activated_handlers", [])

        dispatched_requests = await _collect(plugin, dispatched)
        chat_requests = await _collect(plugin, chat)

        # 同一 UMO、同一份宿主配置：正则派发被抑制，普通聊天交还宿主
        self.assertEqual(dispatched_requests, [])
        self.assertTrue(dispatched.call_llm)
        self.assertFalse(default_llm_would_run(dispatched))

        self.assertEqual(chat_requests, [])
        self.assertFalse(chat.call_llm)
        self.assertTrue(default_llm_would_run(chat))

    async def test_webchat_without_handler_metadata_stays_conservative(self):
        """拿不到 activated_handlers 时不放手，避免给指令多回一次 LLM。"""
        config = self._private_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        plugin = self._plugin(config=config, context=FakeContext(upstream_host_config()))
        event = self._private_woken("/你好")
        event.get_platform_name = lambda: "webchat"
        event.unified_msg_origin = "webchat:private:u"

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertTrue(event.call_llm)

    async def test_webchat_ordinary_text_without_ignored_prefix_is_unaffected(self):
        plugin = self._plugin(
            config=self._private_config([]), context=FakeContext(upstream_host_config())
        )
        event = self._private_woken("你好")
        event.get_platform_name = lambda: "webchat"
        event.unified_msg_origin = "webchat:private:u"

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertTrue(event.call_llm)

    async def test_ordinary_private_chat_unaffected_by_native_chat_guard(self):
        """普通私聊（没有吞掉任何前缀）仍然由本插件回复。"""
        plugin = self._host_plugin(["core", "/"])
        event = self._private_woken("你好")

        self.assertIsNone(event.get_extra("_consumed_wake_prefix"))

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertTrue(event.call_llm)

    async def test_ordinary_group_chat_unaffected_by_native_chat_guard(self):
        plugin = self._host_plugin(["/"], private=False)
        event = self._group_woken("触发了")

        self.assertIsNone(event.get_extra("_consumed_wake_prefix"))

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertTrue(event.call_llm)

    async def test_per_umo_effective_config_drives_the_decision(self):
        """同一插件实例、不同会话的生效配置不同，判定必须跟着会话走。

        两个会话的机器人唤醒前缀都是 `/`，但额外聊天前缀不同：
        A（群 1）为 `c`，B（群 2）为 `ask`。同一句 `/c 你好` 在 A 里是宿主
        自己的聊天、在 B 里不是；硬编码 `/c` 会让 B 也放手，导致没人回复。
        另在 B 里验证 `!ask` 这种与本机配置无关的前缀不会被误认。
        """
        config = self._group_config(["/"])
        config["trigger"]["strategy"] = "every_message"
        context = FakeContext(
            per_umo={
                "p:group:1": upstream_host_config(("/",), "c"),
                "p:group:2": upstream_host_config(("/",), "ask"),
            }
        )
        plugin = self._plugin(config=config, context=context)

        event_a = self._group_woken("/c 你好")
        event_a.unified_msg_origin = "p:group:1"
        event_a.message_obj.message_id = "a1"

        event_b_slash = self._group_woken("/c 你好")
        event_b_slash.unified_msg_origin = "p:group:2"
        event_b_slash.message_obj.message_id = "b1"

        event_b_ask = self._group_woken("/ask 你好")
        event_b_ask.unified_msg_origin = "p:group:2"
        event_b_ask.message_obj.message_id = "b2"

        requests_a = await _collect(plugin, event_a)
        requests_b_slash = await _collect(plugin, event_b_slash)
        requests_b_ask = await _collect(plugin, event_b_ask)

        # A：`/c 你好` 命中 A 的额外聊天前缀 → 宿主自己的聊天，完全放手
        self.assertEqual(event_a.message_str, "c 你好")
        self.assertEqual(requests_a, [])
        self.assertFalse(event_a.call_llm)
        self.assertTrue(default_llm_would_run(event_a))

        # B：`/c 你好` 不以 B 的 `ask` 开头 → 仍按忽略前缀抑制
        self.assertEqual(event_b_slash.message_str, "c 你好")
        self.assertEqual(requests_b_slash, [])
        self.assertTrue(event_b_slash.call_llm)
        self.assertFalse(default_llm_would_run(event_b_slash))

        # B：`/ask 你好` 才是 B 的原生聊天
        self.assertEqual(event_b_ask.message_str, "ask 你好")
        self.assertEqual(requests_b_ask, [])
        self.assertFalse(event_b_ask.call_llm)
        self.assertTrue(default_llm_would_run(event_b_ask))

        # 每次判定都按各自 UMO 取配置，没有共用缓存
        self.assertIn("p:group:1", context.calls)
        self.assertIn("p:group:2", context.calls)

    async def test_scope_disabled_never_touches_call_llm_or_stops(self):
        """本插件未启用该会话时完全不管，交给 AstrBot 自己决定。"""
        config = _base_config()
        config["enabled_private"] = False
        config["trigger"]["ignored_prefixes"] = ["/"]
        plugin = self._plugin(config=config, context=FakeContext(upstream_host_config()))
        event = self._private_woken("/c 你好")

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertFalse(event.call_llm)
        self.assertFalse(event.is_stopped())
        self.assertTrue(default_llm_would_run(event))

    async def test_proactive_delay_waits_and_merges_wait_window_images(self):
        repo = GrowingRepo()
        repo.history.append(
            ChatMessage(
                platform="p",
                self_id="bot",
                chat_type="group",
                chat_id="1",
                message_id="old",
                sender_id="v",
                sender_name="V",
                timestamp=0,
                components=[{"type": "image", "url": "http://old"}],
            )
        )
        config = _base_config()
        config["trigger"]["proactive_delay_seconds"] = 5
        plugin = self._plugin(config=config, repo=repo)
        event = FakeEvent(
            "看图", "m1", components=[_Plain(text="看图"), _Image(url="http://now")]
        )
        waits = []

        async def fake_wait(cancel, delay):
            waits.append(delay)
            await repo.append(
                ChatMessage(
                    platform="p",
                    self_id="bot",
                    chat_type="group",
                    chat_id="1",
                    message_id="m2",
                    sender_id="v",
                    sender_name="V",
                    timestamp=time.time() + 0.01,
                    components=[
                        {"type": "plain", "text": "wait"},
                        {"type": "image", "url": "http://wait"},
                    ],
                )
            )
            return False

        with patch.object(plugin, "_wait_delay", fake_wait):
            requests = await _collect(plugin, event)

        self.assertEqual(waits, [5])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].image_urls, ["http://now", "http://wait"])
        self.assertIn("wait", requests[0].system_prompt)

    async def test_direct_address_skips_proactive_delay(self):
        config = _base_config()
        config["trigger"]["proactive_delay_seconds"] = 5
        plugin = self._plugin(config=config)
        event = FakeEvent(
            "hi", "m1", components=[_Plain(text="hi"), _At(qq="bot")]
        )
        waits = []

        async def fake_wait(cancel, delay):
            waits.append(delay)
            return False

        with patch.object(plugin, "_wait_delay", fake_wait):
            requests = await _collect(plugin, event)

        self.assertEqual(waits, [])
        self.assertEqual(len(requests), 1)
        self.assertEqual(event.get_extra("ds_request_kind"), "normal")

    async def test_direct_address_cancels_pending_proactive_delay(self):
        config = _base_config()
        config["trigger"]["proactive_delay_seconds"] = 5
        plugin = self._plugin(config=config)
        proactive = FakeEvent("proactive", "m1")
        direct = FakeEvent(
            "direct", "m2", components=[_Plain(text="direct"), _At(qq="bot")]
        )

        proactive_task = asyncio.create_task(_collect(plugin, proactive))
        for _ in range(100):
            if getattr(plugin, "_delay_cancels", {}):
                break
            await asyncio.sleep(0.001)

        direct_task = asyncio.create_task(_collect(plugin, direct))
        try:
            proactive_requests, direct_requests = await asyncio.wait_for(
                asyncio.gather(proactive_task, direct_task), 1
            )
        finally:
            for task in (proactive_task, direct_task):
                if not task.done():
                    task.cancel()

        self.assertEqual(proactive_requests, [])
        self.assertEqual(len(direct_requests), 1)
        self.assertEqual(direct.get_extra("ds_request_kind"), "normal")

    async def test_proactive_delay_zero_skips_sleep(self):
        plugin = self._plugin()
        event = FakeEvent()
        waits = []

        async def fake_wait(cancel, delay):
            waits.append(delay)
            return False

        with patch.object(plugin, "_wait_delay", fake_wait):
            requests = await _collect(plugin, event)

        self.assertEqual(waits, [])
        self.assertEqual(len(requests), 1)
        self.assertEqual(event.get_extra("ds_request_kind"), "decision")

    async def test_intervention_judge_blocks_proactive_reply(self):
        config = _base_config()
        config["extra_prompt"] = {
            "enabled": True,
            "text": "只回复技术问题",
            "provider_id": "",
        }
        plugin = self._plugin(config=config)
        judge = FakeJudge(False)
        plugin.intervention_judge = judge
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertIsNone(event.request)
        self.assertEqual(len(judge.calls), 1)
        self.assertIsNone(event.get_extra("ds_request_kind"))

    async def test_intervention_judge_allows_proactive_reply(self):
        config = _base_config()
        config["extra_prompt"] = {
            "enabled": True,
            "text": "只回复技术问题",
            "provider_id": "",
        }
        plugin = self._plugin(config=config)
        judge = FakeJudge(True)
        plugin.intervention_judge = judge
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertEqual(event.get_extra("ds_request_kind"), "proactive_reply")
        self.assertEqual(event.get_extra("ds_reply_format"), "plain")
        self.assertIn("[回复要求]", requests[0].system_prompt)
        self.assertNotIn("[参与判断]", requests[0].system_prompt)
        self.assertEqual(len(judge.calls), 1)

    async def test_intervention_judge_sees_wait_window_history(self):
        repo = GrowingRepo()
        config = _base_config()
        config["trigger"]["proactive_delay_seconds"] = 5
        config["extra_prompt"] = {
            "enabled": True,
            "text": "只回复技术问题",
            "provider_id": "",
        }
        plugin = self._plugin(config=config, repo=repo)
        judge = FakeJudge(False)
        plugin.intervention_judge = judge
        event = FakeEvent()

        async def fake_wait(cancel, delay):
            await repo.append(
                ChatMessage(
                    platform="p",
                    self_id="bot",
                    chat_type="group",
                    chat_id="1",
                    message_id="m2",
                    sender_id="v",
                    sender_name="V",
                    timestamp=time.time() + 0.01,
                    components=[{"type": "plain", "text": "wait-context"}],
                )
            )
            return False

        with patch.object(plugin, "_wait_delay", fake_wait):
            requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertEqual(len(judge.calls), 1)
        self.assertIn("wait-context", judge.calls[0][1])

    async def test_private_chat_replies_immediately_without_decision_protocol(self):
        config = _base_config()
        config["enabled_private"] = True
        config["trigger"]["proactive_delay_seconds"] = 5
        config["trigger"]["strategy"] = "rules"
        plugin = self._plugin(config=config)
        event = FakeEvent(private=True)
        waits = []

        async def fake_wait(cancel, delay):
            waits.append(delay)
            return False

        with patch.object(plugin, "_wait_delay", fake_wait):
            requests = await _collect(plugin, event)

        self.assertEqual(waits, [])
        self.assertEqual(len(requests), 1)
        self.assertEqual(event.get_extra("ds_request_kind"), "normal")
        self.assertNotIn("[参与判断]", requests[0].system_prompt)

    async def test_private_chat_normal_reply_starts_wake_session(self):
        config = _base_config()
        config["enabled_private"] = True
        config["wake"] = {"enabled": True}
        plugin = self._plugin(config=config)
        event = FakeEvent(private=True)

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        wake_meta = event.get_extra("ds_wake")
        self.assertTrue(wake_meta["starts_session"])
        self.assertIsNotNone(wake_meta["limits"])

    async def test_private_chat_in_wake_session_waits_but_skips_decision_protocol(self):
        config = _base_config()
        config["enabled_private"] = True
        config["trigger"]["proactive_delay_seconds"] = 5
        config["wake"] = {"enabled": True}
        config["extra_prompt"] = {"enabled": True, "text": "只回复技术问题"}
        plugin = self._plugin(config=config)
        judge = FakeJudge(True)
        plugin.intervention_judge = judge
        key = ("p", "bot", "private", "u")
        limits = WakeLimits(300, 5, 120)
        plugin.wake.reserve(key, limits, "s1")
        plugin.wake.record_delivery(key, limits, "s1", starts_session=True)
        event = FakeEvent(private=True)
        waits = []

        async def fake_wait(cancel, delay):
            waits.append(delay)
            return False

        with patch.object(plugin, "_wait_delay", fake_wait):
            requests = await _collect(plugin, event)

        self.assertEqual(waits, [5.0])
        self.assertEqual(len(requests), 1)
        self.assertEqual(event.get_extra("ds_request_kind"), "normal")
        self.assertNotIn("[参与判断]", requests[0].system_prompt)
        self.assertEqual(judge.calls, [])

    async def test_cancel_pending_interrupts_delay(self):
        config = _base_config()
        config["trigger"]["proactive_delay_seconds"] = 5
        plugin = self._plugin(config=config)
        event = FakeEvent()
        key = ("p", "bot", "group", "1")
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_wait(cancel, delay):
            started.set()
            await release.wait()
            return cancel.is_set()

        with patch.object(plugin, "_wait_delay", fake_wait):
            task = asyncio.create_task(_collect(plugin, event))
            await asyncio.wait_for(started.wait(), 1)
            self.assertTrue(plugin.cancel_pending(key))
            release.set()
            requests = await asyncio.wait_for(task, 1)

        self.assertEqual(requests, [])

    async def test_direct_address_skips_intervention_judge(self):
        config = _base_config()
        config["extra_prompt"] = {
            "enabled": True,
            "text": "只回复技术问题",
            "provider_id": "",
        }
        plugin = self._plugin(config=config)
        judge = FakeJudge(False)
        plugin.intervention_judge = judge
        event = FakeEvent(
            "hi", "m1", components=[_Plain(text="hi"), _At(qq="bot")]
        )

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertEqual(event.get_extra("ds_request_kind"), "normal")
        self.assertEqual(judge.calls, [])

    async def test_wake_non_direct_uses_intervention_judge(self):
        config = _base_config()
        config["wake"]["enabled"] = True
        config["extra_prompt"] = {
            "enabled": True,
            "text": "只回复技术问题",
            "provider_id": "",
        }
        plugin = self._plugin(config=config)
        judge = FakeJudge(False)
        plugin.intervention_judge = judge
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertEqual(len(judge.calls), 1)
        key = ("p", "bot", "group", "1")
        self.assertIsNone(plugin.wake.get(key))
        self.assertNotIn(key, plugin.wake._reserved)

    async def test_successful_send_records_cooldown_for_next_candidate(self):
        config = _base_config()
        config["decision"]["cooldown_ms"] = 3000
        plugin = self._plugin(config=config)
        first = FakeEvent("first", "m1")
        await _collect(plugin, first)
        first._result = types.SimpleNamespace(chain=[_Plain(text="reply")])
        await plugin.hooks.after_message_sent(first)

        second = FakeEvent("second", "m2")
        requests = await _collect(plugin, second)

        self.assertEqual(requests, [])
        self.assertIsNone(second.request)

    async def test_rules_without_trigger_produces_no_request(self):
        config = _base_config()
        config["trigger"]["strategy"] = "rules"
        plugin = self._plugin(config=config)
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(requests, [])
        self.assertIsNone(event.request)
        self.assertIsNone(event.get_extra("ds_request_kind"))

    async def test_non_direct_skips_while_lock_held_and_direct_waits(self):
        repo = BlockingRepo()
        plugin = self._plugin(repo=repo)
        first_event = FakeEvent("first", "m1")
        skipped_event = FakeEvent("second", "m2")
        direct_event = FakeEvent(
            "third",
            "m3",
            components=[_Plain(text="third"), _At(qq="bot")],
        )

        first_task = asyncio.create_task(_collect(plugin, first_event))
        await asyncio.wait_for(repo.entered.wait(), 1)
        key = ("p", "bot", "group", "1")
        self.assertTrue(plugin._locks[key].locked())

        skipped = await asyncio.wait_for(_collect(plugin, skipped_event), 1)
        self.assertEqual(skipped, [])
        self.assertIsNone(skipped_event.request)

        direct_task = asyncio.create_task(_collect(plugin, direct_event))
        await asyncio.sleep(0.05)
        self.assertIsNone(direct_event.request)

        repo.release.set()
        first_requests, direct_requests = await asyncio.wait_for(
            asyncio.gather(first_task, direct_task), 1
        )

        self.assertEqual(len(first_requests), 1)
        self.assertEqual(first_event.get_extra("ds_request_kind"), "decision")
        self.assertEqual(len(direct_requests), 1)
        self.assertEqual(direct_event.get_extra("ds_request_kind"), "normal")

    async def test_direct_message_proceeds_after_lock_wait_timeout(self):
        repo = BlockingRepo()
        plugin = self._plugin(repo=repo)
        first = asyncio.create_task(_collect(plugin, FakeEvent("first", "m1")))
        await asyncio.wait_for(repo.entered.wait(), 1)
        direct = FakeEvent(
            "third",
            "m3",
            components=[_Plain(text="third"), _At(qq="bot")],
        )

        with patch("dialoguesoul.plugin._LOCK_WAIT_SECONDS", 0.05), patch(
            "dialoguesoul.plugin._warn_lock_timeout"
        ) as warn:
            requests = await asyncio.wait_for(_collect(plugin, direct), 2)

        self.assertEqual(len(requests), 1)
        warn.assert_called_once()
        repo.release.set()
        await asyncio.wait_for(first, 1)

    async def test_user_message_is_saved_before_routing(self):
        repo = FakeRepo()
        plugin = self._plugin(repo=repo)
        event = FakeEvent("hello", "m9")

        await _collect(plugin, event)

        self.assertEqual(len(repo.appended), 1)
        message = repo.appended[0]
        self.assertEqual(
            (message.platform, message.self_id, message.chat_type, message.chat_id),
            ("p", "bot", "group", "1"),
        )
        self.assertEqual(message.message_id, "m9")
        self.assertEqual((message.sender_id, message.sender_name), ("u", "U"))
        self.assertEqual(message.components, [{"type": "plain", "text": "hello"}])

    async def test_wake_enabled_reserves_first_decision_session(self):
        config = _base_config()
        config["wake"]["enabled"] = True
        plugin = self._plugin(config=config)
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        wake_meta = event.get_extra("ds_wake")
        self.assertTrue(wake_meta["starts_session"])
        self.assertTrue(wake_meta["session_id"])
        self.assertIsNotNone(wake_meta["limits"])
        key = ("p", "bot", "group", "1")
        self.assertIsNone(plugin.wake.get(key))
        self.assertTrue(
            plugin.wake.record_delivery(
                key,
                wake_meta["limits"],
                wake_meta["session_id"],
                starts_session=True,
            )
        )
        self.assertEqual(plugin.wake.get(key).session_id, wake_meta["session_id"])

    async def test_wake_first_reply_uses_final_prompt_when_cap_is_one(self):
        config = _base_config()
        config["wake"] = {
            "enabled": True,
            "max_replies": 1,
            "final_reply_prompt": "请自然收尾",
        }
        plugin = self._plugin(config=config)
        event = FakeEvent()

        requests = await _collect(plugin, event)

        self.assertEqual(len(requests), 1)
        self.assertIn("[唤醒收尾提示]", requests[0].system_prompt)
        self.assertIn("请自然收尾", requests[0].system_prompt)

    async def test_handle_message_clears_expired_wake_sessions(self):
        config = _base_config()
        config["wake"]["enabled"] = True
        plugin = self._plugin(config=config)
        key = ("p", "bot", "group", "1")
        limits = WakeLimits(1, 5, 120)
        plugin.wake.reserve(key, limits, "s1", now=0)
        plugin.wake.record_delivery(key, limits, "s1", starts_session=True, now=0)
        self.assertIn(key, plugin.wake._sessions)

        await _collect(plugin, FakeEvent())

        self.assertNotIn(key, plugin.wake._sessions)

    async def test_prune_idle_removes_unlocked_chat_lock(self):
        plugin = self._plugin()
        await _collect(plugin, FakeEvent())
        key = ("p", "bot", "group", "1")
        self.assertIn(key, plugin._locks)
        self.assertIn(key, plugin._lock_seen)

        removed = plugin.prune_idle(now=time.time() + 4000, ttl=3600)

        self.assertEqual(removed, 1)
        self.assertNotIn(key, plugin._locks)
        self.assertNotIn(key, plugin._lock_seen)

    async def test_keywords_warn_when_strategy_is_not_rules(self):
        config = _base_config()
        config["trigger"]["strategy"] = "interest"
        config["trigger"]["keywords"] = ["开服"]

        with patch("dialoguesoul.plugin.warn_once") as warn:
            self._plugin(config=config)

        warn.assert_called_once()
        key, message = warn.call_args[0][:2]
        self.assertEqual(key, "dialoguesoul.trigger.keywords")
        self.assertIn("rules", message)
        self.assertIn("interest", message)

    async def test_keywords_do_not_warn_under_rules_strategy(self):
        config = _base_config()
        config["trigger"]["strategy"] = "rules"
        config["trigger"]["keywords"] = ["开服"]

        with patch("dialoguesoul.plugin.warn_once") as warn:
            self._plugin(config=config)

        warn.assert_not_called()


if __name__ == "__main__":
    unittest.main()
