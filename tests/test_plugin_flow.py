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

from dialoguesoul.models import ChatKey, ChatMessage
from dialoguesoul.plugin import DialoguesSoulPlugin
from dialoguesoul.wake import WakeLimits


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


def apply_upstream_waking_check(event, wake_prefixes=("c",)):
    """Mirror AstrBot 4.30.3 WakingCheckStage for a private message.

    The upstream stage strips the wake prefix from ``message_str`` in place,
    records ``_consumed_wake_prefix`` and leaves ``message_obj.message``
    untouched. Private messages are then woken even without a prefix, which
    is why a handler that yields nothing falls through to the default LLM.
    """
    message_str = event.message_str.strip()
    event.message_str = message_str
    is_wake = event.is_wake
    for wake_prefix in [] if is_wake else wake_prefixes:
        if message_str.startswith(wake_prefix):
            is_wake = True
            event.is_at_or_wake_command = True
            event.is_wake = True
            event.message_str = message_str[len(wake_prefix) :].strip()
            if wake_prefix:
                event._consumed_wake_prefix = wake_prefix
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


class PluginFlowTest(unittest.IsolatedAsyncioTestCase):
    def _plugin(self, config=None, repo=None):
        return DialoguesSoulPlugin(
            context=object(),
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
        self.assertEqual(event._consumed_wake_prefix, "c")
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
