# 言灵（DialoguesSoul）

[![version](https://img.shields.io/badge/version-v1.4.6-blue.svg?style=flat-square)](https://github.com/SunflowerYuuka/astrbot_plugin_dialoguesoul)
[![license](https://img.shields.io/badge/license-AGPL--3.0-blue.svg?style=flat-square)](LICENSE)

言灵（DialoguesSoul）是让大模型真正参与群聊的 AstrBot 插件。它负责触发判断、上下文组装、决策解析与唤醒会话；生成、知识库、第三方长期记忆和发送都交给 AstrBot 管线。

> **AI 制作声明**：本项目由 AI 制作，代码与文档可能存在错误，请自行审查后使用。
>
> **图标说明**：插件图标由即梦AI生成。

## 功能特性

- **自主参与**：模型根据最近的聊天上下文决定是否接话，而不是只等待被 @。
- **多种触发方式**：直接 @ / 回复机器人、关键词、问句、概率回复以及可选的时间窗口采样。
- **四种触发策略**：`every_message`、`rules`、`window`、`interest`，默认使用 30 秒窗口的 `window`。
- **两种决策格式**：自然文本的 `marker`（默认）与结构化的 `json`，可按场景切换。
- **唤醒会话**：一次成功接话后可在一段时间内持续参与，支持总时长、空闲超时与最多成功回复次数 `max_replies`。
- **SQLite 最近历史**：按聊天隔离保存上下文，支持保留天数、保留条数与旧 SpectreCore JSON 历史的一次性导入。
- **可选上下文增强**：图片转述、合并转发解析与模型摘要，默认关闭，按需开启。
- **AstrBot 原生兼容**：使用 AstrBot 内置知识库，并与通用的 `on_llm_request` / `on_llm_response` 插件协同，包括 LivingMemory。
- **管理指令**：通过 `/ds` 查看历史、重置、临时静音和查看状态。

## 工作原理

```text
消息事件
  → 硬门控（聊天开关、静音、自身消息、重复消息、黑名单、冷却等）
  → 触发策略（every_message / rules / window / interest）
  → 主动回复等待并组装最近历史、人格、环境、图片/转发/摘要
  → 开启附加提示词时，先判断是否介入
  → 发送普通请求、决策请求或主动回复请求到 AstrBot
  → AstrBot：内置知识库 + on_llm_request 等通用钩子 + 模型生成
  → 解析决策或主动回复格式，必要时清空结果
  → 发送后写入最近历史并更新唤醒会话
```

直接 @ 或回复机器人通常会绕过冷却与每分钟上限，使用普通请求；自主回复与唤醒接话默认使用决策请求。开启 `extra_prompt.enabled` 后，主动触发和唤醒会先根据附加提示词判断是否介入，通过后用普通对话生成；直接 @ 和 AstrBot/其他系统自带的对话调用不经过该判断。唤醒会话活跃时，通过硬门控的消息（包括 @）优先进入唤醒流程。插件不保存长期记忆，只保存组装上下文所需的最近聊天历史。

## 安装与启用

1. 确保 AstrBot 版本满足 `>=4.29,<5`。
2. 将插件目录放入 AstrBot 的插件目录，或在 WebUI 中安装。
3. 安装依赖：`jsonpickle>=3.0.0`（仅用于导入旧历史；AstrBot 通常会按 `requirements.txt` 自动安装）。
4. 在 WebUI 中启用 DialoguesSoul，并配置需要回复的群聊或私聊。
5. 重启 AstrBot，使用 `/ds help` 检查指令是否可用。

首次启动时，如果 SQLite 历史为空，插件会尝试从 `data/chat_history/<platform>/<group|private>/<chat_id>.json` 导入旧 SpectreCore 历史；导入只执行一次，失败的文件会记录日志并跳过，不影响正常启动。

## 配置概览

| 配置段 | 主要作用 |
|---|---|
| `enabled` / `enable_all_groups` / `enabled_groups` / `blocked_groups` / `enabled_private` | 总开关与聊天范围。 |
| `trigger` | 触发策略、主动回复等待、窗口、概率、关键词、黑名单、忽略前缀与刷屏保护。 |
| `decision` | 决策格式、最大回复条数、最低置信度、决策上下文条数、冷却与每分钟上限。 |
| `wake` | 唤醒会话开关与限制，以及私聊、管理员和指定群覆盖。 |
| `context` | 最近历史、图片转述、合并转发与上下文摘要。 |
| `persona` / `extra_prompt` | 人格注入与附加提示词（含介入判断的 System Prompt）。 |
| `storage` | SQLite 路径与历史保留策略。 |

## 触发策略

在 `trigger.strategy` 中选择：

| 策略 | 行为 |
|---|---|
| `every_message` | 通过硬门控后，每条消息都进入决策。 |
| `rules` | 关键词、问句或概率命中后进入决策。 |
| `window` | 距上次判断超过 `trigger.window_seconds` 才进入决策，默认 30 秒；窗口内消息只入库、不判断。 |
| `interest` | 先用轻量判断模型输出 `YES` / `NO`，只有 `YES` 才进入决策。关闭 `trigger.interest.enabled` 时退化为 `window`；开启附加提示词时，判断依据改用附加提示词。 |

两条判断路径的 system prompt 都可编辑：`trigger.interest.system_prompt` 与 `extra_prompt.system_prompt` 分别作用于兴趣判断与介入判断，互不影响；留空、缺失或只有空白时回落到共用的默认句 `只输出 YES 或 NO。`。判断结果按**整段文本精确匹配**（只做去首尾空白与大写归一化），因此自定义时请要求模型只输出 `YES` 或 `NO`，不要解释——`YES.`、`YES，因为…` 这类带多余字符的输出一律按 `NO` 处理。

补充行为：

- 直接 @ / 回复机器人以及私聊消息优先级高于触发策略，走普通请求；唤醒会话活跃时按唤醒会话处理。
- 私聊在唤醒会话活跃时仍会先等待 `trigger.proactive_delay_seconds`，以便把等待窗口内到达的图片一起送入模型；但私聊不会注入“群成员参与判断”的决策协议，也不参与介入判断，按普通请求直接回复。
- `trigger.proactive_delay_seconds` 控制主动回复的等待时间，默认 5 秒。群聊中非直接 @ 的触发命中后固定等待该时间再调用模型，等待期间的新消息只入库，结束后连同上下文、触发消息图片和等待窗口内图片一起送入模型；直接 @ 不等待，并会打断正在等待的主动回复，`0` 表示关闭等待。
- 开启附加提示词后，主动触发和唤醒在等待结束后先判断是否介入；判断为 `NO` 时跳过主模型，不消耗唤醒次数。
- 唤醒会话活跃时，通过硬门控的消息进入唤醒流程，不受窗口或兴趣策略限制；非直接 @ 的消息同样先经过附加提示词判断，刷屏保护期间暂停。
- `trigger.burst` 可对指定群启用刷屏保护：30 秒内消息达到阈值后暂停自主采样与唤醒采样，安静 `cooldown_seconds` 后恢复；直接 @ 仍可触发。`threshold` 与 `cooldown_seconds` 是全局配置，对所有启用了刷屏保护的群生效。
- `trigger.ignored_prefixes` 默认忽略 `/`，避免 `/ds help` 等指令消息额外触发一次模型回复；判断时使用去掉 At/回复段后的文本，所以 `@机器人 /ds help` 也会被忽略。自定义 AstrBot 唤醒前缀时请同步加入。
- 忽略前缀分两类处理。**宽泛前缀**（条目正好是 AstrBot 的唤醒前缀，通常是 `/`）只说明"这是一条发往机器人的消息"，不说明消息归属：若宿主本来就会把这条消息当成自己的聊天，本插件不产出请求、不设置 `call_llm`、也不终止事件，完全交给 AstrBot。**具体前缀**（`core`、`/core` 等显式列出的指令族）优先级更高，命中就一律忽略。
- "宿主会不会自己回"贴着 AstrBot 4.30 的实现判断：
  - 通用平台看 `event.message_str`（唤醒阶段已剥离唤醒前缀）是否以 `provider_settings.wake_prefix` 开头。因此唤醒前缀 `/` + 额外聊天前缀 `c` 时，`/c 你好` 交给宿主；而 `/ds help` 剥离后是 `ds help`，仍按指令抑制。
  - 判断**不使用**去掉 At 后的文本重建。aiocqhttp 会把非机器人 At 渲染进 `message_str`（形如 ` @路人(QQ号) `），宿主因此不会把它当聊天；若按重建文本判断，`@路人 /c 你好` 会被误判成聊天而让给宿主，结果谁都不回。
  - WebChat 例外：宿主对它直接跳过额外聊天前缀检查，任何输入都会回。插件在 `webchat` 上仅当宿主没有派发指令 handler 时才放手；读不到 `activated_handlers` 时保持保守，所以被派发的指令不会多触发一次回复。
  - 指令识别覆盖 `CommandFilter`、`CommandGroupFilter` 与 `RegexFilter`。正则 handler **不受唤醒前缀约束**，不带前缀的文字也可能被它接走；漏掉它会让正则派发的消息被误判成聊天，从而多出一次默认模型回复。
  - 额外聊天前缀为空时，宿主接纳一切，无法区分普通聊天与被派发的指令，因此保持保守（继续抑制）。
- 要让 `core` 指令族始终被忽略，请把 `core`（或 `/core`）**显式**加入 `ignored_prefixes`。只配 `/` 时，`/core帮助` 会落回宽泛前缀；一旦额外聊天前缀恰好是 `c`，宿主就会把它当聊天回复。
- 宿主配置按会话读取（`context.get_config(umo=...)`），不同会话的唤醒前缀与额外聊天前缀各自生效。旧版本 AstrBot 或无法读取该配置时，插件按保守策略处理：一律当作需要忽略，不会因为无法确认而放宽默认 LLM 的抑制。
- `trigger.probability` 与 `trigger.keywords` 仅在 `rules` 策略下参与触发判定；`trigger.blacklist_keywords`、`trigger.ignored_prefixes` 对所有策略生效。在其它策略下配置了 `trigger.keywords` 时，插件启动会写入一条警告日志提示这些关键词不会生效。
- 兴趣判断与附加提示词判断的提示词里会带上**当前消息的发送者（昵称与 QQ 号）**以及**机器人自身 id**，因此规则中的「先辨认发送者 / 艾特对象 / 引用对象」可以被真正执行；当前消息中的 `[At:数字]`、`[引用消息(...)]` 即 AstrBot 的消息概要占位符。

## 决策格式

在 `decision.format` 中选择。

### marker（默认）

模型正常输出自然语言；不想接话时输出 `<NO_RESPONSE>`。空文本或包含该标记时视为忽略，否则将文本作为一条消息发送。

```text
<NO_RESPONSE>
```

### json

要求模型只输出严格 JSON（允许被 Markdown 代码围栏包裹）：

```json
{
  "action": "reply",
  "reason": "补充信息",
  "quote": 3,
  "messages": ["这条消息", "还有这条"],
  "confidence": 0.8
}
```

- `action` 只能是 `ignore` 或 `reply`。
- `messages` 为字符串列表，空串会被过滤，并按 `decision.max_reply_messages` 截断；多条文本最终以换行拼接为一条消息发送（AstrBot 每个事件只发送一条消息）。
- `confidence` 必须在 0 到 1 之间；`reply` 但置信度低于 `decision.min_confidence` 时视为忽略。
- `quote` 可选，为本次上下文中历史消息的编号；无效编号会被忽略。
- 任何解析失败都按忽略处理，不发送消息。

普通请求（通常是直接 @ / 回复机器人）不使用决策协议。开启附加提示词后，主动触发和唤醒通过判断后使用普通回复格式；`decision.format=json` 时主模型只输出 `{"messages":[...],"quote":可选编号}`，保留多消息（以换行合并为一条消息）与引用能力。唤醒会话活跃时的群聊 @ 消息仍按决策请求处理。

## 唤醒会话

开启 `wake.enabled` 后，一次进入发送阶段的决策回复（私聊中普通回复也可以）会启动唤醒会话。会话期间通过硬门控的消息会先等待，再按附加提示词判断是否介入；开启附加提示词时判断为 `NO` 不生成回复，直到达到限制（私聊只等待，不参与介入判断）：

- `wake.duration_seconds`：总时长，`0` 表示不限。
- `wake.idle_timeout_seconds`：空闲超时，`0` 表示不限。
- `wake.max_replies`：最多回复次数，默认 `5`，`0` 表示不限。模型忽略、决策失败不消耗次数。aiocqhttp 下按 `_has_send_oper` 判断实际发送成功后才计数；其他适配器没有可靠失败标志时保持 best-effort。
- `wake.final_reply_prompt`：可选收尾提示词。`max_replies > 0` 且本次是唤醒会话最后一条回复时，以 `[唤醒收尾提示]` 注入 system prompt，让模型自然收尾；留空则不注入。
- 达到任意限制后会话结束；旧的延迟发送不会重新开启已结束的会话。
- `wake.private`、`wake.admin`、`wake.groups` 可分别覆盖私聊、管理员和指定群的限制，管理员优先级最高。私聊默认值与全局一致；群覆盖中留空表示继承全局，通过 `template_list` 配置。

唤醒会话状态保存在进程内存中，重启后清零。

## 上下文与存储

- `context.history_limit`：普通请求读取的最近历史条数，默认 20。
- `decision.max_context_messages`：决策请求读取的最近历史条数，默认 20。当前触发消息本身会作为 prompt 发送，因此会从历史中排除，避免重复。
- 聊天记录的渲染：每条带 `编号 + 时间 + 昵称(QQ号) + 内容`，非文本内容用占位符（`[图片]`、`[表情]`、`[引用]`、`[合并转发]` 等），不再统一写成 `[非文本消息]`；群聊里当前触发消息也会带上发送者。时间对于模型判断"这是刚发生的还是几分钟前的旧话题"很关键，去掉它容易出现答非所问或突然插话。
- `context.image_caption.history_messages`：为历史图片补转述的条数，默认 `0`（只转述当前消息的图片）。设为 `N` 时会把最近 N 条历史里的图片一并转述并写进聊天记录，模型能看懂上下文里的图；代价是每条新图片都会多一次模型调用。
- `context.image_caption`：可选的图片转述。开启后，插件处理的请求（普通请求与决策请求）都会先调用指定或当前 provider 生成图片描述，并把描述与原始图片一起交给模型；支持并发限制与进程内 LRU 缓存，转述失败会跳过对应图片并限流写入警告日志。
- `context.forward.parse`：可选的合并转发解析，控制**当前消息**里的合并转发是否展开为正文。开启后通过 OneBot `get_forward_msg` 读取内容，兼容 `data.text` 结构与嵌套节点，按 `max_depth`、`max_nodes`、`max_chars`、`timeout` 限制展开；失败或空内容时使用占位文本并写入警告日志。
- `context.forward.history_messages`：展开**历史**转发的条数，默认 `0`（历史里的转发只显示 `[合并转发]`）。设为 `N` 时会把最近 N 条历史消息里的合并转发一并用 `get_forward_msg` 展开并写进聊天记录，模型才能读到历史转发的内容；每条历史转发多一次接口调用。它与 `context.forward.parse` 相互独立，只开这一项也会构建渲染器。
- `context.forward.caption_images`：是否转述转发内容里的图片，默认关闭（只显示 `[图片]`）。需要同时开启 `context.image_caption.enabled`；开启后转发里的图片会批量交给转述模型，命中缓存的显示为 `[图片:描述]`。
- `context.summary`：可选的上下文摘要。历史条数达到 `threshold`（默认 20）时调用指定或当前 provider 生成摘要，失败时回退到原始历史。`threshold` 需不大于实际读取的历史条数（`decision.max_context_messages` 或 `context.history_limit`），否则摘要不会触发。
- `decision.aux_timeout_seconds`：辅助模型调用的默认超时，默认 45 秒；超时按未通过或回退处理，并以限流日志写明实际秒数，避免长时间占住该聊天，`0` 表示不限。
- `trigger.interest.timeout_seconds`、`extra_prompt.timeout_seconds`、`context.image_caption.timeout_seconds`、`context.summary.timeout_seconds`：为单项辅助调用单独设置超时（秒），`0` 表示沿用 `decision.aux_timeout_seconds`。判断类超时按“不通过/不介入”处理，转述与摘要超时按跳过或回退处理。
- `persona`：从 AstrBot 读取并注入人格；`persona.name` 指定人格名称，留空或找不到时使用默认人格。
- `extra_prompt`：开启后既作为主动触发/唤醒的介入判断依据，也注入主模型；`extra_prompt.provider_id` 指定判断模型，留空使用当前 provider。关闭时保持原有决策流程。
- `trigger.interest.system_prompt` / `extra_prompt.system_prompt`：分别为兴趣判断与介入判断的 system prompt，留空回落默认 `只输出 YES 或 NO。`。`extra_prompt.text` 是判断**依据**（同时注入主模型），`system_prompt` 只约束判断模型自身的行为，两者不要混用。
- `storage.db_path`：SQLite 路径，留空时使用插件数据目录下的 `dialoguesoul.sqlite3`。
- `storage.retention_days` / `storage.retention_count`：按时间或每个聊天的条数清理最近历史，`0` 表示不限。

SQLite 单库按 `platform:self_id:chat_type:chat_id` 隔离会话，保存消息组件（文本、图片、转发、引用等）的 JSON 表示，并使用 WAL 与串行写避免并发冲突。

## 兼容性

- **AstrBot 内置知识库**：请求通过 `event.request_llm(...)` 进入 AstrBot 管线，知识库检索与注入仍由 AstrBot 完成。
- **通用第三方钩子**：插件不识别具体第三方插件，也不调用其内部 API；只依赖 `on_llm_request` / `on_llm_response` 等通用钩子。LivingMemory 是兼容性验证目标之一。
- **长期记忆**：插件自身不建立长期记忆库，长期记忆由 AstrBot 或第三方插件负责。
- **发送能力**：流式、分段、引用和发送后处理由 AstrBot 负责。
- **函数工具**：插件处理的消息不会挂载 AstrBot 函数工具（`tool_set` 为空），需要工具调用的功能请在插件之外处理。

## 指令

| 指令 | 说明 | 权限 |
|---|---|---|
| `/ds help` | 查看指令列表。 | 所有人 |
| `/ds history [n]` | 查看当前聊天最近 `n` 条历史，范围 1–20。 | 管理员 |
| `/ds reset [群号]` | 清空当前聊天历史并结束该聊天的唤醒会话；仍处于等待窗口的主动回复会被取消，但已经发出的模型请求不会被中断。在群聊中可指定群号。 | 管理员 |
| `/ds mute [分钟]` | 临时静音当前聊天，默认 5 分钟，范围 1–10080；等待窗口中的主动回复会被取消，已经发出的模型请求不会被中断；静音只保存在内存中，重启后失效。 | 管理员 |
| `/ds unmute` | 取消当前聊天的临时静音。 | 管理员 |
| `/ds status` | 查看启用状态、触发策略、唤醒会话与当前聊天的静音/唤醒状态。 | 所有人 |

## 许可

本项目采用 **AGPL-3.0**，与 AstrBot 的许可证保持一致。完整条款见 [LICENSE](LICENSE)。

本项目是独立重写：不复制 SpectreCore 或其他第三方插件的源码、测试或文档，只参考其公开行为、配置语义和使用体验。第三方依赖按各自许可证使用。

## 鸣谢

- **SpectreCore（影芯）**：本项目的功能与使用体验参考。感谢原作者 23q3 及社区贡献者在自主回复、上下文增强、图片/转发解析、唤醒会话等方面的探索。SpectreCore 的版权与许可归原作者。
- **AstrBot**：插件框架、消息管线、内置知识库、人格与钩子机制的基础。感谢 AstrBotDevs 及所有贡献者。
- **LivingMemory**：长期记忆插件，本项目将其作为通用钩子兼容性的验证对象之一；不包含其代码，也不与其内部实现耦合。感谢作者 lxfight。
- **AstrBot 内置知识库**：检索与注入能力由 AstrBot 提供。
- **开源依赖**：`jsonpickle`（仅用于旧历史导入），以及 Python 标准库 `sqlite3`、`asyncio`、`unittest`。
- **社区用户与测试者**：感谢在 SpectreCore 使用与反馈中提出问题、复现问题和验证修复的用户，这些问题直接推动了本项目的重写方向。
