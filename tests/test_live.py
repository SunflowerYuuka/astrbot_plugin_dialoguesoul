import asyncio
import types
import unittest
from unittest import mock

from tests._helpers import install_astrbot_stub

install_astrbot_stub()

from dialoguesoul.context.live import (
    build_caption_service,
    build_forward_renderer,
    build_interest_judge,
    build_intervention_judge,
    build_summary_service,
)


class Provider:
    def __init__(self, text="OK"):
        self.text = text
        self.calls = []

    async def text_chat(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(completion_text=self.text)


class FailingProvider:
    async def text_chat(self, **kwargs):
        raise RuntimeError("provider down")


class SlowProvider:
    async def text_chat(self, **kwargs):
        await asyncio.sleep(5)
        return types.SimpleNamespace(completion_text="YES")


class Context:
    def __init__(self, current=None, by_id=None):
        self.current = current
        self.by_id = by_id
        self.current_umos = []
        self.by_id_ids = []

    def get_provider_by_id(self, provider_id):
        self.by_id_ids.append(provider_id)
        return self.by_id

    def get_using_provider(self, umo):
        self.current_umos.append(umo)
        return self.current


class LiveServiceTest(unittest.IsolatedAsyncioTestCase):
    async def test_caption_uses_configured_provider(self):
        provider = Provider(" 猫 ")
        context = Context(by_id=provider)
        config = {
            "context": {
                "image_caption": {
                    "enabled": True,
                    "provider_id": "vision",
                    "prompt": "描述图片",
                    "concurrency": 1,
                    "cache_size": 4,
                }
            }
        }

        service = build_caption_service(context, config)
        result = await service.caption(["http://img"], umo="umo")

        self.assertEqual(result, {"http://img": "猫"})
        self.assertEqual(context.by_id_ids, ["vision"])
        self.assertEqual(context.current_umos, [])
        self.assertEqual(provider.calls[0]["prompt"], "描述图片")
        self.assertEqual(provider.calls[0]["image_urls"], ["http://img"])

    async def test_caption_disabled_returns_none(self):
        self.assertIsNone(
            build_caption_service(Context(), {"context": {"image_caption": {"enabled": False}}})
        )

    async def test_summary_uses_current_provider_and_threshold_boundary(self):
        provider = Provider("摘要")
        context = Context(current=provider)
        config = {
            "context": {
                "summary": {"enabled": True, "provider_id": "", "threshold": 20}
            }
        }
        service = build_summary_service(context, config)

        self.assertEqual(
            await service.summarize([object()] * 19, "umo", "原文"),
            "原文",
        )
        self.assertEqual(provider.calls, [])

        result = await service.summarize([object()] * 20, "umo", "原文")

        self.assertEqual(result, "摘要")
        self.assertEqual(context.current_umos, ["umo"])
        self.assertIn("原文", provider.calls[0]["prompt"])
        self.assertEqual(provider.calls[0]["system_prompt"], "只输出摘要正文。")

    async def test_summary_disabled_returns_none(self):
        self.assertIsNone(
            build_summary_service(Context(), {"context": {"summary": {"enabled": False}}})
        )

    async def test_interest_judge_uses_provider_and_history(self):
        provider = Provider("YES")
        context = Context(by_id=provider)
        config = {
            "trigger": {
                "strategy": "interest",
                "interest": {"provider_id": "judge"},
            }
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

        judge = build_interest_judge(context, config)

        self.assertTrue(await judge(event, "最近聊天"))
        self.assertEqual(context.by_id_ids, ["judge"])
        self.assertIn("最近聊天", provider.calls[0]["prompt"])
        self.assertIn("当前消息", provider.calls[0]["prompt"])
        self.assertEqual(provider.calls[0]["system_prompt"], "只输出 YES 或 NO。")

    async def test_interest_judge_disabled_for_other_strategies(self):
        config = {"trigger": {"strategy": "window", "interest": {"provider_id": ""}}}
        self.assertIsNone(build_interest_judge(Context(), config))

    async def test_interest_judge_disabled_by_switch(self):
        config = {
            "trigger": {
                "strategy": "interest",
                "interest": {"enabled": False, "provider_id": "judge"},
            }
        }
        self.assertIsNone(build_interest_judge(Context(by_id=Provider("YES")), config))

    async def test_interest_judge_provider_errors_degrade_to_false(self):
        context = Context(by_id=FailingProvider())
        config = {
            "trigger": {
                "strategy": "interest",
                "interest": {"provider_id": "judge"},
            }
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )
        judge = build_interest_judge(context, config)
        self.assertFalse(await judge(event, "最近聊天"))

    async def test_intervention_judge_uses_extra_prompt_and_provider(self):
        provider = Provider("YES")
        context = Context(by_id=provider)
        config = {
            "extra_prompt": {
                "enabled": True,
                "text": "只回复技术问题",
                "provider_id": "judge",
            }
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

        judge = build_intervention_judge(context, config)

        self.assertTrue(await judge(event, "最近聊天"))
        self.assertEqual(context.by_id_ids, ["judge"])
        prompt = provider.calls[0]["prompt"]
        self.assertIn("只回复技术问题", prompt)
        self.assertIn("最近聊天", prompt)
        self.assertIn("当前消息", prompt)
        self.assertIn("只输出 YES 或 NO", prompt)
        self.assertEqual(provider.calls[0]["system_prompt"], "只输出 YES 或 NO。")

    async def test_intervention_judge_disabled_without_extra_prompt(self):
        self.assertIsNone(
            build_intervention_judge(
                Context(), {"extra_prompt": {"enabled": False, "text": "忽略"}}
            )
        )

    async def test_intervention_judge_uses_default_criteria_when_text_empty(self):
        provider = Provider("NO")
        context = Context(current=provider)
        config = {
            "extra_prompt": {"enabled": True, "text": "", "provider_id": ""}
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

        judge = build_intervention_judge(context, config)

        self.assertFalse(await judge(event, "最近聊天"))
        self.assertIn("判断当前聊天是否值得你介入", provider.calls[0]["prompt"])

    async def test_intervention_judge_provider_errors_degrade_to_false(self):
        context = Context(by_id=FailingProvider())
        config = {
            "extra_prompt": {
                "enabled": True,
                "text": "只回复技术问题",
                "provider_id": "judge",
            }
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

        judge = build_intervention_judge(context, config)

        self.assertFalse(await judge(event, "最近聊天"))

    async def test_intervention_judge_times_out_and_degrades(self):
        context = Context(current=SlowProvider())
        config = {
            "decision": {"aux_timeout_seconds": 0.01},
            "extra_prompt": {"enabled": True, "text": "只回复技术问题"},
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

        judge = build_intervention_judge(context, config)

        self.assertFalse(await judge(event, "最近聊天"))

    async def test_forward_renderer_only_built_when_something_is_enabled(self):
        event = types.SimpleNamespace(unified_msg_origin="umo")

        # 两者都关闭时不应构建，避免每条消息都多一次判断成本
        self.assertIsNone(
            build_forward_renderer(
                event, {"context": {"forward": {"parse": False, "history_messages": 0}}}
            )
        )

        # 只开历史展开也要能构建，否则历史转发永远读不到
        renderer = build_forward_renderer(
            event, {"context": {"forward": {"parse": False, "history_messages": 5}}}
        )
        self.assertIsNotNone(renderer)

        renderer = build_forward_renderer(
            event, {"context": {"forward": {"parse": True, "history_messages": 0}}}
        )
        self.assertIsNotNone(renderer)

    async def test_forward_renderer_wires_captioner_when_configured(self):
        event = types.SimpleNamespace(unified_msg_origin="umo")
        provider = Provider("一只猫")
        service = build_caption_service(
            Context(by_id=provider),
            {
                "context": {
                    "image_caption": {"enabled": True, "provider_id": "vision"}
                }
            },
        )
        config = {
            "context": {
                "forward": {"parse": True, "caption_images": True},
                "image_caption": {"enabled": True},
            }
        }

        renderer = build_forward_renderer(event, config, caption_service=service)
        self.assertIsNotNone(renderer.captioner)

        config["context"]["forward"]["caption_images"] = False
        self.assertIsNone(
            build_forward_renderer(event, config, caption_service=service).captioner
        )

    async def test_caption_provider_errors_are_skipped(self):
        context = Context(by_id=FailingProvider())
        config = {
            "context": {
                "image_caption": {
                    "enabled": True,
                    "provider_id": "vision",
                    "prompt": "描述图片",
                    "concurrency": 1,
                    "cache_size": 4,
                }
            }
        }
        service = build_caption_service(context, config)
        with mock.patch("dialoguesoul.context.images.warn_once") as warn:
            self.assertEqual(await service.caption(["http://img"], umo="umo"), {})
        warn.assert_called_once()
        self.assertEqual(warn.call_args[0][0], "dialoguesoul.caption")

    async def test_async_provider_lookup_is_preferred(self):
        class AsyncContext:
            def __init__(self):
                self.used = []

            async def get_using_provider_async(self, umo):
                self.used.append("async")
                return Provider("摘要")

            def get_using_provider(self, umo):
                self.used.append("sync")
                return Provider("旧")

        context = AsyncContext()
        service = build_summary_service(
            context,
            {"context": {"summary": {"enabled": True, "provider_id": "", "threshold": 2}}},
        )
        messages = [
            types.SimpleNamespace(components=[{"type": "plain", "text": "x"}]),
            types.SimpleNamespace(components=[{"type": "plain", "text": "y"}]),
        ]

        self.assertEqual(await service.summarize(messages, "umo", "fallback"), "摘要")
        self.assertEqual(context.used, ["async"])

    async def test_aux_timeout_defaults_and_per_feature_override(self):
        provider = Provider("YES")
        context = Context(by_id=provider)
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

        # 未配置时统一回退到全局默认值（45 秒）
        judge = build_intervention_judge(
            context, {"extra_prompt": {"enabled": True, "text": "规则"}}
        )
        self.assertEqual(judge.timeout, 45.0)

        # 单项配置优先于全局配置
        judge = build_intervention_judge(
            context,
            {
                "decision": {"aux_timeout_seconds": 90},
                "extra_prompt": {
                    "enabled": True,
                    "text": "规则",
                    "timeout_seconds": 8,
                },
            },
        )
        self.assertEqual(judge.timeout, 8.0)

        # 0 表示沿用全局配置
        judge = build_intervention_judge(
            context,
            {
                "decision": {"aux_timeout_seconds": 90},
                "extra_prompt": {
                    "enabled": True,
                    "text": "规则",
                    "timeout_seconds": 0,
                },
            },
        )
        self.assertEqual(judge.timeout, 90.0)

        # 全局也可设为 0（不限）
        judge = build_intervention_judge(
            context,
            {
                "decision": {"aux_timeout_seconds": 0},
                "extra_prompt": {
                    "enabled": True,
                    "text": "规则",
                    "provider_id": "judge",
                },
            },
        )
        self.assertEqual(judge.timeout, 0.0)
        self.assertTrue(await judge(event, "最近聊天"))

    async def test_interest_and_caption_timeout_overrides(self):
        context = Context(by_id=Provider("YES"))
        interest = build_interest_judge(
            context,
            {
                "trigger": {
                    "strategy": "interest",
                    "interest": {"provider_id": "judge", "timeout_seconds": 7},
                }
            },
        )
        self.assertEqual(interest.timeout, 7.0)

        config = {
            "context": {
                "image_caption": {
                    "enabled": True,
                    "provider_id": "vision",
                    "prompt": "描述图片",
                    "concurrency": 1,
                    "cache_size": 4,
                    "timeout_seconds": 3,
                }
            }
        }
        service = build_caption_service(context, config)
        self.assertEqual(
            await service.caption(["http://img"], umo="umo"), {"http://img": "YES"}
        )

    async def test_judge_timeout_logs_configured_seconds(self):
        context = Context(current=SlowProvider())
        config = {
            "decision": {"aux_timeout_seconds": 0.01},
            "extra_prompt": {"enabled": True, "text": "只回复技术问题"},
        }
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )
        judge = build_intervention_judge(context, config)

        with mock.patch("dialoguesoul.interest.warn_once") as warn:
            self.assertFalse(await judge(event, "最近聊天"))

        warn.assert_called_once()
        key, message = warn.call_args[0][:2]
        self.assertEqual(key, "dialoguesoul.附加提示词判断.timeout")
        self.assertIn("超时", message)
        self.assertIn("0.01 秒", message)
        self.assertIn("decision.aux_timeout_seconds", message)

    async def test_judge_failure_without_message_stays_readable(self):
        class BlankErrorProvider:
            async def text_chat(self, **kwargs):
                raise RuntimeError()

        context = Context(by_id=BlankErrorProvider())
        config = {"extra_prompt": {"enabled": True, "text": "规则", "provider_id": "judge"}}
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )
        judge = build_intervention_judge(context, config)

        with mock.patch("dialoguesoul.interest.warn_once") as warn:
            self.assertFalse(await judge(event, "最近聊天"))

        self.assertIn("RuntimeError", warn.call_args[0][1])
        self.assertNotIn("RuntimeError: ", warn.call_args[0][1])

    async def test_judge_prompt_includes_sender_and_self_id(self):
        provider = Provider("YES")
        context = Context(by_id=provider)
        config = {"extra_prompt": {"enabled": True, "text": "规则", "provider_id": "judge"}}
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "[At:10002] 这张图哪来的",
            get_sender_id=lambda: "20001",
            get_sender_name=lambda: "群友A",
            get_self_id=lambda: "10001",
        )

        judge = build_intervention_judge(context, config)
        prompt = judge.build_prompt(event, "1. 群友B(20002): 在吗")

        # 判断模型必须知道当前消息是谁发的，以及自己是谁，否则「辨认发送者/艾特对象」的规则无法执行
        self.assertIn("群友A(20001): [At:10002] 这张图哪来的", prompt)
        self.assertIn("10001", prompt)
        self.assertIn("[At:10002]", prompt)
        self.assertIn("1. 群友B(20002): 在吗", prompt)

    async def test_judge_prompt_degrades_without_sender_fields(self):
        provider = Provider("YES")
        context = Context(by_id=provider)
        config = {"extra_prompt": {"enabled": True, "text": "规则", "provider_id": "judge"}}
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "普通消息",
        )

        judge = build_intervention_judge(context, config)
        prompt = judge.build_prompt(event, "记录")

        self.assertIn("当前消息：普通消息", prompt)
        self.assertNotIn("None", prompt)
        self.assertTrue(await judge(event, "记录"))

    # --- 判断结果解析：协议只有 YES / NO，必须精确匹配 -------------------
    #
    # 旧实现用 `"YES" in text.upper()` 判断，等于「文本里出现过 YES 就算同意」。
    # 只要模型在 NO 的说明里带上 "Do not answer YES unless addressed." 这类句子，
    # 就会被误判成 YES，于是在没被叫到时也插话。该串是此处构造的复现用例，
    # 不是线上日志原文（用户提供的截图里并没有判断模型的输出）。

    def _interest_judge(self, text: str):
        config = {"trigger": {"strategy": "interest", "interest": {"provider_id": "judge"}}}
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )
        return build_interest_judge(Context(by_id=Provider(text)), config), event

    async def test_interest_judge_accepts_exact_yes_after_case_and_space_normalization(self):
        # 归一化只做「去首尾空白 + 转大写」，其余一律按协议精确匹配
        for text in ("YES", "yes", "YeS", "  YES  ", "\tyes\n"):
            with self.subTest(text=text):
                judge, event = self._interest_judge(text)
                self.assertTrue(await judge(event, "最近聊天"))

    async def test_interest_judge_stays_strict_on_punctuation_after_yes(self):
        # 协议只允许 YES 或 NO，不额外猜测 "YES." 之类变体
        judge, event = self._interest_judge("YES.")
        self.assertFalse(await judge(event, "最近聊天"))

    async def test_interest_judge_rejects_exact_no(self):
        for text in ("NO", "no", "  NO  ", "\tNo\n"):
            with self.subTest(text=text):
                judge, event = self._interest_judge(text)
                self.assertFalse(await judge(event, "最近聊天"))

    async def test_interest_judge_rejects_prose_that_merely_contains_yes(self):
        for text in (
            "YES. 这条消息在问图片出处。",
            "The answer is YES because it looks interesting.",
            "我觉得是 YES",
        ):
            with self.subTest(text=text):
                judge, event = self._interest_judge(text)
                self.assertFalse(await judge(event, "最近聊天"))

    async def test_interest_judge_rejects_incidental_yes_substring(self):
        for text in ("YESTERDAY", "OBEYES", "NOYES"):
            with self.subTest(text=text):
                judge, event = self._interest_judge(text)
                self.assertFalse(await judge(event, "最近聊天"))

    async def test_interest_judge_rejects_no_whose_explanation_mentions_yes(self):
        # 构造的复现用例：协议答案是 NO，说明里出现 YES 不应翻转结论
        judge, event = self._interest_judge("NO. Do not answer YES unless addressed.")
        self.assertFalse(await judge(event, "最近聊天"))

    async def test_intervention_judge_shares_exact_protocol_parsing(self):
        config = {"extra_prompt": {"enabled": True, "text": "规则", "provider_id": "judge"}}
        event = types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )
        judge = build_intervention_judge(Context(by_id=Provider("NO. Do not answer YES.")), config)
        self.assertFalse(await judge(event, "最近聊天"))

    # --- 可编辑 system prompt：两条判断路径各自一份，留空回落共用默认 -----
    #
    # 两条判断路径（兴趣判断 / 附加提示词判断）此前把 system prompt 写死在
    # InterestJudge 里，用户无法用它约束判断模型的行为。现在各自暴露配置项，
    # 但留空时必须回落到同一个默认值，避免升级后行为变化。

    def _judge_event(self):
        return types.SimpleNamespace(
            unified_msg_origin="umo",
            get_message_outline=lambda: "当前消息",
        )

    async def test_interest_judge_passes_custom_system_prompt_to_provider(self):
        provider = Provider("YES")
        custom = "你是群聊判断器。\n只输出 YES 或 NO，不要解释。"
        config = {
            "trigger": {
                "strategy": "interest",
                "interest": {"provider_id": "judge", "system_prompt": custom},
            }
        }

        judge = build_interest_judge(Context(by_id=provider), config)

        self.assertTrue(await judge(self._judge_event(), "最近聊天"))
        self.assertEqual(provider.calls[0]["system_prompt"], custom)

    async def test_interest_judge_blank_system_prompt_falls_back_to_shared_default(self):
        for blank in ("", "   ", "\n\t ", None):
            with self.subTest(blank=blank):
                provider = Provider("YES")
                config = {
                    "trigger": {
                        "strategy": "interest",
                        "interest": {"provider_id": "judge", "system_prompt": blank},
                    }
                }

                judge = build_interest_judge(Context(by_id=provider), config)

                self.assertTrue(await judge(self._judge_event(), "最近聊天"))
                self.assertEqual(provider.calls[0]["system_prompt"], "只输出 YES 或 NO。")

    async def test_interest_judge_missing_system_prompt_falls_back_to_shared_default(self):
        provider = Provider("YES")
        config = {
            "trigger": {"strategy": "interest", "interest": {"provider_id": "judge"}}
        }

        judge = build_interest_judge(Context(by_id=provider), config)

        self.assertTrue(await judge(self._judge_event(), "最近聊天"))
        self.assertEqual(provider.calls[0]["system_prompt"], "只输出 YES 或 NO。")

    async def test_intervention_judge_passes_custom_system_prompt_to_provider(self):
        provider = Provider("YES")
        custom = "只判断是否该插话。\n不要复述聊天记录。"
        config = {
            "extra_prompt": {
                "enabled": True,
                "text": "只回复技术问题",
                "provider_id": "judge",
                "system_prompt": custom,
            }
        }

        judge = build_intervention_judge(Context(by_id=provider), config)

        self.assertTrue(await judge(self._judge_event(), "最近聊天"))
        self.assertEqual(provider.calls[0]["system_prompt"], custom)
        # 介入判据仍然只来自 extra_prompt.text + 固定问句
        self.assertIn("只回复技术问题", provider.calls[0]["prompt"])

    async def test_intervention_judge_blank_system_prompt_falls_back_to_shared_default(self):
        for blank in ("", "  \n ", None):
            with self.subTest(blank=blank):
                provider = Provider("YES")
                config = {
                    "extra_prompt": {
                        "enabled": True,
                        "text": "只回复技术问题",
                        "provider_id": "judge",
                        "system_prompt": blank,
                    }
                }

                judge = build_intervention_judge(Context(by_id=provider), config)

                self.assertTrue(await judge(self._judge_event(), "最近聊天"))
                self.assertEqual(provider.calls[0]["system_prompt"], "只输出 YES 或 NO。")

    async def test_judge_system_prompts_are_independent_per_path(self):
        interest_provider = Provider("NO")
        intervention_provider = Provider("NO")
        config = {
            "trigger": {
                "strategy": "interest",
                "interest": {"provider_id": "interest", "system_prompt": "兴趣系统提示"},
            },
            "extra_prompt": {
                "enabled": True,
                "text": "规则",
                "provider_id": "intervention",
                "system_prompt": "介入系统提示",
            },
        }

        class RoutingContext(Context):
            def get_provider_by_id(self, provider_id):
                self.by_id_ids.append(provider_id)
                return {
                    "interest": interest_provider,
                    "intervention": intervention_provider,
                }.get(provider_id)

        context = RoutingContext()
        await build_interest_judge(context, config)(self._judge_event(), "最近聊天")
        await build_intervention_judge(context, config)(self._judge_event(), "最近聊天")

        self.assertEqual(interest_provider.calls[0]["system_prompt"], "兴趣系统提示")
        self.assertEqual(intervention_provider.calls[0]["system_prompt"], "介入系统提示")

    async def test_judge_still_parses_exactly_with_custom_system_prompt(self):
        # 改 system prompt 不能放松解析：仍然只有整段 YES 才算通过
        config = {
            "trigger": {
                "strategy": "interest",
                "interest": {"provider_id": "judge", "system_prompt": "自定义"},
            }
        }
        judge = build_interest_judge(Context(by_id=Provider("NO. 不要回答 YES。")), config)
        self.assertFalse(await judge(self._judge_event(), "最近聊天"))


if __name__ == "__main__":
    unittest.main()
