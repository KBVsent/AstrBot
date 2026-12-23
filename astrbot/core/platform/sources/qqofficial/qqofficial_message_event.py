import asyncio
import base64
import copy
import json
import logging
import os
import random
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

import aiofiles
import botpy
import botpy.errors
import botpy.interaction
import botpy.message
import botpy.types
import botpy.types.message
from botpy import Client
from botpy.http import Route
from botpy.types import message
from botpy.types.message import MarkdownPayload, Media, Reference
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import (
    ActionRow,
    At,
    Button,
    File,
    Image,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.api.platform import AstrBotMessage, PlatformMetadata
from astrbot.core.platform.astrbot_message import Group
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.sources.qqofficial.qqofficial_chunked_upload import (
    QQOFFICIAL_CHUNKED_UPLOAD_THRESHOLD,
    QQOfficialChunkedUploader,
)
from astrbot.core.utils.imagehost import LocalBackend
from astrbot.core.utils.media_utils import MediaResolver, file_uri_to_path, is_file_uri

from ._image_host import image_host_backends
from ._markdown_media import image_to_markdown_fragment
from .components import QQCButton, QQCKeyboard


class APIReturnNoneError(Exception):
    pass


_IMAGE_UPLOAD_MAX_ATTEMPTS = 3


# 群信息与机器人在群状态两个接口都限 30 QPM，而群名是每条入站群消息都要回填的，
# 因此结果一律走缓存。键是 (group_openid, path) —— openid 按应用隔离，同一进程内
# 跑多个应用也不会撞。
_GROUP_QUERY_CACHE: OrderedDict[tuple[str, str], tuple[float, dict | None]] = (
    OrderedDict()
)
_GROUP_QUERY_CACHE_CAPACITY = 1000
_GROUP_INFO_PATH = "/v2/groups/{group_openid}/info"
_GROUP_BOT_STATE_PATH = "/v2/groups/{group_openid}/bot_state"
# bot_state 里的 allow_proactive_msg 与 recv_msg_setting 是用户随时可改的开关，而它
# 的主要用途正是「推送前先查一下会不会被拒」，脏读一小时会让这个检查失去意义，所以
# 它的 TTL 比群资料短得多。
_GROUP_QUERY_TTL_SECONDS = {_GROUP_INFO_PATH: 3600.0, _GROUP_BOT_STATE_PATH: 300.0}
# 失败也缓存：群名在入站时回填，机器人被移出群之类会让每条消息都白打一次请求，30 QPM
# 撑不住。但失败原因分不出来（botpy 只把 message 字符串抛上来），所以负缓存的 TTL
# 短得多，好让偶发错误自行恢复。
_GROUP_QUERY_NEGATIVE_TTL_SECONDS = 300.0
# 群名在入站时同步回填，接口卡住不能拖住消息进入管道。
_GROUP_QUERY_TIMEOUT_SECONDS = 3.0
# 同一个键正在进行的请求，并发的缓存未命中共用它，不重复占 30 QPM 的额度。
_GROUP_QUERY_INFLIGHT: dict[tuple[str, str], asyncio.Future[dict | None]] = {}


async def query_group_api(bot: Client, group_openid: str, path: str) -> dict | None:
    """打一次群维度的只读接口，带 TTL 缓存；失败返回 None。

    返回的是缓存内容的深拷贝：调用方拿到的是「原始字段」，改动它不该污染缓存，
    而 group_tags 是列表，浅拷贝挡不住原地修改。
    """
    key = (group_openid, path)
    now = time.time()
    cached = _GROUP_QUERY_CACHE.get(key)
    if cached is not None:
        cached_at, payload = cached
        ttl = (
            _GROUP_QUERY_TTL_SECONDS[path]
            if payload is not None
            else _GROUP_QUERY_NEGATIVE_TTL_SECONDS
        )
        if now - cached_at < ttl:
            _GROUP_QUERY_CACHE.move_to_end(key)
            return copy.deepcopy(payload)
        _GROUP_QUERY_CACHE.pop(key, None)

    inflight = _GROUP_QUERY_INFLIGHT.get(key)
    if inflight is None:

        async def fetch() -> dict | None:
            payload = None
            try:
                result = await asyncio.wait_for(
                    bot.api._http.request(
                        Route("GET", path, group_openid=group_openid)
                    ),
                    timeout=_GROUP_QUERY_TIMEOUT_SECONDS,
                )
                if isinstance(result, dict):
                    payload = result
            except Exception as e:
                logger.debug(f"[QQOfficial] 群接口调用失败 path={path}: {e}")
            _GROUP_QUERY_CACHE[key] = (now, payload)
            while len(_GROUP_QUERY_CACHE) > _GROUP_QUERY_CACHE_CAPACITY:
                # 最久未命中的先出（读命中会 move_to_end）。
                _GROUP_QUERY_CACHE.popitem(last=False)
            return payload

        inflight = asyncio.ensure_future(fetch())
        _GROUP_QUERY_INFLIGHT[key] = inflight
        inflight.add_done_callback(lambda _: _GROUP_QUERY_INFLIGHT.pop(key, None))
    # shield：一个等待方被取消不能连带取消其他等待方共用的请求
    return copy.deepcopy(await asyncio.shield(inflight))


async def resolve_group(
    bot: Client, group_openid: str | None, incoming_name: str | None = None
) -> Group | None:
    """入站时回填群聊数据，供 group_name_display 之类直接读 message_obj.group 的地方使用。

    openid 为空时返回 None（等同于 AstrBotMessage.group_id setter 收到假值的行为），
    不发请求 —— 否则会打到 /v2/groups/None/info，并让 session_id 变成 None。

    接口取不到群名时用入站载荷自带的 incoming_name，再没有就留空 —— 回落成 openid
    会让「群名」变成一串 32 位十六进制，进了系统提示词只会误导模型，不如没有。
    """
    if not group_openid:
        return None
    info = await query_group_api(bot, group_openid, _GROUP_INFO_PATH)
    name = (info or {}).get("group_name")
    try:
        member_count = int((info or {}).get("group_member_num"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        member_count = None
    return Group(
        group_id=group_openid,
        # 只认字符串：接口用 null 表示无群名时，str() 会把它变成字面量 "None"。
        group_name=(name.strip() if isinstance(name, str) else "")
        or incoming_name
        or None,
        member_count=member_count,
    )


def _patch_qq_botpy_formdata() -> None:
    """Patch qq-botpy for aiohttp>=3.12 compatibility.

    qq-botpy 1.2.1 defines botpy.http._FormData._gen_form_data() and expects
    aiohttp.FormData to have a private flag named _is_processed, which is no
    longer present in newer aiohttp versions.
    """

    try:
        from botpy.http import _FormData  # type: ignore

        if not hasattr(_FormData, "_is_processed"):
            setattr(_FormData, "_is_processed", False)
    except Exception:
        logger.debug("[QQOfficial] Skip botpy FormData patch.")


_patch_qq_botpy_formdata()


def _qqofficial_retry(max_attempts: int = 5, *, log_retries: bool = True):
    """Retry decorator for QQ Official API transient errors (HTTP 500/504)"""
    return retry(
        retry=retry_if_exception_type(
            (
                botpy.errors.ServerError,
                botpy.errors.SequenceNumberError,
                OSError,
                asyncio.TimeoutError,
                APIReturnNoneError,
            )
        )
        # 内容违规是确定的拒收，交给 _send_with_markdown_fallback 去图重发
        & retry_if_exception(
            lambda e: QQOfficialMessageEvent.CONTENT_VIOLATION_ERROR not in str(e)
        ),
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=2, min=2, max=30),
        before_sleep=(
            before_sleep_log(cast(logging.Logger, logger), logging.WARNING)
            if log_retries
            else None
        ),
        reraise=True,
    )


_QQOFFICIAL_SEND_API_ERRORS = (
    botpy.errors.ForbiddenError,
    botpy.errors.MethodNotAllowedError,
    botpy.errors.NotFoundError,
    botpy.errors.SequenceNumberError,
    botpy.errors.ServerError,
)


@dataclass
class _Text:
    """一段正文：md 给 markdown（艾特写成标签），text 给群与 C2C 的纯文本（艾特写成 @昵称）。"""

    md: str
    text: str


@dataclass
class _ImagePiece:
    image: Image
    # 尝试内联时解析出的本地路径，回退原生图片时复用
    path: str | None = None


_Piece = _Text | _ImagePiece | Record | Video | File


@dataclass
class _NativeMedia:
    """一个原生媒体：kind 为 image、voice、video、file；image 的 source 是 base64，其余是路径或 URL。"""

    kind: str
    source: str
    # 频道 file_image 用的本地图片路径，网络图片没有
    path: str | None = None
    name: str | None = None


@dataclass
class _Outgoing:
    """一条形式已定的消息。

    群与 C2C 上带 media 的是原生媒体消息，正文只能是纯文本；频道的图片以 file_image 附在正文上。
    keyboard 只出现在 markdown 消息上。
    """

    markdown: bool
    md: str = ""
    text: str = ""
    keyboard: dict | None = None
    media: _NativeMedia | None = None
    reference_id: str | None = None


class _UserInfoRoute(Route):
    # Scope the current production API domain to the new user lookup.
    DOMAIN = "api.bot.qq.com"


class QQOfficialMessageEvent(AstrMessageEvent):
    MARKDOWN_NOT_ALLOWED_ERROR = "不允许发送原生 markdown"
    CONTENT_VIOLATION_ERROR = "消息内容违规"
    # QQ 的图片尺寸写在 alt 里：![图 #20px#20px](url)
    MARKDOWN_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)[ \t]?")
    KEYBOARD_MAX_ROWS = 5
    KEYBOARD_MAX_BUTTONS_PER_ROW = 5
    KEYBOARD_LABEL_MAX_CHARS = 10
    KEYBOARD_ACTION_DATA_MAX_BYTES = 1024
    IMAGE_FILE_TYPE = 1
    VIDEO_FILE_TYPE = 2
    VOICE_FILE_TYPE = 3
    FILE_FILE_TYPE = 4
    STREAM_MARKDOWN_NEWLINE_ERROR = "流式消息md分片需要\\n结束"
    # 没有正文但带 keyboard 时的占位（QQ markdown content 不可为空）
    EMPTY_MARKDOWN_PLACEHOLDER = "​"

    def __init__(
        self,
        message_str: str,
        message_obj: AstrBotMessage,
        platform_meta: PlatformMetadata,
        session_id: str,
        bot: Client,
        image_host_chain: list[str] | None = None,
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.bot = bot
        # 图床后端 id 有序优先链（对应全局 image_host 的 id）；空则用全部已启用后端。
        self._image_host_chain = image_host_chain
        self.send_buffer = None
        # bot 自己最后一条成功发出的消息 id，供 recall() 默认撤回使用
        self.last_sent_message_id: str | None = None
        self._interaction_acked = False
        self._interaction_ack_done = asyncio.Event()
        self._interaction_ack_code: int = 0
        source = getattr(message_obj, "raw_message", None)
        if isinstance(source, (botpy.message.C2CMessage, botpy.message.GroupMessage)):
            avatar = getattr(source.author, "avatar", None)
            if isinstance(avatar, str) and avatar.strip():
                self.set_extra("sender_avatar", avatar)

    def get_sender_group_nickname(self) -> str | None:
        """Get the sender's nickname in the current QQ group.

        Returns:
            The nickname supplied by the group event, or None if unavailable.
        """
        source = getattr(self.message_obj, "raw_message", None)
        if isinstance(source, botpy.message.GroupMessage):
            nickname = getattr(source.author, "member_nickname", None)
            if isinstance(nickname, str) and nickname.strip():
                return nickname
        return None

    async def get_user_info(self, user_openid: str) -> dict[str, Any] | None:
        """Fetch the basic profile of a QQ user on demand.

        Args:
            user_openid: The user's QQ OpenID in a C2C conversation.

        Returns:
            The profile payload, or None if the profile is unavailable.
        """
        if not user_openid.strip():
            return None

        route = _UserInfoRoute(
            "GET",
            "/v2/users/{user_openid}/info",
            user_openid=quote(user_openid, safe=""),
        )
        try:
            response = await asyncio.wait_for(
                self.bot.api._http.request(route),
                timeout=3,
            )
        except Exception as exc:
            logger.debug(
                "[QQOfficial] User info request failed: %s", type(exc).__name__
            )
            return None

        # qq-botpy returns text when the JSON content type includes a charset.
        if isinstance(response, str):
            try:
                response = json.loads(response)
            except json.JSONDecodeError:
                return None

        if isinstance(response, dict) and any(
            field in response
            for field in ("username", "avatar", "allow_proactive_msg", "union_openid")
        ):
            return response
        return None

    async def ack_interaction(self, code: int = 0) -> None:
        """向 QQ 官方上报按钮交互结果。

        code: 0=成功, 1=操作失败, 2=操作频繁, 3=重复操作, 4=没有权限, 5=仅管理员。

        每个 interaction 只会真正上报一次，重复调用会被忽略。
        非 interaction 事件调用本方法是 no-op。
        """
        if self._interaction_acked:
            logger.debug(f"[QQOfficial] ack_interaction 跳过(已 ack)，请求 code={code}")
            return
        interaction = self.message_obj.raw_message
        if not isinstance(interaction, botpy.interaction.Interaction):
            return
        self._interaction_acked = True
        self._interaction_ack_code = code
        logger.debug(
            f"[QQOfficial] ack_interaction 发送 code={code} id={interaction.id}"
        )
        try:
            await self.bot.api.on_interaction_result(interaction.id, code)
        except Exception as e:
            logger.warning(f"[QQOfficial] interaction ack 失败: {e}")
        finally:
            self._interaction_ack_done.set()

    async def _get_channel_group(
        self, source: botpy.message.Message, channel_id: str
    ) -> Group:
        """取子频道信息，接口失败时返回只带 ID 的对象。"""
        current_group = self.message_obj.group
        group = (
            current_group
            if current_group and current_group.group_id == channel_id
            else Group(group_id=channel_id)
        )
        try:
            channel = await self.bot.api.get_channel(channel_id)
            if not isinstance(channel, dict):
                logger.warning(
                    "[QQOfficial] Channel API returned an invalid response for %s",
                    channel_id,
                )
                return group

            group.group_name = channel.get("name") or group.group_name
            guild_id = channel.get("guild_id") or getattr(source, "guild_id", None)
            if guild_id:
                guild = await self.bot.api.get_guild(str(guild_id))
                if isinstance(guild, dict):
                    # QQ subchannels have no independent avatar or member roster;
                    # these fields describe their parent guild while the ID and
                    # name above continue to identify the current subchannel.
                    group.group_avatar = guild.get("icon") or group.group_avatar
                    group.group_owner = guild.get("owner_id") or group.group_owner
                    member_count = guild.get("member_count")
                    if member_count is not None:
                        try:
                            group.member_count = int(member_count)
                        except (TypeError, ValueError):
                            logger.warning(
                                "[QQOfficial] Guild API returned an invalid member_count for %s",
                                guild_id,
                            )
        except Exception as exc:
            logger.warning(
                "[QQOfficial] Failed to get channel info for %s: %s",
                channel_id,
                exc,
            )
        return group

    async def send(self, message: MessageChain) -> None:
        ret = await self._post_send(message=message)
        sent_id = self._extract_response_message_id(ret)
        if sent_id is not None:
            self.last_sent_message_id = sent_id

    async def recall(
        self, message_id: str | None = None, hidetip: bool = False
    ) -> bool:
        """撤回消息。

        Args:
            message_id: 要撤回的消息 id。为空时撤回 bot 自己最后发出的那条消息
            hidetip: 频道场景是否隐藏"消息已撤回"小灰条，群/C2C 场景忽略

        Returns:
            是否撤回成功
        """
        source = self.message_obj.raw_message
        mid = message_id or self.last_sent_message_id
        if not mid:
            logger.warning("[QQOfficial] recall 无可撤回的 message_id")
            return False

        http = self.bot.api._http
        target = self._v2_target()
        try:
            if group_openid := target.get("group_openid"):
                await http.request(
                    Route(
                        "DELETE",
                        "/v2/groups/{group_openid}/messages/{message_id}",
                        group_openid=group_openid,
                        message_id=mid,
                    )
                )
                return True
            if user_openid := target.get("openid"):
                await http.request(
                    Route(
                        "DELETE",
                        "/v2/users/{user_openid}/messages/{message_id}",
                        user_openid=user_openid,
                        message_id=mid,
                    )
                )
                return True
            match source:
                case botpy.message.Message() | botpy.interaction.Interaction() if (
                    source.channel_id
                ):
                    await self.bot.api.recall_message(
                        channel_id=str(source.channel_id),
                        message_id=mid,
                        hidetip=hidetip,
                    )
                case botpy.message.DirectMessage():
                    await http.request(
                        Route(
                            "DELETE",
                            "/dms/{guild_id}/messages/{message_id}",
                            guild_id=source.guild_id,
                            message_id=mid,
                        ),
                        params={"hidetip": str(hidetip).lower()},
                    )
                case _:
                    logger.debug(
                        "[QQOfficial] recall 不支持的消息源类型: %s", type(source)
                    )
                    return False
            return True
        except Exception as e:
            logger.info(f"[QQOfficial] 撤回失败 message_id={mid}: {e}")
            return False

    def _current_group_openid(self) -> str:
        """当前会话的 group_openid；频道 / 私聊场景为空字符串。

        频道消息的 group_id 存的是 channel_id，拿它去打 /v2/groups 必然出错，
        所以这里只认原始消息上的 group_openid，不走 get_group_id()。
        """
        return str(getattr(self.message_obj.raw_message, "group_openid", "") or "")

    async def get_group(self, group_id: str | None = None, **kwargs) -> Group | None:
        """获取群聊数据。私聊返回 None，频道消息不带 group_id 时返回当前子频道信息。

        群聊的当前会话直接用入站时回填好的对象（见 resolve_group），不重复请求。

        QQ 官方不提供群成员列表接口，group_owner / group_admins / members 恒为
        None；机器人自己在群里的角色见 get_group_bot_state()。
        """
        source = self.message_obj.raw_message
        channel_id = str(self.message_obj.group_id or "")
        if not group_id and channel_id and isinstance(source, botpy.message.Message):
            return await self._get_channel_group(source, channel_id)
        current = self._current_group_openid()
        target = str(group_id or "").strip() or current
        if not target:
            return None
        if target == current and self.message_obj.group is not None:
            return self.message_obj.group
        return await resolve_group(self.bot, target)

    async def get_group_info(
        self, group_id: str | None = None
    ) -> dict[str, Any] | None:
        """取群的完整资料，比 get_group() 多出简介 / 分类 / 标签 / 人数。

        返回原始字段：group_openid、group_name、group_finger_memo、
        group_class_text、group_tags、group_member_num。取不到返回 None。
        """
        target = str(group_id or "").strip() or self._current_group_openid()
        if not target:
            return None
        return await query_group_api(self.bot, target, _GROUP_INFO_PATH)

    async def get_group_bot_state(
        self, group_id: str | None = None
    ) -> dict[str, Any] | None:
        """取机器人自己在该群的状态，取不到返回 None。

        返回原始字段：member_openid、joined_at（RFC3339）、allow_proactive_msg、
        recv_msg_setting（all / only_mention / mention_and_context）、
        member_role（member / owner / admin）。

        allow_proactive_msg 尤其有用：为 false 时主动推送会被拒，值得在推送前先查。
        """
        target = str(group_id or "").strip() or self._current_group_openid()
        if not target:
            return None
        return await query_group_api(self.bot, target, _GROUP_BOT_STATE_PATH)

    async def _close_stream_segment(self, stream_payload: dict):
        """以 state=10 收尾当前流式段；流已开但 buffer 恰好为空时补最小收尾帧。

        QQ C2C 流式协议缺 state=10 会在超时后把整段回滚到首包（#10066）：
        中间分片已把全文发完、结尾没有剩余内容时也必须补一个 "\n" 收尾帧，
        否则客户端等不到结束帧，最终只显示首包几个字。
        """
        stream_payload["state"] = 10
        has_content = self.send_buffer is not None and any(
            (isinstance(c, Plain) and c.text) or not isinstance(c, Plain)
            for c in self.send_buffer.chain
        )
        if not has_content:
            # 只有空 Plain 的 buffer 也算空：发送规划会丢掉空文本，
            # 收尾帧照样缺席
            if stream_payload.get("id") is None:
                # 从未发出任何分片，无流可收
                return None
            self.send_buffer = MessageChain(chain=[Plain(text="\n")])
        return await self._post_send(stream=stream_payload)

    async def send_streaming(self, generator, use_fallback: bool = False):
        """流式输出仅支持消息列表私聊（C2C），其他消息源退化为普通发送"""
        # 先标记事件层“已执行发送操作”，避免异常路径遗漏
        await super().send_streaming(generator, use_fallback)
        # QQ C2C 流式协议：开始/中间分片使用 state=1，结束分片使用 state=10
        stream_payload = {"state": 1, "id": None, "index": 0, "reset": False}
        last_edit_time = 0  # 上次发送分片的时间
        throttle_interval = 1  # 分片间最短间隔 (秒)
        ret = None
        source = (
            self.message_obj.raw_message
        )  # 提前获取，避免 generator 为空时 NameError
        try:
            async for chain in generator:
                source = self.message_obj.raw_message

                if not isinstance(source, botpy.message.C2CMessage):
                    # 非 C2C 场景：直接累积，最后统一发（拷贝 delta，避免引用丢首字）
                    self._append_stream_delta(chain)
                    continue

                # ---- C2C 流式场景 ----

                # tool_call break 信号：工具开始执行，先把已有 buffer 以 state=10 结束当前流式段
                if chain.type == "break":
                    if (self.send_buffer and self.send_buffer.chain) or (
                        stream_payload.get("id") is not None
                    ):
                        ret = await self._close_stream_segment(stream_payload)
                        ret_id = self._extract_response_message_id(ret)
                        if ret_id is not None:
                            stream_payload["id"] = ret_id
                    # 重置 stream_payload，为下一段流式做准备
                    stream_payload = {
                        "state": 1,
                        "id": None,
                        "index": 0,
                        "reset": False,
                    }
                    last_edit_time = 0
                    continue

                # 累积内容（拷贝，避免上游复用 MessageChain 改写 buffer）
                self._append_stream_delta(chain)

                # 节流：按时间间隔发送中间分片
                current_time = asyncio.get_running_loop().time()
                if current_time - last_edit_time >= throttle_interval:
                    ret = cast(
                        message.Message,
                        await self._post_send(stream=stream_payload),
                    )
                    stream_payload["index"] += 1
                    ret_id = self._extract_response_message_id(ret)
                    if ret_id is not None:
                        stream_payload["id"] = ret_id
                    last_edit_time = asyncio.get_running_loop().time()
                    self.send_buffer = None  # 清空已发送的分片，避免下次重复发送旧内容

            if isinstance(source, botpy.message.C2CMessage):
                # 结束流式对话，发送 buffer 中剩余内容（空尾也要补收尾帧）
                ret = await self._close_stream_segment(stream_payload)
            else:
                ret = await self._post_send()

        except Exception as e:
            logger.error(f"发送流式消息时出错: {e}", exc_info=True)
            # 避免累计内容在异常后被整包重复发送：仅清理缓存，不做非流式整包兜底
            # 如需兜底，应该只发送未发送 delta（后续可继续优化）
            self.send_buffer = None

        return None

    def _append_stream_delta(self, chain: MessageChain) -> None:
        """Append stream delta into an owned buffer (copy components).

        Holding the yielded MessageChain by reference drops leading characters
        when upstream reuses/mutates the same chain between yields. Non-Plain
        components are deep-copied for the same reason.
        """
        if not self.send_buffer:
            self.send_buffer = MessageChain(
                use_t2i_=chain.use_t2i_,
                use_markdown_=chain.use_markdown_,
                type=chain.type,
            )
        for comp in chain.chain:
            if isinstance(comp, Plain):
                # Preserve original text value (do not coerce falsy with `or ""`).
                self.send_buffer.chain.append(Plain(text=comp.text))
            else:
                self.send_buffer.chain.append(copy.deepcopy(comp))

    @staticmethod
    def _extract_response_message_id(ret) -> str | None:
        """兼容 qq-botpy 返回 Message 对象或 dict 两种形态。"""
        if ret is None:
            return None
        if isinstance(ret, dict):
            ret_id = ret.get("id")
            return str(ret_id) if ret_id is not None else None
        ret_id = getattr(ret, "id", None)
        return str(ret_id) if ret_id is not None else None

    @staticmethod
    def _resolve_reference_id(source, reply_id: str) -> str | None:
        """把消息链里 Reply.id 解析成 QQ 引用回复真正需要的 message_id。

        - 群/C2C：QQ 只认 REFIDX（message_scene.ext.msg_idx），不认 ROBOT1.0_xxx
          形式的 message_id。若调用方传的已是 REFIDX（前缀 ``REFIDX_``）则直接用；
          否则视作「引用当前触发消息」，取该消息解析出的 REFIDX。
        - 频道（Message/DirectMessage）：直接使用真实 message_id。
        """
        if isinstance(source, (botpy.message.GroupMessage, botpy.message.C2CMessage)):
            if reply_id.startswith("REFIDX_"):
                return reply_id
            return getattr(source, "message_reference_id", None)
        return reply_id

    @staticmethod
    async def _parse_chain(
        message: MessageChain, c2c: bool = False
    ) -> tuple[list[_Piece], dict | None, str | None]:
        """把消息链按顺序拆成正文与媒体片段，另取出 keyboard 与引用的消息 id。

        c2c 为 True 时省略 At：C2C 的 markdown 拒收艾特标签。
        """
        pieces: list[_Piece] = []
        keyboard: dict | None = None
        reference_id: str | None = None
        pending_buttons: list[QQCButton] = []
        action_rows: list[ActionRow] = []

        def add_text(md: str, text: str) -> None:
            if pieces and isinstance(pieces[-1], _Text):
                pieces[-1].md += md
                pieces[-1].text += text
            else:
                pieces.append(_Text(md, text))

        for seg in message.chain:
            if isinstance(seg, Plain):
                add_text(seg.text, seg.text)
            elif isinstance(seg, At):
                mention_id = str(seg.qq) if seg.qq else ""
                if mention_id and mention_id != "all" and not c2c:
                    add_text(
                        f'<qqbot-at-user id="{mention_id}" />',
                        f"@{seg.name}" if seg.name else "",
                    )
            elif isinstance(seg, Reply):
                reference_id = str(seg.id) if seg.id is not None else None
            elif isinstance(seg, QQCKeyboard):
                keyboard = seg.to_dict()
            elif isinstance(seg, QQCButton):
                pending_buttons.append(seg)
            elif isinstance(seg, Image):
                pieces.append(_ImagePiece(seg))
            elif isinstance(seg, Record | Video | File):
                pieces.append(seg)
            elif isinstance(seg, ActionRow):
                action_rows.append(seg)
            else:
                logger.debug(f"qq_official 忽略 {seg.type}")

        # 裸 QQCButton 自动包一层 keyboard（仅当未显式传 QQCKeyboard 时）
        if keyboard is None and pending_buttons:
            keyboard = QQCKeyboard(rows=[pending_buttons]).to_dict()
        # 通用 ActionRow 只在没有原生键盘时生效，没有正文也没有图片时拿它的说明文字当正文
        if keyboard is None and action_rows:
            keyboard = await asyncio.to_thread(
                QQOfficialMessageEvent._parse_keyboard, message
            )
            if keyboard and not any(
                isinstance(p, _ImagePiece) or (isinstance(p, _Text) and p.md)
                for p in pieces
            ):
                fallback = next(
                    (row.fallback_text for row in action_rows if row.fallback_text), ""
                ) or " / ".join(b.label for row in action_rows for b in row.buttons)
                add_text(fallback, fallback)
        return pieces, keyboard, reference_id

    @staticmethod
    async def _native_media(piece: _Piece) -> _NativeMedia | None:
        """把媒体片段解析成可上传的原生媒体；解析不出来时返回 None，这个媒体不发。"""
        if isinstance(piece, _ImagePiece):
            ref = piece.path or piece.image.file
            if not ref:
                raise ValueError("Unsupported image file format")
            image_is_local = is_file_uri(ref)
            if not image_is_local:
                try:
                    image_is_local = os.path.exists(ref)
                except OSError:
                    image_is_local = False
            resolver = MediaResolver(ref, media_type="image")
            if not image_is_local:
                return _NativeMedia("image", await resolver.to_base64())
            async with resolver.as_path() as resolved:
                return _NativeMedia(
                    "image",
                    await asyncio.to_thread(resolved.to_base64),
                    path=str(resolved.path.resolve()),
                )
        if isinstance(piece, Record):
            record_ref = piece.url or piece.file
            if not record_ref:
                return None
            try:
                path = await MediaResolver(
                    record_ref, media_type="audio", default_suffix=".wav"
                ).to_path(target_format="tencent_silk")
            except Exception as e:
                logger.error(f"处理语音时出错: {e}")
                return None
            return _NativeMedia("voice", path)
        if isinstance(piece, Video):
            source = file_uri_to_path(piece.file) if piece.file else None
            return _NativeMedia("video", source) if source else None
        if isinstance(piece, File):
            source = piece.file_ or piece.url
            if source:
                source = file_uri_to_path(source)
            return _NativeMedia("file", source, name=piece.name) if source else None
        return None

    @staticmethod
    async def _inline_images(
        pieces: list[_Piece],
        image_host_chain: list[str] | None,
        local_image_hosts: dict[str, LocalBackend],
    ) -> list[_Piece]:
        """把图片全部换成 markdown 片段；有一张转不了就原样返回，图片都按原生发送。

        原生图片一条只能带一张，部分内联会让正文跟着回退。
        """
        inlined: list[_Piece] = []
        for piece in pieces:
            if isinstance(piece, _ImagePiece):
                piece.path = await piece.image.convert_to_file_path()
                fragment = await image_to_markdown_fragment(
                    piece.path, image_host_chain, local_image_hosts
                )
                if fragment is None:
                    logger.warning("[QQOfficial] 图片转 markdown 失败，改发原生图片。")
                    return pieces
                inlined.append(_Text(fragment, fragment))
            else:
                inlined.append(piece)
        return inlined

    @classmethod
    async def _plan_messages(
        cls,
        message: MessageChain,
        *,
        target: dict[str, str],
        image_host_chain: list[str] | None,
        local_image_hosts: dict[str, LocalBackend],
    ) -> list[_Outgoing]:
        """把消息链定成一组形式确定的消息，被动回复与主动推送共用。

        target 非空即群与 C2C（v2），那里的原生媒体消息只能带一个媒体和纯文本正文，不能带 keyboard。
        要 markdown 的消息（带 keyboard，或群与 C2C 显式 use_markdown(True)）先把图片全部内联，
        剩下的原生媒体留在原位各自成条，前后正文分段成 markdown，keyboard 挂在最后一段上。
        其余消息按媒体拆分，每条至多一个媒体，正文随它发出。
        """
        v2 = bool(target)
        pieces, keyboard, reference_id = await cls._parse_chain(
            message, c2c="openid" in target
        )
        use_md = message.use_markdown_
        if keyboard is not None and use_md is False:
            logger.warning("[QQOfficial] 检测到按钮组件，自动启用 markdown 模式")

        def joined(parts: list[_Piece]) -> tuple[str, str]:
            texts = [p for p in parts if isinstance(p, _Text)]
            # 频道的纯文本照样渲染艾特标签，用 markdown 那一版
            return "".join(p.md for p in texts), "".join(
                p.text if v2 else p.md for p in texts
            )

        async def native(piece: _Piece) -> _NativeMedia | None:
            # 频道只能以 file_image 附带本地图片，其余媒体不必解析
            if not v2 and not isinstance(piece, _ImagePiece):
                return None
            media = await cls._native_media(piece)
            return media if v2 or (media and media.path) else None

        planned: list[_Outgoing] = []
        if keyboard is not None or (use_md is True and v2):
            pieces = await cls._inline_images(
                pieces, image_host_chain, local_image_hosts
            )
            run: list[_Piece] = []

            def flush() -> None:
                md, text = joined(run)
                planned.append(_Outgoing(markdown=True, md=md, text=text))
                run.clear()

            for piece in pieces:
                if isinstance(piece, _Text):
                    run.append(piece)
                elif media := await native(piece):
                    flush()
                    planned.append(_Outgoing(markdown=False, media=media))
            flush()
            if keyboard is not None:
                last = next((o for o in reversed(planned) if o.markdown and o.md), None)
                if last is None:
                    last = planned[-1]
                    last.md = last.text = cls.EMPTY_MARKDOWN_PLACEHOLDER
                last.keyboard = keyboard
        else:
            chunks: list[list[_Piece]] = [[]]
            for piece in pieces:
                if not isinstance(piece, _Text) and any(
                    not isinstance(p, _Text) for p in chunks[-1]
                ):
                    chunks.append([])
                chunks[-1].append(piece)
            for chunk in chunks:
                item = next((p for p in chunk if not isinstance(p, _Text)), None)
                media = await native(item) if item is not None else None
                md, text = joined(chunk)
                planned.append(
                    _Outgoing(
                        markdown=use_md is not False and not (v2 and media is not None),
                        md=md,
                        text=text,
                        media=media,
                    )
                )

        kept: list[_Outgoing] = []
        for out in planned:
            if out.media is None and out.keyboard is None:
                if out.markdown and not out.md:
                    continue
                if not out.markdown and not out.text:
                    if out.md:
                        logger.warning(
                            "[QQOfficial] 纯文本无法艾特，只含无昵称艾特的消息未发送。"
                        )
                    continue
            kept.append(out)
        if reference_id:
            carrier = next((o for o in kept if cls._accepts_reference(o)), None)
            if carrier is None:
                logger.debug(
                    "[QQOfficial] 消息为 markdown 或含语音/视频/文件/按钮，忽略引用回复。"
                )
            else:
                carrier.reference_id = reference_id
        return kept

    async def _build_payload(self, out: _Outgoing, *, target: dict[str, str]) -> dict:
        """组装一条消息的接口字段；target 为空表示频道。msg_id、event_id 由调用方补。

        主动推送借用时 self 只需有 bot 属性。
        """
        payload: dict | None = None
        if out.media is not None and target:
            if out.media.kind == "image":
                media = await self.upload_group_and_c2c_image(
                    out.media.source, self.IMAGE_FILE_TYPE, **target
                )
            else:
                file_type = {
                    "voice": self.VOICE_FILE_TYPE,
                    "video": self.VIDEO_FILE_TYPE,
                    "file": self.FILE_FILE_TYPE,
                }[out.media.kind]
                media = await self.upload_group_and_c2c_media(
                    out.media.source, file_type, False, out.media.name, **target
                )
            if media:
                payload = {"msg_type": 7, "media": media, "content": out.text or None}
        if payload is None:
            if out.markdown:
                payload = {"msg_type": 2, "markdown": MarkdownPayload(content=out.md)}
                if out.keyboard is not None:
                    payload["keyboard"] = out.keyboard
            else:
                payload = {"msg_type": 0, "content": out.text}
        if target:
            payload["msg_seq"] = random.randint(1, 10000)
        else:
            # 频道接口不接受 v2 的 msg_type 与 msg_seq
            del payload["msg_type"]
            if out.media is not None and out.media.path:
                payload["file_image"] = out.media.path
        if out.reference_id:
            payload["message_reference"] = Reference(
                message_id=out.reference_id, ignore_get_message_error=True
            )
        return payload

    @staticmethod
    def _accepts_reference(out: _Outgoing) -> bool:
        """QQ 只允许纯文本与图片消息带引用，markdown、keyboard、语音、视频、文件都不行。"""
        if out.markdown or out.keyboard is not None:
            return False
        return out.media is None or out.media.kind == "image"

    def _v2_target(self) -> dict[str, str]:
        """当前会话的 v2 发送对象：群为 group_openid，C2C 为 openid，频道与频道私信为空。"""
        source = self.message_obj.raw_message
        match source:
            case botpy.message.GroupMessage() if source.group_openid:
                return {"group_openid": source.group_openid}
            case botpy.message.C2CMessage() if source.author.user_openid:
                return {"openid": source.author.user_openid}
            case botpy.interaction.Interaction() if (
                source.chat_type == 1 and source.group_openid
            ):
                return {"group_openid": source.group_openid}
            case botpy.interaction.Interaction() if (
                source.chat_type == 2 and source.user_openid
            ):
                return {"openid": source.user_openid}
        return {}

    async def _post_send(
        self, stream: dict | None = None, *, message: MessageChain | None = None
    ):
        """发送一条消息链；不传 message 时发流式累积的 send_buffer 并清空它。"""
        chain = message
        if chain is None:
            chain, self.send_buffer = self.send_buffer, None
        if not chain:
            return None

        source = self.message_obj.raw_message
        if not isinstance(
            source,
            botpy.message.Message
            | botpy.message.GroupMessage
            | botpy.message.DirectMessage
            | botpy.message.C2CMessage
            | botpy.interaction.Interaction,
        ):
            logger.warning(f"[QQOfficial] 不支持的消息源类型: {type(source)}")
            return None

        target = self._v2_target()
        plan = await self._plan_messages(
            chain,
            target=target,
            image_host_chain=self._image_host_chain,
            # 图床优先链里的 qqofficial 挂在当前会话的群或用户下
            local_image_hosts=image_host_backends(
                self.bot,
                self.platform_meta.id,
                group_openid=target.get("group_openid"),
                user_openid=target.get("openid"),
            ),
        )
        # C2C 流式只用于单条文本，富媒体时降级为普通发送，避免平台侧流式校验报错
        if stream and (len(plan) != 1 or plan[0].media is not None):
            logger.debug("[QQOfficial] 消息含富媒体或需拆分，降级为非流式发送。")
            stream = None

        ret = None
        for out in plan:
            ret = await self._deliver(source, out, target, stream)
        if plan:
            await super().send(chain)
        return ret

    async def _deliver(
        self,
        source: botpy.message.Message
        | botpy.message.GroupMessage
        | botpy.message.DirectMessage
        | botpy.message.C2CMessage
        | botpy.interaction.Interaction,
        out: _Outgoing,
        target: dict[str, str],
        stream: dict | None,
    ):
        """被动回复一条形式已定的消息。"""
        # C2C 流式最终分片（state=10）必须以换行结尾；开始与中间分片加了会强制换行
        if stream and stream.get("state") == 10:
            if out.md and not out.md.endswith("\n"):
                out.md += "\n"
            if out.text and not out.text.endswith("\n"):
                out.text += "\n"

        api = self.bot.api
        send_func: Callable[..., Awaitable[Any]]
        if group_openid := target.get("group_openid"):
            send_func = partial(api.post_group_message, group_openid=group_openid)
        elif openid := target.get("openid"):
            stream_arg = {"stream": stream} if stream else {}
            send_func = partial(self.post_c2c_message, openid=openid, **stream_arg)
        elif isinstance(source, botpy.message.DirectMessage):
            send_func = partial(api.post_dms, guild_id=source.guild_id)
        elif (
            isinstance(source, botpy.message.Message | botpy.interaction.Interaction)
            and source.channel_id
        ):
            send_func = partial(api.post_message, channel_id=str(source.channel_id))
        else:
            logger.error(
                "[QQOfficial] 回复目标缺失，消息未发送: %s", type(source).__name__
            )
            return None

        if out.reference_id:
            out.reference_id = self._resolve_reference_id(source, out.reference_id)
            if not out.reference_id:
                logger.debug("[QQOfficial] 无法解析引用 REFIDX，跳过引用回复。")
        payload = await self._build_payload(out, target=target)
        # 按钮回调用 event_id 换取被动回复配额，message_id 已在 _parse_interaction_to_abm 里设为它
        is_interaction = isinstance(source, botpy.interaction.Interaction)
        payload["event_id" if is_interaction else "msg_id"] = (
            self.message_obj.message_id
        )

        return await self._send_with_markdown_fallback(
            send_func=lambda p: send_func(**p),
            payload=payload,
            plain_text=out.text,
            stream=stream,
        )

    def is_callback_event(self) -> bool:
        """当前事件是否来自 QQ 消息按钮点击回调。"""
        raw = getattr(self.message_obj, "raw_message", None)
        return isinstance(raw, botpy.interaction.Interaction)

    def get_callback_data(self) -> str | None:
        if not self.is_callback_event():
            return None
        return self.get_interaction_button_data()

    def get_message_outline(self) -> str:
        """interaction 事件没有消息链，构造按钮摘要供日志使用。"""
        if not self.is_callback_event():
            return super().get_message_outline()
        button_id = self.get_interaction_button_id() or "?"
        button_data = self.get_interaction_button_data()
        if button_data:
            return f"[Button] id={button_id} data={button_data}"
        return f"[Button] id={button_id}"

    def get_interaction_button_id(self) -> str:
        """获取被点击按钮的 id（`QQCButton.id`）；非交互事件返回空串。"""
        if not self.is_callback_event():
            return ""
        raw = cast(botpy.interaction.Interaction, self.message_obj.raw_message)
        resolved = getattr(getattr(raw, "data", None), "resolved", None)
        return getattr(resolved, "button_id", "") or ""

    def get_interaction_button_data(self) -> str:
        """获取被点击按钮的 data（`QQCButton.data`）；非交互事件返回空串。"""
        if not self.is_callback_event():
            return ""
        raw = cast(botpy.interaction.Interaction, self.message_obj.raw_message)
        resolved = getattr(getattr(raw, "data", None), "resolved", None)
        return getattr(resolved, "button_data", "") or ""

    @staticmethod
    async def _send_with_markdown_fallback(
        send_func,
        payload: dict,
        plain_text: str,
        stream: dict | None = None,
    ):
        """发送包装：被动回复失败转主动发送，流式分片缺换行补发，markdown 被拒回退 content。"""
        try:
            return await send_func(payload)
        except _QQOFFICIAL_SEND_API_ERRORS as err:
            if QQOfficialMessageEvent.CONTENT_VIOLATION_ERROR in str(err):
                return await QQOfficialMessageEvent._resend_without_markdown_images(
                    send_func, payload, err
                )

            logger.info("[QQOfficial] 回复消息失败: %s, 尝试使用主动发送接口。", err)
            if payload.get("msg_id") or payload.get("event_id"):
                fallback_payload = payload.copy()
                fallback_payload.pop("msg_id", None)
                fallback_payload.pop("event_id", None)
                try:
                    ret = await send_func(fallback_payload)
                    logger.info("[QQOfficial] 使用主动发送接口发送成功。")
                    return ret
                except _QQOFFICIAL_SEND_API_ERRORS as fallback_err:
                    if QQOfficialMessageEvent.CONTENT_VIOLATION_ERROR in str(
                        fallback_err
                    ):
                        return await QQOfficialMessageEvent._resend_without_markdown_images(
                            send_func, fallback_payload, fallback_err
                        )
                    err = fallback_err
                    payload = fallback_payload

            if not isinstance(err, botpy.errors.ServerError):
                raise

            # QQ 流式 markdown 分片校验：内容必须以换行结尾。
            # 某些边界场景服务端仍可能判定失败，这里做一次修正重试。
            if stream and QQOfficialMessageEvent.STREAM_MARKDOWN_NEWLINE_ERROR in str(
                err
            ):
                retry_payload = payload.copy()

                markdown_payload = retry_payload.get("markdown")
                if isinstance(markdown_payload, dict):
                    md_content = cast(str, markdown_payload.get("content", "") or "")
                    if md_content and not md_content.endswith("\n"):
                        retry_payload["markdown"] = {"content": md_content + "\n"}

                content = cast(str | None, retry_payload.get("content"))
                if content and not content.endswith("\n"):
                    retry_payload["content"] = content + "\n"

                logger.warning(
                    "[QQOfficial] 流式 markdown 分片换行校验失败，已修正后重试一次。"
                )
                return await send_func(retry_payload)

            if (
                QQOfficialMessageEvent.MARKDOWN_NOT_ALLOWED_ERROR not in str(err)
                or not payload.get("markdown")
                or not plain_text
            ):
                raise

            logger.warning(
                "[QQOfficial] markdown 发送被拒绝，回退到 content 模式重试。"
            )
            fallback_payload = payload.copy()
            fallback_payload.pop("markdown", None)
            fallback_payload["content"] = plain_text
            if fallback_payload.get("msg_type") == 2:
                fallback_payload["msg_type"] = 0
            if stream:
                fallback_content = cast(str, fallback_payload.get("content") or "")
                if fallback_content and not fallback_content.endswith("\n"):
                    fallback_payload["content"] = fallback_content + "\n"
            return await send_func(fallback_payload)

    @staticmethod
    async def _resend_without_markdown_images(send_func, payload: dict, err: Exception):
        """去掉 markdown 图片重发一次；没有可去的图片时抛出 err。"""
        retry_payload = QQOfficialMessageEvent._without_markdown_images(payload)
        if retry_payload is None:
            raise err
        logger.warning("[QQOfficial] 消息内容违规，去掉 markdown 图片后重试一次。")
        return await send_func(retry_payload)

    @staticmethod
    def _without_markdown_images(payload: dict) -> dict | None:
        """去掉 markdown 正文里的图片；没有图片或去掉后正文为空时返回 None。"""
        markdown_payload = payload.get("markdown")
        if not isinstance(markdown_payload, dict):
            return None
        content = cast(str, markdown_payload.get("content") or "")
        stripped = QQOfficialMessageEvent.MARKDOWN_IMAGE_RE.sub("", content)
        if stripped == content or not stripped.strip():
            return None
        retry_payload = payload.copy()
        retry_payload["markdown"] = {**markdown_payload, "content": stripped}
        # 同一 msg_id 下 msg_seq 重复会被去重
        if "msg_seq" in retry_payload:
            retry_payload["msg_seq"] = random.randint(1, 10000)
        return retry_payload

    async def upload_group_and_c2c_image(
        self,
        image_base64: str,
        file_type: int,
        **kwargs,
    ) -> botpy.types.message.Media:
        payload = {
            "file_data": image_base64,
            "file_type": file_type,
            "srv_send_msg": False,
        }

        @_qqofficial_retry(_IMAGE_UPLOAD_MAX_ATTEMPTS, log_retries=False)
        async def _do_upload():
            if "openid" in kwargs:
                payload["openid"] = kwargs["openid"]
                route = Route(
                    "POST", "/v2/users/{openid}/files", openid=kwargs["openid"]
                )
            elif "group_openid" in kwargs:
                payload["group_openid"] = kwargs["group_openid"]
                route = Route(
                    "POST",
                    "/v2/groups/{group_openid}/files",
                    group_openid=kwargs["group_openid"],
                )
            else:
                raise ValueError("Invalid upload parameters")

            result = await self.bot.api._http.request(route, json=payload)
            if result is None:
                err_msg = "上传图片API返回None，触发重试"
                raise APIReturnNoneError(err_msg)
            return result

        try:
            result = await _do_upload()
        except APIReturnNoneError:
            logger.warning(
                "[QQOfficial] 上传图片失败：API 返回 None（共尝试 %s 次），"
                "file_type=%s, target=%s, data_size=%s bytes",
                _IMAGE_UPLOAD_MAX_ATTEMPTS,
                file_type,
                kwargs.get("group_openid") or kwargs.get("openid") or "-",
                len(image_base64),
            )
            raise

        if not isinstance(result, dict):
            raise RuntimeError(
                f"Failed to upload image, response is not dict: {result}"
            )

        return Media(
            file_uuid=result["file_uuid"],
            file_info=result["file_info"],
            ttl=result.get("ttl", 0),
        )

    async def upload_group_and_c2c_media(
        self,
        file_source: str,
        file_type: int,
        srv_send_msg: bool = False,
        file_name: str | None = None,
        **kwargs,
    ) -> Media:
        """Upload media to a QQ group or C2C session.

        Args:
            file_source: Local file path or remote URL to upload.
            file_type: QQ media type identifier.
            srv_send_msg: Whether QQ should send the media immediately.
            file_name: Optional display name for the uploaded file.
            **kwargs: Recipient identifier as ``openid`` or ``group_openid``.

        Returns:
            Metadata for the uploaded media.

        Raises:
            ValueError: No supported recipient identifier was provided.
            Exception: The upload request fails or returns an invalid response.
        """
        local_file = Path(file_source)
        if (
            local_file.is_file()
            and local_file.stat().st_size > QQOFFICIAL_CHUNKED_UPLOAD_THRESHOLD
        ):
            openid = kwargs.get("openid")
            group_openid = None if openid else kwargs.get("group_openid")
            if not openid and not group_openid:
                raise ValueError("Invalid upload parameters")
            uploader = QQOfficialChunkedUploader(self.bot.api._http)
            if openid:
                return await uploader.upload_c2c(
                    file_path=local_file,
                    file_type=file_type,
                    file_name=file_name or local_file.name,
                    user_openid=openid,
                    srv_send_msg=srv_send_msg,
                )
            return await uploader.upload_group(
                file_path=local_file,
                file_type=file_type,
                file_name=file_name or local_file.name,
                group_openid=cast(str, group_openid),
                srv_send_msg=srv_send_msg,
            )

        # 构建基础payload
        payload: dict = {"file_type": file_type, "srv_send_msg": srv_send_msg}
        if file_name:
            payload["file_name"] = file_name

        # 处理文件数据
        if os.path.exists(file_source):
            # 读取本地文件
            async with aiofiles.open(file_source, "rb") as f:
                file_content = await f.read()
                # use base64 encode
                payload["file_data"] = base64.b64encode(file_content).decode("utf-8")
        else:
            # 使用URL
            payload["url"] = file_source

        # 添加接收者信息和确定路由
        if "openid" in kwargs:
            payload["openid"] = kwargs["openid"]
            route = Route("POST", "/v2/users/{openid}/files", openid=kwargs["openid"])
        elif "group_openid" in kwargs:
            payload["group_openid"] = kwargs["group_openid"]
            route = Route(
                "POST",
                "/v2/groups/{group_openid}/files",
                group_openid=kwargs["group_openid"],
            )
        else:
            raise ValueError("Invalid upload parameters")

        @_qqofficial_retry()
        async def _do_upload():
            result = await self.bot.api._http.request(route, json=payload)
            if result is None:
                err_msg = "上传文件API返回None，触发重试"
                raise APIReturnNoneError(err_msg)
            return result

        try:
            result = await _do_upload()
        except APIReturnNoneError:
            logger.warning(
                "Media upload API returned None after 5 attempts: %s",
                file_source,
            )
            raise
        except (botpy.errors.ServerError, botpy.errors.SequenceNumberError):
            logger.error("Media upload failed after 5 attempts: %s", file_source)
            raise
        except Exception as exc:
            logger.error("Media upload request failed: %s", exc)
            raise

        if not isinstance(result, dict):
            raise RuntimeError(
                f"Failed to upload media, response is not dict: {result}"
            )

        return Media(
            file_uuid=result["file_uuid"],
            file_info=result["file_info"],
            ttl=result.get("ttl", 0),
        )

    async def post_c2c_message(
        self,
        openid: str,
        msg_type: int = 0,
        content: str | None = None,
        embed: message.Embed | None = None,
        ark: message.Ark | None = None,
        message_reference: message.Reference | None = None,
        media: message.Media | None = None,
        msg_id: str | None = None,
        msg_seq: int | None = 1,
        event_id: str | None = None,
        markdown: message.MarkdownPayload | None = None,
        keyboard: message.Keyboard | None = None,
        stream: dict | None = None,
    ) -> message.Message | None:
        payload = {
            key: value
            for key, value in locals().items()
            if key != "self" and value is not None
        }
        # QQ API does not accept stream.id=None; remove it when not yet assigned
        if "stream" in payload and payload["stream"] is not None:
            stream_data = dict(payload["stream"])
            if stream_data.get("id") is None:
                stream_data.pop("id", None)
            payload["stream"] = stream_data
        route = Route("POST", "/v2/users/{openid}/messages", openid=openid)

        retry_times = 3

        @_qqofficial_retry(retry_times)
        async def _do_request():
            result = await self.bot.api._http.request(route, json=payload)
            if result is None:
                err_msg = "发送消息API返回None，触发重试"
                raise APIReturnNoneError(err_msg)
            return result

        result = None
        try:
            result = await _do_request()
        except APIReturnNoneError:
            logger.warning(
                f"[QQOfficial] post_c2c_message: 发送消息失败，API 返回 None，共尝试{retry_times}次后放弃"
            )
            return None

        if not isinstance(result, dict):
            logger.error(f"[QQOfficial] post_c2c_message: 响应不是 dict: {result}")
            return None

        return message.Message(**result)

    @staticmethod
    def _parse_keyboard(message_chain: MessageChain) -> dict | None:
        """Convert portable action rows into a QQ inline keyboard.

        Args:
            message_chain: Portable message chain containing action rows.

        Returns:
            QQ keyboard payload, or None when no action rows are present.

        Raises:
            ValueError: The keyboard exceeds QQ limits or contains invalid data.
        """
        action_rows = [
            component
            for component in message_chain.chain
            if isinstance(component, ActionRow) and component.buttons
        ]
        if not action_rows:
            return None
        if len(action_rows) > QQOfficialMessageEvent.KEYBOARD_MAX_ROWS:
            raise ValueError("QQ inline keyboards support at most 5 rows.")

        rows = []
        button_ids: set[str] = set()
        style_map = {
            Button.Style.DEFAULT: 0,
            Button.Style.PRIMARY: 3,
            Button.Style.SUCCESS: 1,
            Button.Style.DANGER: 0,
        }
        for row in action_rows:
            if len(row.buttons) > QQOfficialMessageEvent.KEYBOARD_MAX_BUTTONS_PER_ROW:
                raise ValueError("QQ inline keyboard rows support at most 5 buttons.")
            buttons = []
            for button in row.buttons:
                if not button.id or button.id in button_ids:
                    raise ValueError(
                        "QQ inline keyboard button IDs must be non-empty and unique."
                    )
                if not button.label:
                    raise ValueError(
                        "QQ inline keyboard button labels cannot be empty."
                    )
                button_ids.add(button.id)

                if isinstance(button.action, Button.CallbackAction):
                    action_type = 1
                    action_data = encode_button_callback(
                        button.id, button.action.data, expires_at=row.action_expires_at
                    )
                elif isinstance(button.action, Button.UrlAction):
                    action_type = 0
                    action_data = button.action.url
                else:
                    raise ValueError("Unsupported QQ inline keyboard button action.")
                if (
                    len(action_data.encode("utf-8"))
                    > QQOfficialMessageEvent.KEYBOARD_ACTION_DATA_MAX_BYTES
                ):
                    raise ValueError(
                        "QQ inline keyboard button action data exceeds 1024 bytes."
                    )

                buttons.append(
                    {
                        "id": button.id,
                        "render_data": {
                            "label": button.label[
                                : QQOfficialMessageEvent.KEYBOARD_LABEL_MAX_CHARS
                            ],
                            "visited_label": button.label[
                                : QQOfficialMessageEvent.KEYBOARD_LABEL_MAX_CHARS
                            ],
                            "style": style_map[button.style],
                        },
                        "action": {
                            "type": action_type,
                            "permission": {"type": 2},
                            "data": action_data,
                        },
                    }
                )
            rows.append({"buttons": buttons})
        return {"content": {"rows": rows}}
