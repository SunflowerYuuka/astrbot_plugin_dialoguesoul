import types
import unittest

from tests._helpers import _At, _Plain, _Reply, install_astrbot_stub

install_astrbot_stub()

from dialoguesoul import config as cfg
from dialoguesoul.gate import (
    Gate,
    command_dispatched,
    consumed_wake_prefix,
    ignored_prefix_match,
    is_ignored_prefix,
    is_native_chat,
    plain_text,
    provider_chat_prefix,
)
from dialoguesoul.models import ChatKey


class E:
    def __init__(self, text="hi", components=None, private=False, message_id="m1"):
        self.text = text
        self.message_obj = types.SimpleNamespace(message=components or [], message_id=message_id)
        self.private = private
        self.message_str = text
        self._extra = {}

    def set_extra(self, key, value):
        self._extra[key] = value

    def get_extra(self, key, default=None):
        return self._extra.get(key, default)

    def get_platform_name(self):
        return "p"

    def get_self_id(self):
        return "bot"

    def get_sender_id(self):
        return "u"

    def get_group_id(self):
        return None if self.private else "1"

    def is_private_chat(self):
        return self.private

    def get_message_outline(self):
        return self.text


def mention(text="hi", message_id="m1"):
    return E(text, [_At(qq="bot")], message_id=message_id)


def config(**overrides):
    base = {
        "enabled": True,
        "enable_all_groups": True,
        "enabled_private": True,
        "trigger": {
            "probability": 0.0,
            "keywords": ["触发"],
            "blacklist_keywords": ["拉黑"],
            "ignored_prefixes": ["/"],
        },
        "decision": {"cooldown_ms": 3000, "max_replies_per_minute": 6},
    }
    base.update(overrides)
    return base


class HardCheckTest(unittest.TestCase):
    def setUp(self):
        self.gate = Gate()

    def test_hard_check_passes_message_without_trigger(self):
        self.assertIsNone(self.gate.hard_check(E("hi"), config()))

    def test_hard_check_skips_ignored_prefix(self):
        result = self.gate.hard_check(E("/help"), config())
        self.assertEqual((result.action, result.reason), ("skip", "command_prefix"))

    def test_hard_check_skips_command_after_at_prefix(self):
        event = E(
            "@bot /ds help",
            components=[_At(qq="bot"), _Plain(text="/ds help")],
        )
        result = self.gate.hard_check(event, config())
        self.assertEqual((result.action, result.reason), ("skip", "command_prefix"))

    def test_default_config_ignores_slash_prefix(self):
        data = config()
        data["trigger"]["ignored_prefixes"] = cfg.DEFAULTS["trigger"]["ignored_prefixes"]
        self.assertEqual(
            self.gate.hard_check(E("/ds help"), data).reason, "command_prefix"
        )

    def test_plain_text_excludes_at_and_reply_segments(self):
        event = E(
            "@bot 你好",
            components=[
                _At(qq="bot"),
                _Reply(id="m0", sender_id="bot"),
                _Plain(text="你好"),
            ],
        )
        self.assertEqual(plain_text(event), "你好")

    def test_plain_text_falls_back_to_outline_without_components(self):
        self.assertEqual(plain_text(E("hi")), "hi")

    def test_hard_check_skips_blacklist(self):
        result = self.gate.hard_check(E("别拉黑我"), config())
        self.assertEqual((result.action, result.reason), ("skip", "blacklist_keyword"))

    def test_blank_blacklist_entry_is_ignored(self):
        data = config()
        data["trigger"]["blacklist_keywords"] = [""]
        self.assertIsNone(self.gate.hard_check(E("hi"), data))

    def test_blank_keyword_entry_does_not_trigger(self):
        data = config()
        data["trigger"]["keywords"] = ["", "  "]
        result = self.gate.check(E("hi"), data)
        self.assertEqual((result.action, result.reason), ("skip", "no_trigger"))

    def test_hard_check_skips_non_direct_cooldown(self):
        self.gate.record_reply(E("触发"), now=1000.0)
        result = self.gate.hard_check(E("触发", message_id="m2"), config(), now=1001.0)
        self.assertEqual((result.action, result.reason), ("skip", "cooldown"))

    def test_hard_check_skips_non_direct_rate_limit(self):
        for index in range(6):
            self.gate.record_reply(E("触发", message_id=f"r{index}"), now=1000.0 + index)
        result = self.gate.hard_check(E("触发", message_id="m2"), config(), now=1020.0)
        self.assertEqual((result.action, result.reason), ("skip", "rate_limited"))

    def test_hard_check_lets_direct_address_bypass_cooldown(self):
        self.gate.record_reply(E("hi"), now=1000.0)
        self.assertIsNone(self.gate.hard_check(mention(message_id="m2"), config(), now=1001.0))

    def test_hard_check_lets_direct_address_bypass_rate_limit(self):
        for index in range(6):
            self.gate.record_reply(E("hi", message_id=f"r{index}"), now=1000.0 + index)
        self.assertIsNone(self.gate.hard_check(mention(message_id="m2"), config(), now=1020.0))

    def test_hard_check_skips_self(self):
        event = E("触发")
        event.get_sender_id = lambda: "bot"
        self.assertEqual(self.gate.hard_check(event, config()).reason, "self")

    def test_hard_check_skips_disabled_chat(self):
        result = self.gate.hard_check(E("触发"), config(enable_all_groups=False))
        self.assertEqual(result.reason, "chat_disabled")

    def test_hard_check_skips_muted_chat(self):
        data = config()
        key = ChatKey.from_event(E("触发"))
        self.gate.mute(key.as_tuple(), 2000.0)
        self.assertEqual(self.gate.hard_check(E("触发"), data, now=1000.0).reason, "muted")

    def test_hard_check_skips_only_muted_chat(self):
        data = config()
        muted_key = ChatKey.from_event(E("触发", message_id="m1"))
        self.gate.mute(muted_key.as_tuple(), 2000.0)
        self.assertEqual(
            self.gate.hard_check(E("触发", message_id="m1"), data, now=1000.0).reason,
            "muted",
        )
        other = E("触发", message_id="m2")
        other.get_group_id = lambda: "2"
        self.assertIsNone(self.gate.hard_check(other, data, now=1000.0))

    def test_mute_expires_and_unmute_clears(self):
        data = config()
        key = ChatKey.from_event(E("触发"))
        self.gate.mute(key.as_tuple(), 2000.0)
        self.assertFalse(self.gate.muted(key.as_tuple(), 2001.0))
        self.assertIsNone(self.gate.hard_check(E("触发"), data, now=2001.0))

        self.gate.mute(key.as_tuple(), 3000.0)
        self.gate.unmute(key.as_tuple())
        self.assertFalse(self.gate.muted(key.as_tuple(), 2001.0))

    def test_hard_check_skips_empty_without_direct(self):
        result = self.gate.hard_check(E(""), config())
        self.assertEqual((result.action, result.reason), ("skip", "empty"))

    def test_hard_check_passes_empty_text_with_direct_address(self):
        self.assertIsNone(self.gate.hard_check(mention(text=""), config()))

    def test_hard_check_skips_duplicate_message(self):
        self.assertIsNone(self.gate.hard_check(E("触发", message_id="d1"), config(), now=1000.0))
        result = self.gate.hard_check(E("触发", message_id="d1"), config(), now=1001.0)
        self.assertEqual((result.action, result.reason), ("skip", "duplicate"))

    def test_hard_check_seen_key_includes_self_id(self):
        self.assertIsNone(self.gate.hard_check(E("触发", message_id="d1"), config(), now=1000.0))
        other = E("触发", message_id="d1")
        other.get_self_id = lambda: "bot2"
        self.assertIsNone(self.gate.hard_check(other, config(), now=1001.0))


def host_config(
    wake_prefix=("/",),
    provider_wake_prefix="c",
    provider_enable=True,
):
    return {
        "wake_prefix": list(wake_prefix),
        "provider_settings": {
            "enable": provider_enable,
            "wake_prefix": provider_wake_prefix,
        },
    }


def woken(text, consumed="/", message_id="m1", private=False, platform="p"):
    """Event as AstrBot 4.30.3 leaves it after WakingCheckStage.

    The stage strips the bot wake prefix from ``message_str`` in place, records
    ``_consumed_wake_prefix``, and leaves ``message_obj.message`` untouched.
    """
    event = E(text, [_Plain(text=text)], private=private, message_id=message_id)
    if consumed and text.startswith(consumed):
        event.message_str = text[len(consumed) :].strip()
        event.set_extra("_consumed_wake_prefix", consumed)
    if platform != "p":
        event.get_platform_name = lambda: platform
    return event


class IgnoredPrefixMatchTest(unittest.TestCase):
    def test_reports_broad_kind_for_host_wake_prefix(self):
        self.assertEqual(
            ignored_prefix_match(woken("/help"), config(), host_config()),
            ("/", "broad"),
        )

    def test_reports_specific_kind_for_explicit_entry(self):
        self.assertEqual(
            ignored_prefix_match(
                woken("/core status"),
                config(trigger={"ignored_prefixes": ["/", "core"]}),
                host_config(),
            ),
            ("core", "specific"),
        )

    def test_specific_entry_matches_wake_stripped_message_str(self):
        """`/core帮助` 的 message_str 已剥离 `/`，正好以 `core` 开头。"""
        event = woken("/core帮助")
        self.assertEqual(event.message_str, "core帮助")
        self.assertEqual(
            ignored_prefix_match(
                event,
                config(trigger={"ignored_prefixes": ["core"]}),
                host_config(),
            ),
            ("core", "specific"),
        )

    def test_specific_entry_does_not_match_unrelated_stripped_text(self):
        """剥离唤醒前缀后不以该条目开头的，不能算命中。"""
        event = woken("/abc")
        self.assertEqual(event.message_str, "abc")
        self.assertIsNone(
            ignored_prefix_match(
                event,
                config(trigger={"ignored_prefixes": ["core"]}),
                host_config(),
            )
        )

    def test_specific_entry_wins_over_broad_prefix(self):
        match = ignored_prefix_match(
            woken("/core帮助"),
            config(trigger={"ignored_prefixes": ["/", "core"]}),
            host_config(),
        )
        self.assertEqual(match, ("core", "specific"))

    def test_no_match_for_ordinary_text(self):
        self.assertIsNone(ignored_prefix_match(E("你好"), config(), host_config()))

    def test_no_match_when_prefixes_empty(self):
        self.assertIsNone(
            ignored_prefix_match(
                woken("/help"), config(trigger={"ignored_prefixes": []}), host_config()
            )
        )

    def test_blank_entries_are_ignored(self):
        self.assertIsNone(
            ignored_prefix_match(
                E("hi"), config(trigger={"ignored_prefixes": [""]}), host_config()
            )
        )

    def test_without_host_config_nothing_defers_to_host(self):
        """读不到宿主配置时：命中的前缀仍算忽略，且绝不判定为宿主聊天。"""
        for text, prefixes in (
            ("/ds help", ["/"]),
            ("/core帮助", ["/", "core"]),
        ):
            with self.subTest(text=text):
                event = woken(text)
                self.assertIsNotNone(ignored_prefix_match(event, config(), None))
                self.assertIsNotNone(
                    ignored_prefix_match(
                        event, config(trigger={"ignored_prefixes": prefixes}), None
                    )
                )
                self.assertFalse(
                    is_native_chat(
                        event, config(trigger={"ignored_prefixes": prefixes})
                    )
                )
                self.assertFalse(is_native_chat(event, None))

    def test_is_ignored_prefix_keeps_boolean_contract(self):
        self.assertTrue(is_ignored_prefix(woken("/help"), config()))
        self.assertFalse(is_ignored_prefix(E("你好"), config()))


class NativeChatTest(unittest.TestCase):
    def test_provider_prefix_is_stripped_of_bot_wake_prefix(self):
        self.assertEqual(provider_chat_prefix(host_config()), "c")
        self.assertEqual(
            provider_chat_prefix(host_config(provider_wake_prefix="/c")), "c"
        )

    def test_missing_provider_settings_yields_none(self):
        self.assertIsNone(provider_chat_prefix(None))
        self.assertIsNone(provider_chat_prefix({}))
        self.assertIsNone(provider_chat_prefix({"provider_settings": {}}))

    def test_empty_prefix_yields_none_not_empty_string(self):
        """空前缀意味着宿主接纳一切，无法区分聊天与指令，按"无法确认"处理。"""
        self.assertIsNone(provider_chat_prefix(host_config(provider_wake_prefix="")))
        self.assertIsNone(provider_chat_prefix(host_config(provider_wake_prefix="/")))

    def test_consumed_prefix_reads_the_host_extra_only(self):
        self.assertEqual(consumed_wake_prefix(woken("/c 你好")), "/")
        self.assertEqual(consumed_wake_prefix(E("你好")), "")

    def test_legacy_host_without_consumed_extra(self):
        """4.29.1 只剥离 message_str，既不写 extra 也没有同名事件属性。"""
        event = E("/c 你好")
        event.message_str = "c 你好"
        self.assertEqual(consumed_wake_prefix(event), "")
        self.assertFalse(hasattr(event, "_consumed_wake_prefix"))

    def test_native_chat_after_configured_wake_prefix(self):
        self.assertTrue(is_native_chat(woken("/c 你好"), host_config()))
        self.assertTrue(is_native_chat(woken("/c你好"), host_config()))

    def test_platform_prefix_is_configurable_not_hardcoded(self):
        """换成别的唤醒前缀/聊天前缀同样成立，不依赖 `/` 与 `c`。"""
        bang = host_config(("!",), "chat")
        self.assertTrue(is_native_chat(woken("!chat 在吗", consumed="!"), bang))
        self.assertFalse(
            is_native_chat(woken("!chat 在吗", consumed="!"), host_config(("/",), "zzz"))
        )

        bang_provider = host_config(("/",), "!")
        self.assertTrue(is_native_chat(woken("/! 你好"), bang_provider))
        self.assertFalse(is_native_chat(woken("/c 你好"), bang_provider))

    def test_slash_command_is_not_native_chat(self):
        self.assertFalse(is_native_chat(woken("/ds help"), host_config()))

    def test_core_help_is_native_chat_only_without_specific_ignore_entry(self):
        """`is_native_chat` 只回答"AstrBot 自己会不会回"，优先级由忽略匹配决定。

        `/core帮助` 剥离 `/` 后是 `core帮助`，确实以额外聊天前缀 `c` 开头，
        宿主会照常回复。因此要保住"core 指令族一律忽略"，必须依赖用户显式
        配置的具体前缀 `core` / `/core`，而不是在这里排除它。
        """
        self.assertTrue(is_native_chat(woken("/core帮助"), host_config()))

    def test_unstripped_message_str_is_not_native_chat(self):
        """判断依赖宿主已剥离的 message_str，而不是我们自己去推算前缀。"""
        event = E("/c 你好")
        self.assertEqual(event.message_str, "/c 你好")
        self.assertFalse(is_native_chat(event, host_config()))

    def test_legacy_host_still_judged_from_message_str(self):
        """4.29.1 不写 consumed extra，但同样就地剥离 message_str。"""
        event = E("/c 你好")
        event.message_str = "c 你好"
        self.assertEqual(consumed_wake_prefix(event), "")
        self.assertTrue(is_native_chat(event, host_config()))

    def test_native_chat_needs_host_config(self):
        # 拿不到宿主配置时保守处理：不认为是 AstrBot 自己的聊天链路
        self.assertFalse(is_native_chat(woken("/c 你好"), None))
        self.assertFalse(is_native_chat(woken("/c 你好"), {"provider_settings": {}}))

    def test_native_chat_needs_provider_enabled(self):
        self.assertFalse(
            is_native_chat(woken("/c 你好"), host_config(provider_enable=False))
        )

    def test_no_at_reconstruction_aiocqhttp_mention_between_prefixes(self):
        """MEDIUM-1：非机器人 At 被渲染进 message_str，宿主因此不认聊天。

        aiocqhttp 把非 self 的 At 写成 `` @昵称(QQ号) `` 拼进 message_str，
        但那些字符并不在 Plain 消息段里。若用"去掉 At 后的文本"重建判断，
        就会误判成 `/c` 聊天并把事件交给宿主，导致这条消息彻底没人回。
        """
        event = E("/c 你好", [_At(qq="20001"), _Plain(text="/c 你好")])
        event.message_str = " @路人(20001) 你好"
        event.set_extra("_consumed_wake_prefix", "/")
        self.assertTrue(plain_text(event).startswith("/c"))
        self.assertFalse(is_native_chat(event, host_config()))


class WebChatNativeChatTest(unittest.TestCase):
    def _webchat(self, text, handlers=()):
        event = E(text, [_Plain(text=text)])
        event.message_str = text
        event.get_platform_name = lambda: "webchat"
        event.set_extra("activated_handlers", list(handlers))
        return event

    def test_webchat_bypasses_provider_prefix(self):
        """宿主对 webchat 直接放行，额外前缀不参与判断。"""
        event = self._webchat("你好")
        self.assertFalse(event.message_str.startswith("c"))
        self.assertTrue(is_native_chat(event, host_config()))

    def test_webchat_requires_no_consumed_wake_prefix(self):
        event = self._webchat("你好")
        self.assertEqual(consumed_wake_prefix(event), "")
        self.assertTrue(is_native_chat(event, host_config()))

    def test_webchat_allows_native_chat_only_without_a_dispatched_command(self):
        self.assertTrue(is_native_chat(self._webchat("你好"), host_config()))
        self.assertFalse(
            is_native_chat(
                self._webchat("/ds help", [_FakeHandler("CommandGroupFilter")]),
                host_config(),
            )
        )
        self.assertFalse(
            is_native_chat(
                self._webchat("/help", [_FakeHandler("CommandFilter")]),
                host_config(),
            )
        )

    def test_webchat_conservative_without_handler_metadata(self):
        event = E("你好")
        event.message_str = "你好"
        event.get_platform_name = lambda: "webchat"
        self.assertFalse(is_native_chat(event, host_config()))

    def test_webchat_needs_provider_enabled(self):
        self.assertFalse(
            is_native_chat(self._webchat("你好"), host_config(provider_enable=False))
        )

    def test_generic_platform_ignores_handler_metadata(self):
        """非 WebChat 平台仍按额外前缀判断，不受 activated_handlers 影响。"""
        event = woken("/c 你好")
        event.set_extra("activated_handlers", [_FakeHandler("CommandGroupFilter")])
        self.assertTrue(is_native_chat(event, host_config()))
        self.assertFalse(is_native_chat(woken("/ds help"), host_config()))

    def test_empty_prefix_stays_conservative_on_generic_platforms(self):
        """空前缀：宿主会回一切，但无法区分聊天与指令，保持保守。"""
        self.assertFalse(
            is_native_chat(woken("/c 你好"), host_config(provider_wake_prefix=""))
        )
        self.assertTrue(
            is_native_chat(woken("/c 你好"), host_config(provider_wake_prefix="c"))
        )

    def test_webchat_native_chat_ignores_prefix_configuration(self):
        """WebChat 的放行与会话前缀配置无关：宿主对一切输入都回。"""
        event = self._webchat("随便说说")
        for host in (
            host_config(),
            host_config(("!",), "chat"),
            host_config(provider_wake_prefix="/zzz"),
        ):
            with self.subTest(host=host):
                self.assertTrue(is_native_chat(event, host))

    def test_webchat_dispatched_regex_filter_is_not_native_chat(self):
        """正则派发的 webchat 消息不交给宿主，避免默认模型再回一次。"""
        event = self._webchat("签到", [_FakeHandler("RegexFilter")])
        self.assertFalse(is_native_chat(event, host_config()))


class CommandDispatchedTest(unittest.TestCase):
    """与 4.30.3 的指令过滤器集合对齐：Command / CommandGroup / Regex。"""

    def _event(self, handlers):
        event = E("随便")
        if handlers is not None:
            event.set_extra("activated_handlers", handlers)
        return event

    def test_all_three_command_filters_count_as_dispatch(self):
        for name in ("CommandFilter", "CommandGroupFilter", "RegexFilter"):
            with self.subTest(name=name):
                self.assertIs(
                    command_dispatched(self._event([_FakeHandler(name)])), True
                )

    def test_no_command_filter_means_not_dispatched(self):
        self.assertIs(command_dispatched(self._event([])), False)
        self.assertIs(
            command_dispatched(self._event([_FakeHandler("PermissionTypeFilter")])),
            False,
        )

    def test_missing_metadata_is_unknown_not_false(self):
        self.assertIsNone(command_dispatched(self._event(None)))
        event = E("随便")
        self.assertIsNone(command_dispatched(event))

    def test_event_without_get_extra_is_unknown(self):
        self.assertIsNone(command_dispatched(object()))

    def test_regex_filter_specifically_is_recognised(self):
        """正则 handler 不受唤醒前缀约束，必须和指令同等对待。"""
        self.assertIs(
            command_dispatched(self._event([_FakeHandler("RegexFilter")])), True
        )



class _FakeHandler:
    """Carries an event_filters list whose filter class name matches."""

    def __init__(self, filter_name):
        self.event_filters = [type(filter_name, (), {})()]


class ReportedScenarioTest(unittest.TestCase):
    """任务描述里的真实配置：core 唤醒前缀 `/`，provider_settings 为 `c`。"""

    def setUp(self):
        self.host = host_config(("/",), "c")
        self.config = config(trigger={"ignored_prefixes": ["/", "core"]})

    def test_slash_c_greeting_is_native_chat(self):
        event = woken("/c 你好")
        self.assertEqual(ignored_prefix_match(event, self.config, self.host), ("/", "broad"))
        self.assertTrue(is_native_chat(event, self.host))

    def test_core_help_is_specific_ignored(self):
        for text in ("core帮助", "/core帮助", "core 帮助"):
            with self.subTest(text=text):
                event = woken(text)
                match = ignored_prefix_match(event, self.config, self.host)
                self.assertIsNotNone(match, text)
                self.assertEqual(match[1], "specific", text)

    def test_core_help_ignored_without_core_entry_is_broad_chat(self):
        """未配 `core` 条目时，`/core帮助` 会落回宽泛 `/` 且被宿当聊天。

        这正是 CHANGELOG 里"要保住 core 指令族必须显式配置"的依据。
        """
        config_no_core = config(trigger={"ignored_prefixes": ["/"]})
        event = woken("/core帮助")
        self.assertEqual(
            ignored_prefix_match(event, config_no_core, self.host), ("/", "broad")
        )
        self.assertTrue(is_native_chat(event, self.host))

    def test_ds_help_is_ignored_not_chat(self):
        event = woken("/ds help")
        match = ignored_prefix_match(event, self.config, self.host)
        self.assertEqual(match, ("/", "broad"))
        self.assertFalse(is_native_chat(event, self.host))


class GateTest(unittest.TestCase):
    def setUp(self):
        self.gate = Gate()

    def test_ignored_prefix(self):
        result = self.gate.check(E("/help"), config())
        self.assertEqual((result.action, result.reason), ("skip", "command_prefix"))

    def test_direct_address_is_priority(self):
        result = self.gate.check(mention(), config())
        self.assertEqual((result.action, result.trigger, result.priority), ("candidate", "mention", 2))

    def test_keyword_candidate(self):
        result = self.gate.check(E("触发"), config())
        self.assertEqual((result.action, result.trigger), ("candidate", "keyword"))

    def test_question_candidate(self):
        result = self.gate.check(E("为什么这样"), config())
        self.assertEqual((result.action, result.trigger), ("candidate", "question"))

    def test_probability_candidate(self):
        data = config()
        data["trigger"]["probability"] = 1.0
        self.assertEqual(self.gate.check(E("随便说说"), data).trigger, "random")

    def test_no_trigger_skips(self):
        result = self.gate.check(E("随便说说"), config())
        self.assertEqual((result.action, result.reason), ("skip", "no_trigger"))

    def test_direct_address_bypasses_cooldown(self):
        event = mention()
        self.gate.record_reply(event)
        self.assertEqual(self.gate.check(mention(message_id="m2"), config()).action, "candidate")

    def test_non_direct_respects_cooldown(self):
        event = E("触发")
        self.gate.record_reply(event)
        self.assertEqual(self.gate.check(E("触发", message_id="m2"), config()).reason, "cooldown")

    def test_blacklist(self):
        self.assertEqual(self.gate.check(E("拉黑"), config()).reason, "blacklist_keyword")

    def test_record_reply_returns_timestamp(self):
        self.assertEqual(self.gate.record_reply(E("触发"), now=1234.5), 1234.5)

    def test_empty_text_skips(self):
        result = self.gate.check(E(""), config())
        self.assertEqual((result.action, result.reason), ("skip", "empty"))

    def test_direct_address_with_empty_text_is_candidate(self):
        result = self.gate.check(mention(text=""), config())
        self.assertEqual((result.action, result.trigger, result.priority), ("candidate", "mention", 2))

    def test_duplicate_message_skips(self):
        self.assertEqual(self.gate.check(E("触发", message_id="d1"), config()).action, "candidate")
        result = self.gate.check(E("触发", message_id="d1"), config())
        self.assertEqual((result.action, result.reason), ("skip", "duplicate"))

    def test_cooldown_skip_does_not_poison_message(self):
        self.gate.record_reply(E("触发"), now=1000.0)
        blocked = self.gate.check(E("触发", message_id="c1"), config(), now=1001.0)
        self.assertEqual(blocked.reason, "cooldown")
        retried = self.gate.check(E("触发", message_id="c1"), config(), now=1100.0)
        self.assertEqual((retried.action, retried.trigger), ("candidate", "keyword"))

    def test_reset_clears_cooldown_and_seen(self):
        self.assertEqual(self.gate.check(E("触发", message_id="r1"), config(), now=1000.0).action, "candidate")
        self.assertEqual(self.gate.check(E("触发", message_id="r1"), config(), now=1000.0).reason, "duplicate")
        self.gate.record_reply(E("触发"), now=1000.0)
        self.assertEqual(self.gate.check(E("触发", message_id="r2"), config(), now=1001.0).reason, "cooldown")
        self.gate.reset()
        self.assertEqual(self.gate.check(E("触发", message_id="r1"), config(), now=1001.0).action, "candidate")

    def test_record_reply_prunes_stale_times(self):
        self.gate.record_reply(E("触发"), now=1000.0)
        self.gate.record_reply(E("触发"), now=1200.0)
        key = ChatKey.from_event(E("触发")).as_tuple()
        self.assertEqual(self.gate._reply_times[key], [1200.0])


if __name__ == "__main__":
    unittest.main()
