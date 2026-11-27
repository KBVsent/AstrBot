import asyncio
import hashlib
import inspect
import json
import re
import sys
import time
from typing import Any, cast

import aiohttp
import discord
from discord.abc import GuildChannel, Messageable, PrivateChannel
from discord.channel import DMChannel

from astrbot import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import (
    At,
    BaseMessageComponent,
    ButtonInteraction,
    File,
    Image,
    Plain,
    Record,
    Reply,
)
from astrbot.api.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)
from astrbot.core.platform.astr_message_event import MessageSesion
from astrbot.core.platform.button_interaction import (
    BUTTON_CALLBACK_PREFIX,
    decode_button_callback_async,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import StarHandlerMetadata, star_handlers_registry
from astrbot.core.utils.media_utils import MediaResolver

from .client import DiscordBotClient
from .discord_platform_event import DiscordPlatformEvent

if sys.version_info >= (3, 12):
    from typing import override
else:
    from typing_extensions import override

from discord.commands.core import valid_locales as _DISCORD_VALID_LOCALES

_DISCORD_VALID_LOCALE_SET = frozenset(_DISCORD_VALID_LOCALES)


# 注册平台适配器
@register_platform_adapter(
    "discord", "Discord 适配器 (基于 Pycord)", support_streaming_message=False
)
class DiscordPlatformAdapter(Platform):
    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.settings = platform_settings
        self.bot_self_id: str | None = None
        self.registered_handlers = []
        # 指令注册相关
        # 同步策略枚举（off / startup_if_changed / force_startup / cleanup），存于 discord_command_register。
        # 该键由旧布尔开关复用而来：旧实例存盘里是 bool（True/False），不在枚举集合内 → 回退默认，
        # WebUI 下拉对旧 bool 值显示空白，促使用户在更新后重新选择一次。
        mode = self.config.get("discord_command_register")
        if mode not in ("off", "startup_if_changed", "force_startup", "cleanup"):
            mode = "startup_if_changed"
        self.command_register_mode = mode
        # 个人安装(User Install)：斜杠指令额外支持装到个人账号，可在私信/群组私聊/任意服务器使用。
        # 仅全局注册(无调试 guild)时生效；详见 _build_and_add_commands。
        self.enable_user_install = self.config.get("discord_enable_user_install", True)
        # 消息模式：mention_and_dm（默认，零特权 intent）/ full_message（旧行为，需特权）。
        # 旧实例存盘里没有该 key，必须写显式 fallback（DEFAULT_CONFIG.platform=[] 不会回填实例字段）。
        self.message_mode = self.config.get("discord_message_mode", "mention_and_dm")
        if self.message_mode not in ("mention_and_dm", "full_message"):
            self.message_mode = "mention_and_dm"
        # 空字符串（schema 默认）按"无调试服务器"处理，走全局注册。
        # 用 int() 校验后存回十进制字符串：Pycord sync 末尾用 HTTP 响应里的 str guild_id
        # 去比 cmd.guild_ids（bot.py find 谓词）。存 int 会让回填永远 miss，c.id 留空。
        raw_guild_id = self.config.get("discord_guild_id_for_debug") or None
        if raw_guild_id:
            try:
                self.guild_id = str(int(raw_guild_id))
            except (TypeError, ValueError):
                logger.warning(
                    f"[Discord] Invalid discord_guild_id_for_debug {raw_guild_id!r}; "
                    "debug guild scope ignored."
                )
                self.guild_id = None
        else:
            self.guild_id = None
        self.activity_name = self.config.get("discord_activity_name", None)
        self.shutdown_event = asyncio.Event()
        self._polling_task = None
        # slash_name → 底层命令名(cmd_name)，build 时填充；用于把命令 id 同时按这两个规范标识写进 mention 映射
        self._slash_to_cmd_name: dict[str, str] = {}

    @override
    async def send_by_session(
        self,
        session: MessageSesion,
        message_chain: MessageChain,
    ) -> None:
        """通过会话发送消息；发不出去时抛出异常。"""
        if self.client.user is None:
            raise RuntimeError("Discord client is not ready")

        # 创建一个 message_obj 以便在 event 中使用
        message_obj = AstrBotMessage()
        if "_" in session.session_id:
            session.session_id = session.session_id.split("_")[1]
        channel_id = int(session.session_id)
        # A DM channel is cached only after a message in it arrives since startup.
        channel = self.client.get_channel(
            channel_id
        ) or await self.client.fetch_channel(channel_id)
        self._set_channel(message_obj, channel)

        message_obj.message_str = message_chain.get_plain_text()
        message_obj.sender = MessageMember(
            user_id=str(self.bot_self_id),
            nickname=self.client.user.display_name,
        )
        message_obj.self_id = cast(str, self.bot_self_id)
        message_obj.session_id = session.session_id
        message_obj.message = message_chain.chain
        # 主动发送没有平台原始消息，事件构造时的 get_message_outline 就会读它
        message_obj.raw_message = None

        temp_event = self.create_event(message_obj)
        # The event logs and swallows send errors.
        if await temp_event.send(message_chain) is None:
            raise RuntimeError(f"Discord did not send the message to {channel_id}")
        await super().send_by_session(session, message_chain)

    @override
    def meta(self) -> PlatformMetadata:
        """返回平台元数据"""
        return PlatformMetadata(
            "discord",
            "Discord Adapter",
            id=cast(str, self.config.get("id")),
            default_config_tmpl=self.config,
            support_streaming_message=False,
        )

    @override
    async def run(self) -> None:
        """主要运行逻辑"""

        # 初始化回调函数
        async def on_received(message_data) -> None:
            logger.debug(f"[Discord] Message received: {message_data}")
            if self.bot_self_id is None:
                self.bot_self_id = message_data.get("bot_id")
            abm = await self.convert_message(data=message_data)
            interaction = message_data.get("interaction")
            followup_webhook = interaction.followup if interaction is not None else None
            await self.handle_msg(abm, followup_webhook)

        async def on_interaction_received(interaction_data) -> None:
            # 组件交互（按钮 / select / modal 提交）入站：转 ABM 后进 pipeline。
            logger.debug(f"[Discord] Interaction received: {interaction_data}")
            if self.bot_self_id is None:
                self.bot_self_id = interaction_data.get("bot_id")
            abm = await self.convert_message(data=interaction_data)
            await self.handle_msg(abm)

        # 初始化 Discord 客户端
        token = str(self.config.get("discord_token"))
        if not token:
            logger.error(
                "[Discord] Bot token is not configured. Please set a valid token in the config file."
            )
            return

        proxy = self.config.get("discord_proxy") or None
        allow_bot_messages = bool(self.config.get("discord_allow_bot_messages"))
        self.client = DiscordBotClient(
            token, proxy, allow_bot_messages, self.message_mode
        )
        self.client.on_message_received = on_received
        self.client.on_interaction_received = on_interaction_received

        async def callback() -> None:
            try:
                await self._sync_commands_by_mode()
                if self.activity_name:
                    await self.client.change_presence(
                        status=discord.Status.online,
                        activity=discord.CustomActivity(name=self.activity_name),
                    )
            except Exception as e:
                logger.error(
                    f"[Discord] on_ready_once_callback err: {e}", exc_info=True
                )

        self.client.on_ready_once_callback = callback

        def _on_polling_done(task: asyncio.Task) -> None:
            # start_polling 跑在独立 task 里，其异常（如特权 intent 未授权抛出的
            # PrivilegedIntentsRequired、LoginFailure）不会冒泡到下面的 try/except，
            # 不在此显式打日志就会被静默吞掉、适配器一直挂在 shutdown_event.wait()。
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.error(
                    f"[Discord] Polling task exited unexpectedly: {exc}", exc_info=exc
                )
                self.shutdown_event.set()

        try:
            self._polling_task = asyncio.create_task(self.client.start_polling())
            self._polling_task.add_done_callback(_on_polling_done)
            await self.shutdown_event.wait()
        except discord.errors.LoginFailure:
            logger.error(
                "[Discord] Login failed. Please check whether the bot token is correct."
            )
        except discord.errors.ConnectionClosed:
            logger.warning("[Discord] Connection with Discord has been closed.")
        except Exception as e:
            logger.error(
                f"[Discord] Unexpected error while adapter is running: {e}",
                exc_info=True,
            )

    def _get_message_type(
        self,
        channel: Messageable | GuildChannel | PrivateChannel,
        guild_id: int | None = None,
    ) -> MessageType:
        """根据 channel 对象和 guild_id 判断消息类型"""
        if guild_id is not None:
            return MessageType.GROUP_MESSAGE
        if isinstance(channel, DMChannel) or getattr(channel, "guild", None) is None:
            return MessageType.FRIEND_MESSAGE
        return MessageType.GROUP_MESSAGE

    def _get_channel_id(
        self, channel: Messageable | GuildChannel | PrivateChannel
    ) -> str:
        """根据 channel 对象获取ID"""
        return str(getattr(channel, "id", None))

    def _set_channel(
        self,
        abm: AstrBotMessage,
        channel: Messageable | GuildChannel | PrivateChannel,
        guild_id: int | None = None,
    ) -> None:
        """Fill the message type and, for a guild channel only, the group."""
        abm.type = self._get_message_type(channel, guild_id)
        if abm.type == MessageType.GROUP_MESSAGE:
            abm.group_id = self._get_channel_id(channel)
            self._attach_group(abm, channel)

    def _attach_group(
        self,
        abm: AstrBotMessage,
        channel: Messageable | GuildChannel | PrivateChannel | None,
    ) -> None:
        """把频道名补进 abm.group；取不到名字时保持调用方已设好的 group 不变。

        group_name 填频道名（与 group_id 存的 channel_id 严格对应）；服务器名不进
        这里，改由事件 extras 的 guild_name 承载，见 handle_msg。
        """
        if channel is None:
            return
        name = getattr(channel, "name", None)
        if not isinstance(name, str) or not name:
            return
        channel_id = self._get_channel_id(channel)
        if channel_id == "None":
            return
        # 必须经由 channel.guild 取 owner_id。Thread 与 GroupChannel 自身也有owner_id
        # 但那是帖子创建者 / 群组私聊发起人，不是服务器所有者。
        guild = getattr(channel, "guild", None)
        owner_id = getattr(guild, "owner_id", None)
        member_count = getattr(guild, "member_count", None)
        icon_url = getattr(getattr(guild, "icon", None), "url", None)
        abm.group = Group(
            group_id=channel_id,
            group_name=name,
            group_owner=str(owner_id) if owner_id else None,
            group_avatar=str(icon_url) if icon_url else None,
            member_count=member_count if isinstance(member_count, int) else None,
        )

    @staticmethod
    def _content_components(content: str, message: Any) -> list[BaseMessageComponent]:
        """Split Discord content into text and named mentions in their original order."""
        names = {
            str(user.id): user.display_name
            for user in getattr(message, "mentions", None) or []
        }
        components: list[BaseMessageComponent] = []
        cursor = 0
        for match in re.finditer(r"<@!?(\d+)>", content):
            if content[cursor : match.start()].strip():
                components.append(Plain(text=content[cursor : match.start()]))
            user_id = match.group(1)
            components.append(At(qq=user_id, name=names.get(user_id, "")))
            cursor = match.end()
        if content[cursor:].strip():
            components.append(Plain(text=content[cursor:]))
        return components

    @staticmethod
    def _attachment_component(attachment: Any) -> BaseMessageComponent:
        content_type = attachment.content_type or ""
        if content_type.startswith("image/"):
            return Image(file=attachment.url, filename=attachment.filename)
        if content_type.startswith("audio/"):
            return Record(file=attachment.url, url=attachment.url)
        return File(name=attachment.filename, url=attachment.url)

    def _convert_message_to_abm(self, data: dict) -> AstrBotMessage:
        """将普通消息转换为 AstrBotMessage"""
        message = data["message"]

        content = message.content

        # 剥离 Role Mention（bot 拥有的任一角色被提及，<@&role_id>）：角色@仅用于唤醒，不转 At，
        # 仅从文本清理 bot 角色 mention（角色@唤醒，full_message 模式）。
        if (
            hasattr(message, "role_mentions")
            and hasattr(message, "guild")
            and message.guild
            and self.client
            and self.client.user
        ):
            bot_member = message.guild.get_member(self.client.user.id)
            if bot_member and hasattr(bot_member, "roles"):
                for role in bot_member.roles:
                    content = content.replace(f"<@&{role.id}>", "")

        abm = AstrBotMessage()
        self._set_channel(abm, message.channel)
        # 指令文本不含任何用户 mention，避免雪花 ID 污染位置参数
        abm.message_str = re.sub(
            r"\s{2,}", " ", re.sub(r"<@!?\d+>", "", content)
        ).strip()
        abm.sender = MessageMember(
            user_id=str(message.author.id),
            nickname=message.author.display_name,
        )
        abm.message = [
            *self._content_components(content.strip(), message),
            *(self._attachment_component(item) for item in message.attachments),
        ]
        abm.raw_message = message
        abm.self_id = cast(str, self.bot_self_id)
        abm.session_id = str(message.channel.id)
        abm.message_id = str(message.id)
        return abm

    async def _convert_interaction_to_abm(self, data: dict) -> AstrBotMessage:
        """将组件交互（按钮 / select / modal 提交）转换为 AstrBotMessage。

        交互不靠文本路由，靠 custom_id；message_str 留空，由处理器
        自行从 custom_id 改写。raw_message 设为 discord.Interaction，使事件的
        is_button_interaction()/get_interaction_custom_id() 等生效。
        """
        interaction: discord.Interaction = data["interaction"]
        channel = interaction.channel

        abm = AstrBotMessage()
        if channel is not None:
            self._set_channel(abm, channel, interaction.guild_id)
        else:
            abm.type = (
                MessageType.GROUP_MESSAGE
                if interaction.guild_id is not None
                else MessageType.FRIEND_MESSAGE
            )
            if abm.type == MessageType.GROUP_MESSAGE:
                abm.group_id = str(interaction.channel_id)

        # 交互不靠文本路由（处理器读 custom_id），message_str/message 均留空——避免触发命令匹配
        abm.message_str = ""
        abm.message = []
        custom_id = str((interaction.data or {}).get("custom_id", ""))
        if custom_id.startswith(BUTTON_CALLBACK_PREFIX):
            # 通用按钮的点击：过期提示由 WakingCheckStage 发，这里只负责还原
            try:
                action_id, callback_data = await decode_button_callback_async(
                    custom_id, allow_expired=True
                )
            except ValueError as exc:
                logger.warning("[Discord] 无法还原按钮回调: %s", exc)
            else:
                source_message = getattr(interaction, "message", None)
                abm.message = [
                    ButtonInteraction(
                        action_id=action_id,
                        data=callback_data,
                        interaction_id=str(interaction.id),
                        source_message_id=(
                            str(source_message.id)
                            if source_message is not None
                            else None
                        ),
                        callback_data=custom_id,
                    )
                ]
        abm.sender = MessageMember(
            user_id=str(interaction.user.id) if interaction.user else "",
            nickname=interaction.user.display_name if interaction.user else "",
        )
        abm.raw_message = interaction
        abm.self_id = cast(str, self.bot_self_id)
        abm.session_id = str(interaction.channel_id)
        abm.message_id = str(interaction.id)
        return abm

    async def _attach_quoted_message(
        self, abm: AstrBotMessage, message: discord.Message
    ) -> None:
        """回复消息时把被引用的消息作为 Reply 放到消息链最前。"""
        reference = getattr(message, "reference", None)
        if not reference or message.type != discord.MessageType.reply:
            return
        quoted = reference.resolved
        if quoted is None:
            quoted = reference.cached_message
        if quoted is None and reference.message_id is not None:
            try:
                quoted = await message.channel.fetch_message(reference.message_id)
            except (
                discord.HTTPException,
                aiohttp.ClientError,
                asyncio.TimeoutError,
                OSError,
            ) as e:
                logger.warning(
                    "[Discord] Could not fetch replied-to message %s: %s",
                    reference.message_id,
                    e,
                )
        # Deleted references are sentinels without message content.
        if isinstance(quoted, discord.Message):
            # Quoted attachments stay in the quote; plugins read images from Reply.chain.
            chain = [
                *self._content_components(quoted.content, quoted),
                *(self._attachment_component(item) for item in quoted.attachments),
            ]
            abm.message.insert(
                0,
                Reply(
                    id=str(quoted.id),
                    chain=chain,
                    message_str="".join(
                        f"@{part.name or part.qq}"
                        if isinstance(part, At)
                        else part.text
                        for part in chain
                        if isinstance(part, At | Plain)
                    ).strip(),
                    sender_id=str(quoted.author.id),
                    sender_nickname=quoted.author.display_name,
                ),
            )

    async def convert_message(self, data: dict) -> AstrBotMessage:
        """将平台消息转换成 AstrBotMessage（普通消息 / 组件交互两类）"""
        if data.get("type") == "interaction":
            abm = await self._convert_interaction_to_abm(data)
        else:
            abm = self._convert_message_to_abm(data)
            await self._attach_quoted_message(abm, data["message"])
        # 统一把 Record 媒体解析成本地 wav（media 统一，#7c366a708）
        for component in abm.message:
            if isinstance(component, Record):
                audio_ref = component.url or component.file
                if audio_ref:
                    path_wav = await MediaResolver(
                        audio_ref,
                        media_type="audio",
                        default_suffix=".wav",
                    ).to_path(target_format="wav")
                    component.file = path_wav
                    component.url = path_wav
                    component.path = path_wav
        return abm

    def create_event(
        self,
        message: AstrBotMessage,
        followup_webhook=None,
        is_ephemeral: bool = False,
    ) -> DiscordPlatformEvent:
        """Creates a Discord message event.

        Args:
            message: AstrBot message object to wrap.
            followup_webhook: Optional slash-command follow-up webhook.
            is_ephemeral: Whether the slash-command reply should be ephemeral.

        Returns:
            Created Discord message event.
        """
        return DiscordPlatformEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            client=self.client,
            interaction_followup_webhook=followup_webhook,
            is_ephemeral=is_ephemeral,
        )

    async def _fallback_defer(self, event: DiscordPlatformEvent) -> None:
        """回调在管线结束或 2 秒后仍未响应时代为 defer，Discord 的响应窗口是 3 秒。"""
        try:
            await asyncio.wait_for(event._pipeline_finished.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            pass
        await event.defer()

    async def handle_msg(
        self,
        message: AstrBotMessage,
        followup_webhook=None,
        user_locale: str | None = None,
        ephemeral: bool = False,
    ) -> None:
        """处理消息"""
        message_event = self.create_event(message, followup_webhook, ephemeral)

        # slash interaction 自带用户客户端 locale，放进事件 extras 供业务侧做语言判定/seed。
        # on_message（@bot/DM）路径无此信息，user_locale 为 None 不写。
        if user_locale:
            message_event.set_extra("user_locale", user_locale)

        # 服务器名放 extras：Group.group_name 已经被频道名占用（与 group_id 对应），
        # 而「哪个服务器的哪个频道」对业务侧同样有用。私聊没有 guild，不写。
        guild = getattr(message.raw_message, "guild", None)
        if guild is not None:
            message_event.set_extra("guild_id", str(guild.id))
            message_event.set_extra("guild_name", guild.name)

        if self.client.user is None:
            logger.error(
                "[Discord] Client is not ready (self.client.user is None); message handling skipped"
            )
            return

        if message_event.is_callback_event():
            asyncio.create_task(self._fallback_defer(message_event))

        if message_event.is_button_interaction():
            message_event.is_wake = True
            message_event.is_at_or_wake_command = True
            self.commit_event(message_event)
            return

        # Slash commands carry a follow-up webhook after their initial defer.
        if message_event.is_slash_command():
            message_event.is_wake = True
            message_event.is_at_or_wake_command = True
            self.commit_event(message_event)
            return

        # 2. 原生回调（按钮 / select / modal 提交）：是否唤醒由 WakingCheckStage 按 handler 决定
        if isinstance(message.raw_message, discord.Interaction):
            self.commit_event(message_event)
            return

        # 3. 处理普通消息（提及检测）
        # 确保 raw_message 是 discord.Message 类型，以便静态检查通过
        raw_message = message.raw_message
        if not isinstance(raw_message, discord.Message):
            logger.warning(
                f"[Discord] Non-Message type received and ignored: {type(raw_message)}"
            )
            return

        # 检查是否被@（User Mention 或 Bot 拥有的 Role Mention）
        is_mention = False

        # User Mention
        # 此时 Pylance 知道 raw_message 是 discord.Message，具有 mentions 属性
        if self.client.user in raw_message.mentions:
            is_mention = True

        # Role Mention（Bot 拥有的角色被提及）：依赖 members intent 解析 bot 角色，
        # 仅 full_message 模式可用；其余模式无 members intent，跳过角色@唤醒。
        if (
            self.message_mode == "full_message"
            and not is_mention
            and raw_message.role_mentions
        ):
            bot_member = None
            if raw_message.guild:
                try:
                    bot_member = raw_message.guild.get_member(
                        self.client.user.id,
                    )
                except Exception:
                    bot_member = None
            if bot_member and hasattr(bot_member, "roles"):
                bot_roles = set(bot_member.roles)
                mentioned_roles = set(raw_message.role_mentions)
                if (
                    bot_roles
                    and mentioned_roles
                    and bot_roles.intersection(mentioned_roles)
                ):
                    is_mention = True

        # 如果是被@的消息，设置为唤醒状态
        if is_mention:
            message_event.is_wake = True
            message_event.is_at_or_wake_command = True

        self.commit_event(message_event)

    @override
    async def terminate(self) -> None:
        logger.info("[Discord] Shutting down adapter...")
        self.shutdown_event.set()
        # 关闭时不再清理已注册指令：清理改由 discord_command_register='cleanup' 显式触发，
        # 避免每次重启/重载都对 Discord 发清空请求（全局清空易撞限速 stall 并超时）。

        if self._polling_task:
            self._polling_task.cancel()
            try:
                await asyncio.wait_for(self._polling_task, timeout=10)
            except asyncio.CancelledError:
                logger.info("[Discord] Polling task cancelled successfully.")
            except Exception as e:
                logger.warning(
                    f"[Discord] Error occurred while cancelling polling task: {e}"
                )
        logger.info("[Discord] Closing client connection...")
        if self.client and hasattr(self.client, "close"):
            try:
                await asyncio.wait_for(self.client.close(), timeout=10)
            except Exception as e:
                logger.warning(f"[Discord] Error occurred while closing client: {e}")
        logger.info("[Discord] Adapter shutdown complete.")

    def register_handler(self, handler_info) -> None:
        """注册处理器信息"""
        self.registered_handlers.append(handler_info)

    # 全局指令同步超时（秒）。全局注册可能撞 Discord 限速 stall，超时兜底避免无声永久挂起。
    _SYNC_TIMEOUT = 60

    @staticmethod
    def _scope_label(scope: str | None) -> str:
        """作用域日志标签：None→'global'；guild id→'guild <id>'。"""
        return f"guild {scope}" if scope else "global"

    async def _clear_scope_commands(self, guild_id: str | None) -> bool:
        """精确清空某作用域的全部斜杠指令：guild_id 给定→只清该 guild；None→清全局"""
        client = self.client
        app_id = client.application_id or (client.user.id if client.user else None)
        if not app_id:
            logger.warning(
                "[Discord] Cannot clear commands: application id unavailable."
            )
            return False
        label = self._scope_label(guild_id)
        try:
            if guild_id:
                coro = client.http.bulk_upsert_guild_commands(app_id, int(guild_id), [])
            else:
                coro = client.http.bulk_upsert_global_commands(app_id, [])
            await asyncio.wait_for(coro, timeout=self._SYNC_TIMEOUT)
            return True
        except asyncio.TimeoutError:
            logger.warning(
                f"[Discord] Clearing {label} commands timed out after {self._SYNC_TIMEOUT}s."
            )
            return False
        except Exception as e:
            logger.warning(f"[Discord] Failed to clear {label} commands: {e}")
            return False

    async def _sync_commands_by_mode(self) -> None:
        """按 discord_command_register 决定是否/如何把斜杠指令同步到 Discord。

        作用域由 discord_guild_id_for_debug 决定（设了→guild 即时；留空→全局 + user install）。
        每次都先 build + add_application_command，把带 callback 的本地对象放进 pending。
        跳过对 Discord 的写入、或 sync 失败时，仍须把已有 command id 写入
        Pycord 的 _application_commands（按 id 路由的主路径）。
        """
        mode = self.command_register_mode

        if mode == "off":
            logger.info(
                "[Discord] Command register mode is 'off'; no slash commands registered."
            )
            return

        if mode == "cleanup":
            # 只清当前配置的作用域（guild→只清该 guild；global→清全局）。
            logger.info(
                "[Discord] Command register mode is 'cleanup'; clearing slash commands on "
                f"{self._scope_label(self.guild_id)}..."
            )
            if await self._clear_scope_commands(self.guild_id):
                self._store_synced_fingerprint(None)
                self._store_command_ids(None)
                self.client.command_mention_map = {}
                logger.info(
                    "[Discord] Slash commands cleaned up. If commands were previously "
                    "registered to a different scope (e.g. a debug guild), set that guild "
                    "id in discord_guild_id_for_debug and run cleanup again to remove them."
                )
            return

        # startup_if_changed / force_startup
        built = self._build_and_add_commands()
        if not built:
            return

        fingerprint = self._compute_command_fingerprint(built)
        skip_sync = False
        effective_ids: dict[str, int] | None = None
        if (
            mode == "startup_if_changed"
            and fingerprint == self._load_synced_fingerprint()
        ):
            stored_ids = self._load_command_ids()
            live_ids = await self._fetch_live_command_ids()
            built_names = set(self._slash_to_cmd_name)
            if live_ids is not None and built_names <= set(live_ids):
                # 本轮指令都在远端；多余孤儿忽略，避免每次启动都 PUT。
                effective_ids = {name: live_ids[name] for name in built_names}
                if effective_ids != stored_ids:
                    self._store_command_ids(effective_ids)
                    logger.info(
                        "[Discord] Reconciled stored command ids with live Discord state."
                    )
                skip_sync = True
            elif live_ids is None and built_names <= set(stored_ids):
                # GET 失败但本地缓存覆盖了本轮指令，用缓存 hydrate，避免无谓写入。
                effective_ids = {name: stored_ids[name] for name in built_names}
                skip_sync = True
            elif live_ids is not None:
                logger.warning(
                    "[Discord] Live Discord commands differ from local build; syncing "
                    f"(live={sorted(live_ids)}, local={sorted(built_names)})."
                )
            else:
                logger.warning(
                    "[Discord] Live command ids unavailable and stored ids incomplete; "
                    "syncing."
                )

        if skip_sync and effective_ids is not None:
            self._bind_command_ids(built, effective_ids)
            logger.info(
                f"[Discord] Slash commands unchanged since last sync; skipping sync "
                f"({len(built)} commands remain routable)."
            )
            return

        if await self._sync_commands_guarded():
            self._store_synced_fingerprint(fingerprint)
            ids: dict[str, int] = {}
            for command in built:
                if not command.id:
                    continue
                try:
                    ids[command.name] = int(command.id)
                except (TypeError, ValueError):
                    continue
            if ids:
                # 合并而非覆盖：Pycord 只回填了部分指令时，别把其余指令的存盘 id 丢掉。
                # 残留的旧条目无害，所有消费点都先与本轮 build 的指令名取交集。
                self._store_command_ids({**self._load_command_ids(), **ids})
                self._bind_command_ids(built, ids)
            else:
                # Pycord 回填全 miss 时不要用空 dict 把存盘 id 抹掉。
                self._bind_stored_ids(built)
            logger.info("[Discord] Command synchronization completed.")
        else:
            self._bind_stored_ids(built)

    def _build_and_add_commands(self) -> list[discord.SlashCommand] | None:
        """按指令注册表（discord_command_schemas）构建并 add_application_command。

        不触发同步，仅把指令登记到 client.pending（用于路由）。返回构建出的指令列表；
        注册表 JSON 非法或为空时返回 None（已记录日志）。
        注册表为空时自动发现全部已激活指令并持久化（仅一次），之后保留用户编辑。
        """
        schemas = self._load_or_seed_command_schemas()
        if schemas is None:
            # JSON 解析失败，已记录日志；中止注册，避免破坏用户数据。
            return None
        if not schemas:
            logger.info(
                "[Discord] Command schema table is empty; no slash commands registered."
            )
            return None

        logger.info("[Discord] Registering slash commands from schema table...")
        built_commands: list[discord.SlashCommand] = []
        used_slash_names: set[str] = set()
        # 每次 build 重建 slash_name → cmd_name（不持久化，只 id 持久化）。
        self._slash_to_cmd_name = {}

        # 个人安装(User Install)与上下文：仅在全局注册(无调试 guild)时启用。
        # guild_ids 指定的服务器专属指令与 user_install 互斥，且不接受 contexts，故此时跳过。
        install_kwargs: dict[str, Any] = {}
        if self.enable_user_install and not self.guild_id:
            install_kwargs["integration_types"] = {
                discord.IntegrationType.guild_install,
                discord.IntegrationType.user_install,
            }
            install_kwargs["contexts"] = {
                discord.InteractionContextType.guild,
                discord.InteractionContextType.bot_dm,
                discord.InteractionContextType.private_channel,
            }
            logger.info(
                "[Discord] User install enabled: slash commands support guild + user "
                "installation, usable in guilds / DMs / private channels."
            )
        elif self.enable_user_install and self.guild_id:
            logger.info(
                "[Discord] User install requested but a debug guild ID is set; "
                "registering guild-scoped commands only (user install disabled)."
            )

        handlers = self._slash_handlers()
        for cmd_name, entry in schemas.items():
            if not isinstance(entry, dict):
                logger.warning(
                    f"[Discord] Skipping schema entry '{cmd_name}': not a JSON object."
                )
                continue
            if not entry.get("enabled", True):
                continue

            slash_name = str(entry.get("slash_name") or cmd_name).strip()
            if not re.match(r"^[a-z0-9_-]{1,32}$", slash_name):
                logger.warning(
                    f"[Discord] Skipping '{cmd_name}': invalid slash name '{slash_name}' "
                    "(must match ^[a-z0-9_-]{1,32}$)."
                )
                continue
            if slash_name in used_slash_names:
                logger.warning(
                    f"[Discord] Skipping '{cmd_name}': duplicate slash name '{slash_name}'."
                )
                continue

            description = (str(entry.get("description") or f"Command: {cmd_name}"))[
                :100
            ]
            options = self._build_options(
                entry.get("options"),
                handlers[cmd_name][1].param_docs if cmd_name in handlers else {},
            )
            # ephemeral 私密响应：per-trigger 静态位，defer 时刻锁定（事件还没进 pipeline）。
            ephemeral = bool(entry.get("ephemeral", False))

            # 回调用底层指令名（注册表的键）构造 message_str，
            # 保证自定义 slash_name 也能路由回原指令。
            callback = self._create_dynamic_callback(cmd_name, len(options), ephemeral)

            slash_kwargs: dict[str, Any] = {
                "name": slash_name,
                "description": description,
                "func": callback,
                "options": options,
                "guild_ids": [self.guild_id] if self.guild_id else None,
                **install_kwargs,
            }
            desc_localizations = self._filter_localizations(
                entry.get("description_localizations")
            )
            if desc_localizations:
                slash_kwargs["description_localizations"] = desc_localizations

            command = discord.SlashCommand(**slash_kwargs)
            self.client.add_application_command(command)
            used_slash_names.add(slash_name)
            built_commands.append(command)
            self._slash_to_cmd_name[slash_name] = cmd_name

        if not built_commands:
            logger.info("[Discord] No commands found for registration.")
            return None

        logger.info(
            f"[Discord] Built {len(built_commands)} commands: "
            f"{', '.join(c.name for c in built_commands)}",
        )
        if len(built_commands) > 100 and not self.guild_id:
            logger.warning(
                "[Discord] More than 100 global slash commands configured; Discord "
                "caps global commands at 100. Disable unneeded ones via "
                "'enabled': false in discord_command_schemas, or set a debug guild ID.",
            )
        return built_commands

    async def _sync_commands_guarded(
        self,
        *,
        commands: list[discord.SlashCommand] | None = None,
        guild_ids: list[int] | None = None,
    ) -> bool:
        """带超时与错误兜底地调用 Pycord sync_commands；永不外抛，返回是否成功。

        commands=[] 用于清空；commands=None 走 client.pending（各指令自带 guild_ids）。
        """
        kwargs: dict[str, Any] = {}
        if commands is not None:
            kwargs["commands"] = commands
            if guild_ids is not None:
                kwargs["guild_ids"] = guild_ids
        try:
            await asyncio.wait_for(
                self.client.sync_commands(**kwargs), timeout=self._SYNC_TIMEOUT
            )
            return True
        except asyncio.TimeoutError:
            logger.warning(
                f"[Discord] Command sync timed out after {self._SYNC_TIMEOUT}s "
                "(likely a Discord global rate-limit stall on command registration). "
                "Commands were not synced this round; set a debug guild ID for instant, "
                "separately-rate-limited guild registration.",
            )
            return False
        except RuntimeError as e:
            # reload 后旧 client 的 on_ready task 醒来时 session 已关，会抛 "Session is closed"。
            if "Session is closed" in str(e):
                logger.warning(
                    "[Discord] Command sync aborted: HTTP session already closed "
                    "(stale on_ready task after adapter reload).",
                )
                return False
            raise
        except discord.HTTPException as e:
            if self._is_daily_command_quota_error(e):
                logger.warning(
                    "[Discord] Daily application command create quota reached "
                    "(30034); command sync skipped. Existing commands should "
                    "continue to work until the quota resets.",
                )
                return False
            logger.warning(f"[Discord] Sync commands failed: {e}")
            return False

    def _compute_command_fingerprint(self, commands: list[discord.SlashCommand]) -> str:
        """对指令定义 + 作用域 + bot 身份算 sha256 指纹，用于变更检测。

        含作用域与 bot id → 切换 guild↔global 或更换 bot 时自动失效重同步。
        integration_types/contexts 由 set 推导成 list（顺序不稳定），先排序归一化。
        """
        bot_user_id = self.client.user.id if self.client and self.client.user else None
        payloads: list[dict] = []
        for command in commands:
            payload = command.to_dict()
            for key in ("integration_types", "contexts"):
                if isinstance(payload.get(key), list):
                    payload[key] = sorted(payload[key])
            payloads.append(payload)
        material = {
            "scope": "guild" if self.guild_id else "global",
            "guild_id": self.guild_id,
            "user_install": bool(self.enable_user_install and not self.guild_id),
            "bot_user_id": str(bot_user_id) if bot_user_id else None,
            "commands": payloads,
        }
        blob = json.dumps(material, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _load_synced_fingerprint(self) -> str | None:
        """读取上次成功同步的指令指纹（纯内部状态，不在 schema/WebUI 显示）。"""
        return self.config.get("discord_command_synced_fingerprint") or None

    def _store_synced_fingerprint(self, fingerprint: str | None) -> None:
        """写入并持久化已同步指纹；None 表示清除（cleanup 后）。"""
        self.config["discord_command_synced_fingerprint"] = fingerprint or ""
        astrbot_config = self._astrbot_config
        save_config = getattr(astrbot_config, "save_config", None)
        if callable(save_config):
            try:
                save_config()
            except Exception as e:
                logger.warning(
                    f"[Discord] Failed to persist command sync fingerprint: {e}. "
                    "Next restart may re-sync unnecessarily.",
                )

    def _load_command_ids(self) -> dict[str, int]:
        """读取已持久化的 slash_name → command id（纯内部状态，WebUI 隐藏）。"""
        raw = self.config.get("discord_command_ids") or ""
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): int(v) for k, v in data.items() if v is not None}

    def _store_command_ids(self, ids: dict[str, int] | None) -> None:
        """持久化 slash_name → id；None 表示清除（cleanup 后）。"""
        self.config["discord_command_ids"] = (
            json.dumps(ids, ensure_ascii=False) if ids else ""
        )
        astrbot_config = self._astrbot_config
        save_config = getattr(astrbot_config, "save_config", None)
        if callable(save_config):
            try:
                save_config()
            except Exception as e:
                logger.warning(
                    f"[Discord] Failed to persist command ids: {e}. "
                    "Command mentions may be unavailable until next sync.",
                )

    def _bind_command_ids(
        self, commands: list[discord.SlashCommand], ids: dict[str, int]
    ) -> None:
        """把 slash_name→id 写进 Pycord 路由表，并刷新 mention map。

        commands 为本轮 build 出的斜杠指令，ids 为 slash_name → command id。
        """
        cache = getattr(self.client, "_application_commands", None)
        if isinstance(cache, dict):
            for command in commands:
                cmd_id = ids.get(command.name)
                if cmd_id is None:
                    continue
                command.id = cmd_id
                # interaction.data["id"] 是原始 JSON 雪花，永远是 str；这是承重键。
                cache[str(cmd_id)] = command
                # 同时按 command.id（int）建键：Pycord 自己回填时存的是 HTTP 响应里的
                # str，而 remove_application_command 按 command.id 反查，两种键都留着
                # 才不会漏。
                cache[cmd_id] = command
        self._apply_command_ids(ids)

    def _bind_stored_ids(self, commands: list[discord.SlashCommand]) -> bool:
        """用存盘 id 兜底绑定本轮指令；存盘未覆盖全部指令时不动，返回是否绑定。

        用于 sync 失败、或 sync 成功但 Pycord 回填 miss 的场景：此时 Discord 上的指令
        仍在，存盘 id 是唯一可用来源，绑上比留空表更接近可用状态。
        """
        stored_ids = self._load_command_ids()
        names = set(self._slash_to_cmd_name)
        if not names <= set(stored_ids):
            return False
        self._bind_command_ids(commands, {name: stored_ids[name] for name in names})
        return True

    def _apply_command_ids(self, ids: dict[str, int]) -> None:
        """据 slash_name→id 构建 client.command_mention_map。

        仅按规范标识建键：Discord slash 名 + 底层命令名（cmd_name），均指向其</slash_name:id>
        """
        mention_map: dict[str, str] = {}
        for slash_name, cmd_id in ids.items():
            mention = f"</{slash_name}:{cmd_id}>"
            mention_map[slash_name] = mention
            cmd_name = self._slash_to_cmd_name.get(slash_name)
            if cmd_name:
                mention_map.setdefault(cmd_name, mention)
        self.client.command_mention_map = mention_map

    async def _fetch_live_command_ids(self) -> dict[str, int] | None:
        """拉取当前作用域 Discord 实际已注册指令的 slash_name→id"""
        client = self.client
        app_id = client.application_id or (client.user.id if client.user else None)
        if not app_id:
            return None
        try:
            if self.guild_id:
                coro = client.http.get_guild_commands(app_id, int(self.guild_id))
            else:
                coro = client.http.get_global_commands(app_id)
            raw = await asyncio.wait_for(coro, timeout=self._SYNC_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(
                f"[Discord] Fetching live command ids timed out after "
                f"{self._SYNC_TIMEOUT}s; falling back to stored ids."
            )
            return None
        except Exception as e:
            logger.warning(
                f"[Discord] Failed to fetch live command ids: {e}; "
                "falling back to stored ids."
            )
            return None
        ids: dict[str, int] = {}
        for cmd in raw or []:
            name = cmd.get("name")
            cmd_id = cmd.get("id")
            if name and cmd_id:
                ids[str(name)] = int(cmd_id)
        return ids

    @staticmethod
    def _is_daily_command_quota_error(error: discord.HTTPException) -> bool:
        return getattr(error, "code", None) == 30034

    def _load_or_seed_command_schemas(self) -> dict | None:
        """读取指令注册表；为空则自动发现全部指令、播种并持久化。

        返回注册表 dict；JSON 非法或结构错误时返回 None（中止注册，不动用户数据）。
        """
        raw = self.config.get("discord_command_schemas") or ""
        if not raw.strip():
            seeded = self._discover_default_schemas()
            self._persist_seeded_schemas(seeded)
            return seeded

        try:
            data = json.loads(raw)
        except (ValueError, TypeError) as e:
            logger.error(
                f"[Discord] Failed to parse discord_command_schemas JSON: {e}. "
                "Registration aborted; your config is left untouched.",
            )
            return None
        if not isinstance(data, dict):
            logger.error(
                "[Discord] discord_command_schemas must be a JSON object keyed by "
                "command name. Registration aborted.",
            )
            return None
        return data

    @staticmethod
    def _discover_default_schemas() -> dict:
        """发现全部已激活插件指令，生成默认注册表（每条=启用、slash 名=指令名、单 string 参数）。

        无实例状态依赖（只走全局 registry），声明为 staticmethod 便于 WebUI 路由在没有
        运行中适配器实例时也能调用（如平台被禁用）。
        """
        return {
            cmd_name: {
                "enabled": True,
                "slash_name": cmd_name,
                "description": description,
                "description_localizations": {},
                "options": [
                    {
                        "name": "params",
                        "description": "指令的所有参数",
                        "type": "string",
                        "description_localizations": {},
                        "required": False,
                    },
                ],
                "ephemeral": False,
            }
            for cmd_name, (
                description,
                _,
            ) in DiscordPlatformAdapter._slash_handlers().items()
        }

    @staticmethod
    def _slash_handlers() -> dict[str, tuple[str, StarHandlerMetadata]]:
        """可注册为斜杠指令的指令名 → (默认说明, handler)；同名指令多个 handler 时首个为准。"""
        found: dict[str, tuple[str, StarHandlerMetadata]] = {}
        for handler_md in star_handlers_registry:
            plugin = star_map.get(handler_md.handler_module_path)
            if plugin is None or not plugin.activated:
                continue
            if not handler_md.enabled:
                continue
            for event_filter in handler_md.event_filters:
                cmd_info = DiscordPlatformAdapter._extract_command_info(
                    event_filter, handler_md
                )
                if cmd_info and cmd_info[0] not in found:
                    found[cmd_info[0]] = (cmd_info[1], handler_md)
        return found

    def _persist_seeded_schemas(self, schemas: dict) -> None:
        """把播种出的注册表写回配置并持久化到 data/cmd_config.json。"""
        self.config["discord_command_schemas"] = json.dumps(
            schemas, ensure_ascii=False, indent=2
        )
        astrbot_config = self._astrbot_config
        save_config = getattr(astrbot_config, "save_config", None)
        if callable(save_config):
            try:
                save_config()
                logger.info(
                    f"[Discord] Seeded {len(schemas)} commands into "
                    "discord_command_schemas and saved config. Edit it in the WebUI to "
                    "customize slash names / descriptions / localizations.",
                )
            except Exception as e:
                logger.warning(
                    f"[Discord] Seeded commands but failed to persist config: {e}. "
                    "Edits this run are in-memory only.",
                )
        else:
            logger.warning(
                "[Discord] Seeded commands in-memory only (config object unavailable); "
                "they won't persist across restarts.",
            )

    def _build_options(
        self, raw_options: Any, param_docs: dict[str, str]
    ) -> list[discord.Option]:
        """从注册表条目的 options 构造 Discord 选项；未指定时给单个通用 params 选项。

        选项没写 description 时，取指令 docstring Args 里同名参数的说明，再没有就用选项名。

        作为框架能力，支持 Discord 全部参数类型（见 ``type_map``）。触发时回调按值的实际类型
        通用地映射进 AstrBot 消息模型（见 ``_create_dynamic_callback``）：标量入 message_str
        文本、user→``Comp.At``、attachment→``Image``/``File``、channel/role→Discord mention 文本。
        未知 type 告警回退 string。
        """
        # type 字段 → Discord 选项类型（覆盖全部可作参数的类型，scope 约定局部定义）
        type_map = {
            "string": discord.SlashCommandOptionType.string,
            "integer": discord.SlashCommandOptionType.integer,
            "number": discord.SlashCommandOptionType.number,
            "boolean": discord.SlashCommandOptionType.boolean,
            "user": discord.SlashCommandOptionType.user,
            "channel": discord.SlashCommandOptionType.channel,
            "role": discord.SlashCommandOptionType.role,
            "mentionable": discord.SlashCommandOptionType.mentionable,
            "attachment": discord.SlashCommandOptionType.attachment,
        }
        specs = (
            raw_options
            if isinstance(raw_options, list)
            else [
                {"name": "params", "description": "指令的所有参数", "required": False}
            ]
        )
        options: list[discord.Option] = []
        names: set[str] = set()
        for spec in specs:
            if not isinstance(spec, dict):
                continue
            name = str(spec.get("name") or "").strip()
            if not re.match(r"^[a-z0-9_-]{1,32}$", name):
                logger.warning(
                    f"[Discord] Skipping option with invalid name: {spec.get('name')!r}"
                )
                continue
            if name in names:
                continue
            opt_type = str(spec.get("type") or "string").strip().lower()
            if opt_type not in type_map:
                logger.warning(
                    f"[Discord] Option '{name}': unknown type {opt_type!r}, "
                    "falling back to 'string'."
                )
                opt_type = "string"
            opt_kwargs: dict[str, Any] = {
                "name": name,
                "description": (
                    str(spec.get("description") or param_docs.get(name) or name)
                )[:100],
                "required": bool(spec.get("required", False)),
            }
            loc = self._filter_localizations(spec.get("description_localizations"))
            if loc:
                opt_kwargs["description_localizations"] = loc
            choices = self._build_choices(name, opt_type, spec.get("choices"))
            if choices:
                opt_kwargs["choices"] = choices
            # input_type 是 discord.Option 的仅位置参数（签名 `/` 之前），必须位置传入；
            # 用 type=/input_type= 关键字会被丢进 **kwargs 忽略、退回默认 string。
            options.append(discord.Option(type_map[opt_type], **opt_kwargs))
            names.add(name)
        return options

    def _build_choices(
        self, opt_name: str, opt_type: str, raw_choices: Any
    ) -> list[discord.OptionChoice]:
        """从 option spec 的 choices 构造 Discord 原生下拉项；非 list/空时返回 []。

        choice 的value 按 option 的 type 转型（string→str / integer→int / number→float），转型失败、
        缺 name/value 或 string value 超 100 字符的项告警跳过。Discord 上限 25 项/选项，
        超出截断并告警；choices 仅 string/integer/number 类型合法，其余类型带 choices 时整体忽略
        """
        if not isinstance(raw_choices, list) or not raw_choices:
            return []
        # Discord 仅 STRING/INTEGER/NUMBER 选项可带 choices；其余类型带 choices 会让
        # sync_commands 因非法 payload 失败，故整体忽略并告警。
        if opt_type not in ("string", "integer", "number"):
            logger.warning(
                f"[Discord] Option '{opt_name}': choices are only valid for "
                f"string/integer/number options, not '{opt_type}'; ignoring choices."
            )
            return []
        # value 转型函数：按 option 类型对齐，非数值类型一律 str。
        casters = {"integer": int, "number": float}
        cast = casters.get(opt_type, str)
        out: list[discord.OptionChoice] = []
        for item in raw_choices:
            if not isinstance(item, dict):
                logger.warning(
                    f"[Discord] Option '{opt_name}': skipping non-object choice {item!r}."
                )
                continue
            cname = str(item.get("name") or "").strip()
            if not cname:
                logger.warning(
                    f"[Discord] Option '{opt_name}': skipping choice without a name."
                )
                continue
            raw_value = item.get("value")
            # value 是路由 token，缺失时无法转型/路由（避免 str(None)→"None"），直接跳过。
            if raw_value is None:
                logger.warning(
                    f"[Discord] Option '{opt_name}': choice '{cname}' has no value; skipping."
                )
                continue
            try:
                cvalue = cast(raw_value)
            except (TypeError, ValueError):
                logger.warning(
                    f"[Discord] Option '{opt_name}': choice '{cname}' value "
                    f"{raw_value!r} not coercible to {opt_type}; skipping."
                )
                continue
            # Discord 限制 string choice value ≤ 100 字符；截断会改变路由 token，故跳过。
            if isinstance(cvalue, str) and len(cvalue) > 100:
                logger.warning(
                    f"[Discord] Option '{opt_name}': choice '{cname}' value exceeds "
                    "100 chars (Discord limit); skipping."
                )
                continue
            choice_kwargs: dict[str, Any] = {"name": cname[:100], "value": cvalue}
            cloc = self._filter_localizations(item.get("name_localizations"))
            if cloc:
                choice_kwargs["name_localizations"] = cloc
            out.append(discord.OptionChoice(**choice_kwargs))
        if len(out) > 25:
            logger.warning(
                f"[Discord] Option '{opt_name}': {len(out)} choices exceed Discord's "
                "limit of 25; truncating to the first 25."
            )
            out = out[:25]
        return out

    @staticmethod
    def _filter_localizations(raw: Any) -> dict[str, str]:
        """过滤本地化字典到合法 Discord locale 码，非法键告警并丢弃。"""
        if not isinstance(raw, dict):
            return {}
        out: dict[str, str] = {}
        for key, value in raw.items():
            if key not in _DISCORD_VALID_LOCALE_SET:
                logger.warning(
                    f"[Discord] Ignoring unknown Discord locale code in localizations: {key!r}"
                )
                continue
            if isinstance(value, str) and value.strip():
                out[key] = value[:100]
        return out

    def _create_dynamic_callback(
        self, command_name: str, option_count: int, ephemeral: bool = False
    ):
        """为每个指令动态创建一个异步回调函数。

        command_name 为底层 AstrBot 指令名（注册表键），用于构造 message_str
        之后交给CommandFilter，即使 Discord 上的 slash 名被自定义，也能路由回原指令。

        ephemeral 为 per-trigger 私密响应位（注册表静态声明）：True 时本次触发的 defer 与
        全部 followup 都仅触发者可见。Discord 在 defer 时刻锁定该状态，故必须随注册一起静态传入。

        Pycord 用 options kwarg 注册时，会把每个 Option 按位置匹配到回调的具名参数并以该名回传值
        没有具名参数，多 Option 会触发 "Too many arguments passed to the options kwarg"。
        因此给回调挂一个合成 __signature__：ctx + arg0..argN-1，让 Pycord 把 N 个 Option
        分别绑定到 arg0..；运行时仍由 **kwargs 接收，再按 arg{i} 顺序取值。
        """
        param_names = [f"arg{i}" for i in range(option_count)]

        async def dynamic_callback(
            ctx: discord.ApplicationContext, **kwargs: Any
        ) -> None:
            # 1. 立即 ack：Discord 的 3 秒期限从交互创建时算起。
            # age 是 Discord 时钟（雪花 ID）减本机时钟，本机时钟偏差会混进去。
            age = (discord.utils.utcnow() - ctx.interaction.created_at).total_seconds()
            started = time.monotonic()
            followup_webhook = None
            try:
                # 晚到的 ack 会被 Discord 当场回 10062，超时只防请求挂死；
                # 提前取消会丢掉已被接受、只是响应回得慢的 ack。
                # ephemeral 在此刻锁定：True → 本次 defer + 全部 followup 仅触发者可见。
                await asyncio.wait_for(ctx.defer(ephemeral=ephemeral), timeout=10)
                followup_webhook = ctx.followup
            except asyncio.TimeoutError:
                logger.warning(
                    f"[Discord] Defer command '{command_name}' timed out "
                    f"(interaction age {age:.2f}s at callback, defer >10s)."
                )
                return
            except Exception as e:
                logger.warning(
                    f"[Discord] Failed to defer command '{command_name}' "
                    f"(interaction age {age:.2f}s at callback, "
                    f"defer {time.monotonic() - started:.2f}s): {e}"
                )
                return
            elapsed = time.monotonic() - started
            if age + elapsed > 1.5:
                logger.warning(
                    f"[Discord] Slow defer for command '{command_name}' "
                    f"(interaction age {age:.2f}s at callback, defer {elapsed:.2f}s)."
                )

            # 按声明顺序处理各参数值，通用映射进 AstrBot 消息模型（不绑定具体插件用法）：
            #   - User/Member  → Comp.At（@ 提及，与 on_message 路径语义一致）
            #   - Attachment   → Image（图片）/ File（其他）
            #   - Role/Channel → Discord mention 文本（<@&id> / <#id>），信息保留进 message_str
            #   - 标量(str/int/float/bool) → 文本进 message_str；CommandFilter 再按 handler 签名转型
            # 非标量进消息链 component，标量进位置文本串。
            parts = [command_name]
            extra_components: list[Any] = []
            for pname in param_names:
                value = kwargs.get(pname)
                if value is None:
                    continue
                if isinstance(value, (discord.User, discord.Member)):
                    extra_components.append(
                        At(qq=str(value.id), name=value.display_name)
                    )
                elif isinstance(value, discord.Attachment):
                    if (value.content_type or "").startswith("image/"):
                        extra_components.append(
                            Image(file=value.url, filename=value.filename)
                        )
                    else:
                        extra_components.append(
                            File(name=value.filename, url=value.url)
                        )
                elif isinstance(value, discord.Role):
                    parts.append(f"<@&{value.id}>")
                elif isinstance(value, (GuildChannel, discord.Thread, PrivateChannel)):
                    parts.append(f"<#{value.id}>")
                elif isinstance(value, discord.Object):
                    parts.append(str(value.id))
                else:
                    # 标量：保留 0 / False，仅跳过空字符串
                    text = str(value)
                    if text != "":
                        parts.append(text)
            message_str_for_filter = " ".join(parts)

            logger.debug(
                f"[Discord] Slash command '{command_name}' triggered. "
                f"Options: {kwargs}. Built command string: '{message_str_for_filter}'"
                f"{f', +{len(extra_components)} component(s)' if extra_components else ''}",
            )

            # 2. 构建 AstrBotMessage
            channel = ctx.channel
            abm = AstrBotMessage()
            if channel is not None:
                self._set_channel(abm, channel, ctx.guild_id)
            else:
                # 防守式兜底：channel 取不到时，仍能根据 guild_id/channel_id 推断会话信息
                abm.type = (
                    MessageType.GROUP_MESSAGE
                    if ctx.guild_id is not None
                    else MessageType.FRIEND_MESSAGE
                )
                if abm.type == MessageType.GROUP_MESSAGE:
                    abm.group_id = str(ctx.channel_id)

            abm.message_str = message_str_for_filter
            abm.sender = MessageMember(
                user_id=str(ctx.author.id),
                nickname=ctx.author.display_name,
            )
            abm.message = [Plain(text=message_str_for_filter), *extra_components]
            abm.raw_message = ctx.interaction
            abm.self_id = cast(str, self.bot_self_id)
            abm.session_id = str(ctx.channel_id)
            abm.message_id = str(ctx.interaction.id)

            # 3. 将消息、webhook、用户 locale 交给 handle_msg 处理。
            # slash interaction 自带 ctx.locale，写入事件 extras；on_message 路径无此信息。
            user_locale = str(ctx.locale) if ctx.locale else None
            await self.handle_msg(
                abm, followup_webhook, user_locale=user_locale, ephemeral=ephemeral
            )

        # 合成签名：ctx + arg0..argN-1，供 Pycord 把 Option 绑定到具名参数。
        # 实际仍由上面的 **kwargs 接收，运行时按 arg{i} 顺序取值。
        sig_params = [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        for pname in param_names:
            sig_params.append(
                inspect.Parameter(
                    pname,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    default=None,
                )
            )
        dynamic_callback.__signature__ = inspect.Signature(sig_params)  # type: ignore[attr-defined]

        return dynamic_callback

    @staticmethod
    def _extract_command_info(
        event_filter: Any,
        handler_metadata: StarHandlerMetadata,
    ) -> tuple[str, str, CommandFilter | None] | None:
        """从事件过滤器中提取指令信息"""
        cmd_name = None
        # is_group = False
        cmd_filter_instance = None

        if isinstance(event_filter, CommandFilter):
            # 暂不支持子指令注册为斜杠指令
            if (
                event_filter.parent_command_names
                and event_filter.parent_command_names != [""]
            ):
                return None
            cmd_name = event_filter.command_name
            cmd_filter_instance = event_filter

        elif isinstance(event_filter, CommandGroupFilter):
            # 暂不支持指令组直接注册为斜杠指令，因为它们没有 handle 方法
            return None

        if not cmd_name:
            return None

        # Discord 斜杠指令名称规范
        if cmd_name != cmd_name.lower() or not re.match(r"^[-_'\w]{1,32}$", cmd_name):
            logger.debug(f"[Discord] Skipping invalid slash command format: {cmd_name}")
            return None

        description = handler_metadata.desc or f"Command: {cmd_name}"
        if len(description) > 100:
            description = f"{description[:97]}..."

        return cmd_name, description, cmd_filter_instance
