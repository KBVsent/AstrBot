import asyncio
import base64
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import botpy
import botpy.errors
import botpy.message
import pytest
from botpy.interaction import Interaction

from astrbot.api.event import MessageChain
from astrbot.api.message_components import (
    ActionRow,
    Button,
    ButtonInteraction,
    File,
    Image,
    Plain,
    Reply,
)
from astrbot.api.platform import (
    AstrBotMessage,
    MessageMember,
    MessageType,
    PlatformMetadata,
)
from astrbot.core.platform.button_interaction import encode_button_callback
from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
    _NativeMedia,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    QQOfficialPlatformAdapter,
)
from astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter import (
    botClient as QQOfficialBotClient,
)
from astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_adapter import (
    botClient as QQOfficialWebhookBotClient,
)


def _make_interaction(
    *,
    scene: str = "group",
    button_id: str = "approve",
    button_data: str | None = None,
) -> Interaction:
    resolved = {
        "button_id": button_id,
        "button_data": button_data
        or encode_button_callback("approve", {"request_id": "req-1"}),
        "message_id": "source-message-1",
        "user_id": "guild-user-1",
    }
    return Interaction(
        api=cast(Any, None),
        event_id="gateway-event-1",
        data=cast(
            Any,
            {
                "id": "interaction-1",
                "application_id": "app-1",
                "type": 11,
                "scene": scene,
                "chat_type": {"guild": 0, "group": 1, "c2c": 2}[scene],
                "data": {"type": 11, "resolved": resolved},
                "group_openid": "group-1",
                "group_member_openid": "member-1",
                "user_openid": "user-1",
                "guild_id": "guild-1",
                "channel_id": "channel-1",
                "timestamp": "2026-08-25T10:00:00+08:00",
                "version": 1,
            },
        ),
    )


def _parse(interaction: Interaction) -> AstrBotMessage:
    parsed = QQOfficialPlatformAdapter._parse_interaction_to_abm(interaction)
    assert parsed is not None
    return parsed


def _fake_bot(**api: Any) -> Any:
    return SimpleNamespace(api=SimpleNamespace(**api))


def _await_kwargs(mock: Any) -> dict[str, Any]:
    assert mock.await_args is not None
    return mock.await_args.kwargs


def _make_group_event() -> QQOfficialMessageEvent:
    raw = botpy.message.GroupMessage(
        api=cast(Any, None),
        event_id="event-1",
        data=cast(
            Any,
            {
                "id": "msg-1",
                "author": {"member_openid": "member-1"},
                "group_openid": "group-1",
                "content": "ping",
                "timestamp": "0",
            },
        ),
    )
    abm = AstrBotMessage()
    abm.message_id = "msg-1"
    abm.session_id = "group-1"
    abm.group_id = "group-1"
    abm.self_id = "bot-1"
    abm.sender = MessageMember(user_id="member-1")
    abm.type = MessageType.GROUP_MESSAGE
    abm.message_str = "ping"
    abm.message = []
    abm.raw_message = raw
    meta = PlatformMetadata(name="qq_official", description="test", id="test")
    bot = _fake_bot(post_group_message=AsyncMock())
    return QQOfficialMessageEvent(
        message_str="ping",
        message_obj=abm,
        platform_meta=meta,
        session_id="group-1",
        bot=bot,
    )


def test_qq_expired_callback_does_not_fall_back_to_button_id(monkeypatch):
    from astrbot.core.platform import button_interaction

    clock = [100.0]
    monkeypatch.setattr(button_interaction.time, "time", lambda: clock[0])
    interaction = _make_interaction(
        button_data=encode_button_callback("approve", expires_at=160)
    )
    clock[0] = 160.0
    component = _parse(interaction).message[0]
    assert isinstance(component, ButtonInteraction)
    assert component.action_id == "approve"
    assert component.callback_data == interaction.data.resolved.button_data
    assert component.callback_data is not None
    with pytest.raises(button_interaction.ButtonActionExpiredError):
        button_interaction.decode_button_callback(component.callback_data)


def test_qq_keyboard_renders_callback_and_url_buttons() -> None:
    chain = MessageChain(
        chain=[
            ActionRow(
                buttons=[
                    Button(
                        id="approve",
                        label="Approve request",
                        action=Button.CallbackAction(data={"request_id": "req-1"}),
                        style=Button.Style.PRIMARY,
                    ),
                    Button(
                        id="docs",
                        label="Docs",
                        action=Button.UrlAction(url="https://example.com/docs"),
                    ),
                ]
            )
        ]
    )

    keyboard = QQOfficialMessageEvent._parse_keyboard(chain)

    assert keyboard is not None
    buttons = keyboard["content"]["rows"][0]["buttons"]
    assert buttons[0] == {
        "id": "approve",
        "render_data": {
            "label": "Approve re",
            "visited_label": "Approve re",
            "style": 3,
        },
        "action": {
            "type": 1,
            "permission": {"type": 2},
            "data": encode_button_callback("approve", {"request_id": "req-1"}),
        },
    }
    assert buttons[1]["action"] == {
        "type": 0,
        "permission": {"type": 2},
        "data": "https://example.com/docs",
    }


def test_qq_keyboard_validates_platform_limits() -> None:
    chain = MessageChain(
        chain=[
            ActionRow(
                buttons=[
                    Button(
                        id=f"button-{index}",
                        label=str(index),
                        action=Button.CallbackAction(),
                    )
                    for index in range(6)
                ]
            )
        ]
    )

    with pytest.raises(ValueError, match="at most 5 buttons"):
        QQOfficialMessageEvent._parse_keyboard(chain)


@pytest.mark.asyncio
async def test_qq_group_send_includes_rendered_keyboard() -> None:
    event = _make_group_event()
    chain = MessageChain(
        chain=[
            Plain("Choose"),
            ActionRow(
                buttons=[
                    Button(
                        id="approve",
                        label="Approve",
                        action=Button.CallbackAction(data={"request_id": "req-1"}),
                    )
                ]
            ),
        ],
        use_markdown_=False,
    )
    await event.send(chain)

    kwargs = _await_kwargs(event.bot.api.post_group_message)
    assert kwargs["keyboard"]["content"]["rows"][0]["buttons"][0]["id"] == "approve"
    # QQ 的按钮只能挂在 markdown 消息上，use_markdown(False) 会被覆盖
    assert kwargs["msg_type"] == 2
    assert kwargs["markdown"]["content"] == "Choose"


@pytest.mark.asyncio
async def test_qq_interaction_reply_uses_gateway_event_id() -> None:
    interaction = _make_interaction(scene="c2c")
    abm = _parse(interaction)
    meta = PlatformMetadata(name="qq_official", description="test", id="test")
    event = QQOfficialMessageEvent(
        message_str="",
        message_obj=abm,
        platform_meta=meta,
        session_id=abm.session_id,
        bot=_fake_bot(),
    )
    event.post_c2c_message = AsyncMock(return_value=SimpleNamespace())
    chain = MessageChain(chain=[Plain("Callback received")], use_markdown_=False)

    await event.send(chain)

    kwargs = _await_kwargs(event.post_c2c_message)
    assert kwargs["event_id"] == "gateway-event-1"
    assert kwargs["event_id"] != "interaction-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("scene", ["group", "c2c"])
@pytest.mark.parametrize("media_type", ["image", "file"])
@pytest.mark.parametrize("source_type", ["message", "button"])
@pytest.mark.parametrize("use_markdown", [False, True])
@pytest.mark.parametrize("with_text", [False, True])
async def test_qq_reply_uploads_media(
    scene: str,
    media_type: str,
    source_type: str,
    use_markdown: bool,
    with_text: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compare ordinary and button replies through the real media parser.

    Args:
        scene: QQ group or C2C conversation.
        media_type: Image or file attachment to include with the text.
        source_type: Ordinary message or button interaction event.
        use_markdown: Whether the reply starts with a Markdown payload.
        with_text: Whether the attachment is accompanied by text.
        tmp_path: Temporary directory for local attachment fixtures.
        monkeypatch: Replaces the image host upload for inlined images.
    """
    fragment = "\n![img #1px #1px](https://img.example/pixel.png)\n"
    monkeypatch.setattr(
        "astrbot.core.platform.sources.qqofficial.qqofficial_message_event."
        "image_to_markdown_fragment",
        AsyncMock(return_value=fragment),
    )
    interaction = _make_interaction(scene=scene)
    abm = _parse(interaction)
    if source_type == "message":
        raw_data: Any = {
            "id": "msg-1",
            "author": {"member_openid": "member-1", "user_openid": "user-1"},
            "group_openid": "group-1",
            "content": "ping",
            "timestamp": "0",
        }
        message_class = (
            botpy.message.GroupMessage if scene == "group" else botpy.message.C2CMessage
        )
        abm.raw_message = message_class(
            api=cast(Any, None), event_id="gateway-event-1", data=raw_data
        )
        abm.message_id = "msg-1"

    event = QQOfficialMessageEvent(
        message_str="",
        message_obj=abm,
        platform_meta=PlatformMetadata(
            name="qq_official", description="test", id="test"
        ),
        session_id=abm.session_id,
        bot=_fake_bot(post_group_message=AsyncMock()),
    )
    event.post_c2c_message = AsyncMock()
    media = {"file_info": "uploaded-media"}
    event.upload_group_and_c2c_image = AsyncMock(return_value=media)
    event.upload_group_and_c2c_media = AsyncMock(return_value=media)
    if media_type == "image":
        path = tmp_path / "pixel.png"
        path.write_bytes(
            base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHosAAAAASUVORK5CYII="
            )
        )
        attachment = Image.fromFileSystem(str(path))
        upload = event.upload_group_and_c2c_image
    else:
        path = tmp_path / "attachment.txt"
        path.write_text("QQ media reproduction", encoding="utf-8")
        attachment = File(name=path.name, file=str(path))
        upload = event.upload_group_and_c2c_media

    await event.send(
        MessageChain(
            chain=cast(
                Any, ([Plain("Media reply")] if with_text else []) + [attachment]
            ),
            use_markdown_=use_markdown,
        )
    )

    send = cast(
        AsyncMock,
        event.bot.api.post_group_message
        if scene == "group"
        else event.post_c2c_message,
    )
    payloads = [call.kwargs for call in send.await_args_list]
    for payload in payloads:
        assert payload["group_openid" if scene == "group" else "openid"] == (
            "group-1" if scene == "group" else "user-1"
        )
        if source_type == "button":
            assert payload["event_id"] == "gateway-event-1"
            assert "msg_id" not in payload
    if media_type == "image" and use_markdown:
        # 原生图片会把整条改成 msg_type=7，显式 markdown 时图片内联进 markdown
        upload.assert_not_awaited()
        assert [(p["msg_type"], p["markdown"]["content"]) for p in payloads] == [
            (2, ("Media reply" if with_text else "") + fragment)
        ]
        return
    upload.assert_awaited_once()
    assert _await_kwargs(upload)["group_openid" if scene == "group" else "openid"] == (
        "group-1" if scene == "group" else "user-1"
    )
    media_payload = payloads[-1]
    assert media_payload["media"] == media
    assert media_payload["msg_type"] == 7
    assert "markdown" not in media_payload
    if use_markdown:
        # 原生媒体只带媒体，前面的正文另起一条 markdown
        assert media_payload["content"] is None
        assert [p["markdown"]["content"] for p in payloads[:-1]] == (
            ["Media reply"] if with_text else []
        )
    else:
        assert media_payload["content"] == ("Media reply" if with_text else None)
        assert len(payloads) == 1


@pytest.mark.asyncio
async def test_qq_partial_inline_failure_sends_every_image_natively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "astrbot.core.platform.sources.qqofficial.qqofficial_message_event."
        "image_to_markdown_fragment",
        AsyncMock(
            side_effect=["\n![img #1px #1px](https://img.example/a.png)\n", None]
        ),
    )
    pixel = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHosAAAAASUVORK5CYII="
    )
    images = []
    for name in ("a.png", "b.png"):
        (tmp_path / name).write_bytes(pixel)
        images.append(Image.fromFileSystem(str(tmp_path / name)))
    event = _make_group_event()
    event.upload_group_and_c2c_image = AsyncMock(return_value={"file_info": "m"})

    await event.send(MessageChain(chain=[Plain("Two"), *images], use_markdown_=True))

    send = cast(AsyncMock, event.bot.api.post_group_message)
    payloads = [call.kwargs for call in send.await_args_list]
    assert [p["msg_type"] for p in payloads] == [2, 7, 7]
    assert event.upload_group_and_c2c_image.await_count == 2
    # 正文只出现一次，也不夹带已内联那张图的 markdown 源码
    assert payloads[0]["markdown"]["content"] == "Two"
    assert [p.get("content") for p in payloads[1:]] == [None, None]


def _kb() -> ActionRow:
    return ActionRow(
        buttons=[Button(id="go", label="Go", action=Button.CallbackAction())]
    )


def _img() -> Image:
    return Image.fromURL("https://img.example/p.png")


def _file() -> File:
    return File(name="a.txt", file="/tmp/a.txt")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_chain", "use_markdown", "inline_ok", "v2", "expected"),
    [
        (lambda: [Plain("a")], None, True, True, ["md:a"]),
        (lambda: [Plain("a")], False, True, True, ["text:a"]),
        # 不要 markdown：按媒体拆分，正文随媒体发出
        (lambda: [Plain("a"), _img(), Plain("b")], None, True, True, ["image:ab"]),
        (
            lambda: [Plain("a"), _img(), Plain("b"), _img()],
            None,
            True,
            True,
            ["image:ab", "image:"],
        ),
        # 要 markdown：图片全部内联；否则原生媒体留在原位，正文按位置分段
        (lambda: [Plain("a"), _img(), _img()], True, True, True, ["md:a[i][i]"]),
        (
            lambda: [Plain("a"), _img(), Plain("b"), _img()],
            True,
            False,
            True,
            ["md:a", "image:", "md:b", "image:"],
        ),
        (
            lambda: [_file(), _img(), Plain("a"), _kb()],
            None,
            True,
            True,
            ["file:", "md:[i]a+kb"],
        ),
        # keyboard 挂在最后一段有正文的 markdown 上
        (
            lambda: [Plain("a"), _img(), _kb()],
            None,
            False,
            True,
            ["md:a+kb", "image:"],
        ),
        # 按钮强制 markdown；只有图片时不拿按钮文字当正文
        (lambda: [_img(), _kb()], False, False, True, ["image:", "md:\u200b+kb"]),
        # 引用挂在第一条能带引用的消息上
        (
            lambda: [_file(), _img(), Plain("a"), Reply(id="r")],
            None,
            True,
            True,
            ["file:", "image:a^"],
        ),
        # 频道发不了文件，只剩正文与按钮
        (lambda: [Plain("a"), _file(), _kb()], None, True, False, ["md:a+kb"]),
    ],
)
async def test_qq_plan_fixes_message_forms(
    make_chain: Any,
    use_markdown: bool | None,
    inline_ok: bool,
    v2: bool,
    expected: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_native_media(piece: Any) -> _NativeMedia:
        kind = "file" if isinstance(piece, File) else "image"
        return _NativeMedia(kind, "src")

    monkeypatch.setattr(
        QQOfficialMessageEvent, "_native_media", staticmethod(fake_native_media)
    )
    monkeypatch.setattr(Image, "convert_to_file_path", AsyncMock(return_value="p"))
    monkeypatch.setattr(
        "astrbot.core.platform.sources.qqofficial.qqofficial_message_event."
        "image_to_markdown_fragment",
        AsyncMock(return_value="[i]" if inline_ok else None),
    )

    plan = await QQOfficialMessageEvent._plan_messages(
        MessageChain(chain=make_chain(), use_markdown_=use_markdown),
        target={"group_openid": "g"} if v2 else {},
        image_host_chain=None,
        local_image_hosts={},
    )

    described = []
    for out in plan:
        if out.media is not None:
            assert out.keyboard is None
            line = f"{out.media.kind}:{out.text}"
        elif out.markdown:
            line = f"md:{out.md}" + ("+kb" if out.keyboard else "")
        else:
            line = f"text:{out.text}"
        described.append(line + ("^" if out.reference_id else ""))
    assert described == expected


@pytest.mark.asyncio
async def test_qq_guild_button_reply_attaches_local_image(tmp_path: Path) -> None:
    """Keep guild button images on the ordinary channel upload path.

    Args:
        tmp_path: Temporary directory for the local image fixture.
    """
    abm = _parse(_make_interaction(scene="guild"))
    event = QQOfficialMessageEvent(
        message_str="",
        message_obj=abm,
        platform_meta=PlatformMetadata(
            name="qq_official", description="test", id="test"
        ),
        session_id=abm.session_id,
        bot=_fake_bot(post_message=AsyncMock()),
    )
    path = tmp_path / "pixel.png"
    path.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aHosAAAAASUVORK5CYII="
        )
    )

    await event.send(
        MessageChain(
            chain=[Plain("Image reply"), Image.fromFileSystem(str(path))],
            use_markdown_=False,
        )
    )

    post_message = cast(AsyncMock, event.bot.api.post_message)
    post_message.assert_awaited_once()
    payload = _await_kwargs(post_message)
    assert payload["channel_id"] == "channel-1"
    assert payload["event_id"] == "gateway-event-1"
    assert payload["file_image"] == str(path.resolve())
    assert payload["content"] == "Image reply"
    assert "msg_type" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize("with_keyboard", [False, True])
async def test_qq_c2c_request_omits_unset_optional_fields(with_keyboard: bool) -> None:
    """Validate the wire payload rather than replacing the C2C send method.

    Args:
        with_keyboard: Whether an explicitly supplied keyboard must be retained.
    """
    event = _make_group_event()
    cast(Any, event.bot.api)._http = SimpleNamespace(
        request=AsyncMock(return_value={"id": "reply-1"})
    )
    keyboard = {"id": "keyboard-template"} if with_keyboard else None

    await event.post_c2c_message(
        openid="user-1",
        msg_type=2 if with_keyboard else 7,
        markdown={"content": "Choose"} if with_keyboard else None,
        media=cast(Any, None if with_keyboard else {"file_info": "uploaded-media"}),
        keyboard=cast(Any, keyboard),
        event_id="gateway-event-1",
    )

    payload = _await_kwargs(cast(Any, event.bot.api)._http.request)["json"]
    assert all(value is not None for value in payload.values())
    assert payload["event_id"] == "gateway-event-1"
    assert "msg_id" not in payload
    if with_keyboard:
        assert payload["keyboard"] == keyboard
        assert "media" not in payload
    else:
        assert payload["media"] == {"file_info": "uploaded-media"}
        assert "keyboard" not in payload


@pytest.mark.asyncio
async def test_qq_send_fallback_removes_reply_references() -> None:
    event = _make_group_event()
    sent_payloads = []

    async def send(payload):
        sent_payloads.append(payload)
        if len(sent_payloads) == 1:
            raise botpy.errors.ServerError("invalid event_id")
        return {"ok": True}

    result = await event._send_with_markdown_fallback(
        send_func=send,
        payload={
            "content": "Callback received",
            "msg_id": "source-message-1",
            "event_id": "gateway-event-1",
        },
        plain_text="Callback received",
    )

    assert result == {"ok": True}
    assert sent_payloads[0]["event_id"] == "gateway-event-1"
    assert "event_id" not in sent_payloads[1]
    assert "msg_id" not in sent_payloads[1]


@pytest.mark.asyncio
async def test_qq_content_violation_retries_without_markdown_images() -> None:
    event = _make_group_event()
    sent_payloads = []

    async def send(payload):
        sent_payloads.append(payload)
        if "](" in payload["markdown"]["content"]:
            raise botpy.errors.ServerError("消息内容违规")
        return {"ok": True}

    cover = "![图片Holder #20px#20px](https://example.com/000695.png)"
    result = await event._send_with_markdown_fallback(
        send_func=send,
        payload={
            "markdown": {
                "content": f"候选：\n{cover} 695：TRUST\n{cover} 11726：Trust"
            },
            "msg_type": 2,
            "msg_id": "source-message-1",
        },
        plain_text="候选",
    )

    assert result == {"ok": True}
    assert len(sent_payloads) == 2
    assert sent_payloads[1]["markdown"]["content"] == "候选：\n695：TRUST\n11726：Trust"
    assert sent_payloads[1]["msg_id"] == "source-message-1"


@pytest.mark.asyncio
async def test_qq_content_violation_after_active_send_retries_without_images() -> None:
    event = _make_group_event()
    sent_payloads = []

    async def send(payload):
        sent_payloads.append(payload)
        if "msg_id" in payload:
            raise botpy.errors.ServerError("invalid msg_id")
        if "](" in payload["markdown"]["content"]:
            raise botpy.errors.ServerError("消息内容违规")
        return {"ok": True}

    result = await event._send_with_markdown_fallback(
        send_func=send,
        payload={
            "markdown": {"content": "候选：\n![图](https://example.com/a.png) 695"},
            "msg_type": 2,
            "msg_id": "expired-message",
        },
        plain_text="候选",
    )

    assert result == {"ok": True}
    assert len(sent_payloads) == 3
    assert sent_payloads[2]["markdown"]["content"] == "候选：\n695"


@pytest.mark.asyncio
async def test_qq_c2c_content_violation_is_not_retried() -> None:
    event = _make_group_event()
    request = AsyncMock(side_effect=botpy.errors.ServerError("消息内容违规"))
    cast(Any, event.bot.api)._http = SimpleNamespace(request=request)

    with pytest.raises(botpy.errors.ServerError):
        await event.post_c2c_message(
            openid="user-1", msg_type=2, markdown={"content": "x"}
        )

    assert request.await_count == 1


def test_qq_interaction_is_normalized_to_portable_component() -> None:
    abm = _parse(_make_interaction())

    assert abm.type == MessageType.GROUP_MESSAGE
    assert abm.session_id == "group-1"
    assert abm.sender.user_id == "member-1"
    assert len(abm.message) == 1
    component = abm.message[0]
    assert isinstance(component, ButtonInteraction)
    assert component.action_id == "approve"
    assert component.data == {"request_id": "req-1"}
    assert component.interaction_id == "interaction-1"
    assert component.source_message_id == "source-message-1"


def test_qq_native_button_click_carries_no_portable_component() -> None:
    abm = _parse(
        _make_interaction(button_id="template-button", button_data="native-data")
    )

    assert abm.message == []
    event = QQOfficialMessageEvent(
        message_str="",
        message_obj=abm,
        platform_meta=PlatformMetadata(
            name="qq_official", description="test", id="test"
        ),
        session_id=abm.session_id,
        bot=_fake_bot(),
    )
    assert event.get_button_interaction() is None
    assert event.get_interaction_button_id() == "template-button"
    assert event.get_interaction_button_data() == "native-data"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_class",
    [QQOfficialBotClient, QQOfficialWebhookBotClient],
)
async def test_qq_clients_dispatch_button_clicks(client_class) -> None:
    client = client_class(
        intents=botpy.Intents(interaction=True),
        bot_log=False,
    )
    try:
        client.api.on_interaction_result = AsyncMock()
        client.api._http.request = AsyncMock(return_value={})
        platform = SimpleNamespace(
            remember_session_scene=Mock(),
            create_event=Mock(
                side_effect=lambda message: QQOfficialMessageEvent(
                    message_str="",
                    message_obj=message,
                    platform_meta=PlatformMetadata(
                        name="qq_official", description="test", id="test"
                    ),
                    session_id=message.session_id,
                    bot=client,
                )
            ),
            commit_event=Mock(),
        )
        client.set_platform(platform)

        await client.on_interaction_create(_make_interaction())

        platform.remember_session_scene.assert_called_once_with("group-1", "group")
        event = platform.commit_event.call_args.args[0]
        assert isinstance(event.message_obj.message[0], ButtonInteraction)
        if client_class is QQOfficialBotClient:
            # 插件没有主动 ack 时，0.5 秒后兜底上报成功
            await asyncio.sleep(0.7)
            client.api.on_interaction_result.assert_awaited_once_with(
                "interaction-1", 0
            )
        else:
            # webhook 的 ack 走 HTTP 响应体，由 server 侧取走等待中的事件
            assert (
                QQOfficialWebhookBotClient.pending_interactions.pop("interaction-1")
                is event
            )
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_class",
    [QQOfficialBotClient, QQOfficialWebhookBotClient],
)
@pytest.mark.parametrize(
    ("button_data", "uses_thread"),
    [("native-data", False), (None, True)],
)
async def test_qq_only_portable_clicks_leave_the_event_loop(
    client_class, button_data, uses_thread, monkeypatch
) -> None:
    to_thread = Mock(wraps=asyncio.to_thread)
    monkeypatch.setattr(asyncio, "to_thread", to_thread)
    client = client_class(intents=botpy.Intents(interaction=True), bot_log=False)
    try:
        client.set_platform(SimpleNamespace(remember_session_scene=Mock()))
        monkeypatch.setattr(client, "_commit", Mock(return_value=Mock()))
        monkeypatch.setattr(
            "astrbot.core.platform.sources.qqofficial.qqofficial_platform_adapter.resolve_group",
            AsyncMock(return_value=None),
        )
        monkeypatch.setattr(
            "astrbot.core.platform.sources.qqofficial_webhook.qo_webhook_adapter.resolve_group",
            AsyncMock(return_value=None),
        )

        await client.on_interaction_create(_make_interaction(button_data=button_data))

        client._commit.assert_called_once()
        assert to_thread.called is uses_thread
    finally:
        QQOfficialWebhookBotClient.pending_interactions.clear()
        await client.close()
