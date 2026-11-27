"""Handler checks, the command-miss hook, redispatch and the per-event command list."""

import copy
import functools
from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import Plain
from astrbot.core.pipeline.context import PipelineContext
from astrbot.core.pipeline.process_stage.method.star_request import (
    StarRequestSubStage,
)
from astrbot.core.pipeline.process_stage.stage import ProcessStage
from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.command_management import (
    CommandParam,
    _set_filter_fragment,
    list_commands_for,
)
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.event_message_type import (
    EventMessageType,
    EventMessageTypeFilter,
)
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.register.star_handler import register_command
from astrbot.core.star.star import star_map
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    star_handlers_registry,
)

MODULE = "test_plugin.main"


@pytest.fixture
def registry(monkeypatch):
    """Isolate the handler registry and register one activated plugin."""
    monkeypatch.setattr(star_handlers_registry, "_handlers", [])
    monkeypatch.setattr(star_handlers_registry, "star_handlers_map", {})
    monkeypatch.setitem(
        star_map,
        MODULE,
        SimpleNamespace(
            name="test_plugin", display_name=None, reserved=False, activated=True
        ),
    )
    return star_handlers_registry


@pytest.fixture
def config():
    conf = copy.deepcopy(DEFAULT_CONFIG)
    conf.update(admins_id=[], wake_prefix=["/"], plugin_set=["*"])
    return conf


def make_context(config) -> PipelineContext:
    return cast(
        PipelineContext,
        SimpleNamespace(
            astrbot_config=config,
            astrbot_config_id="test",
            db_helper=None,
            plugin_manager=SimpleNamespace(
                context=SimpleNamespace(get_config=lambda **_: config)
            ),
        ),
    )


def make_event(text: str, *, private: bool = False) -> AstrMessageEvent:
    message = AstrBotMessage()
    message.type = MessageType.FRIEND_MESSAGE if private else MessageType.GROUP_MESSAGE
    message.self_id = "bot"
    message.sender = MessageMember(user_id="user", nickname="User")
    message.message = [Plain(text)]
    event = AstrMessageEvent(
        text,
        message,
        PlatformMetadata(id="test", name="test", description="Test"),
        "session",
    )
    event.send = AsyncMock()
    return event


def add_handler(registry, func, *filters, event_type=EventType.AdapterMessageEvent):
    md = StarHandlerMetadata(
        event_type=event_type,
        handler_full_name=f"{MODULE}_{func.__name__}",
        handler_name=func.__name__,
        handler_module_path=MODULE,
        handler=func,
        event_filters=[],
    )
    for event_filter in filters:
        if isinstance(event_filter, CommandFilter):
            event_filter.init_handler_md(md)
        md.event_filters.append(event_filter)
    # Commands register the unbound method; loading binds the plugin instance.
    md.handler = functools.partial(func, None)
    registry.append(md)
    return md


async def cmd_echo(self, event, word: str = ""):
    event.set_extra("echo_ran", word)
    yield


async def cmd_admin(self, event):
    event.set_extra("admin_ran", True)
    yield


async def listen_all(self, event):
    event.set_extra("listener_ran", True)
    yield


async def wake(config, event):
    stage = WakingCheckStage()
    await stage.initialize(make_context(config))
    await stage.process(event)


# Waking stage behavior that the handler-check extraction must keep.


@pytest.mark.asyncio
async def test_command_activates_with_parsed_params(registry, config):
    echo = add_handler(registry, cmd_echo, CommandFilter("echo"))
    event = make_event("/echo hi")
    await wake(config, event)
    assert event.get_extra("activated_handlers") == [echo]
    assert event.get_extra("handlers_parsed_params") == {
        echo.handler_full_name: {"word": "hi"}
    }
    assert "parsed_params" not in event.get_extra()


@pytest.mark.asyncio
async def test_permission_denied_replies_and_stops(registry, config):
    add_handler(
        registry,
        cmd_admin,
        PermissionTypeFilter(PermissionType.ADMIN),
        CommandFilter("adm"),
    )
    event = make_event("/adm")
    await wake(config, event)
    cast(AsyncMock, event.send).assert_awaited_once()
    assert event.is_stopped()
    assert event.get_extra("activated_handlers") is None


@pytest.mark.asyncio
async def test_permission_without_raise_error_skips_silently(registry, config):
    add_handler(
        registry,
        cmd_admin,
        PermissionTypeFilter(PermissionType.ADMIN, raise_error=False),
        CommandFilter("adm"),
    )
    event = make_event("/adm")
    await wake(config, event)
    cast(AsyncMock, event.send).assert_not_awaited()
    assert not event.is_stopped()
    assert event.get_extra("activated_handlers") == []


@pytest.mark.asyncio
async def test_filter_error_replies_stops_and_keeps_scanning(registry, config):
    add_handler(registry, cmd_echo, CommandFilter("echo"))
    listener = add_handler(
        registry, listen_all, EventMessageTypeFilter(EventMessageType.ALL)
    )

    # A required int parameter makes the command filter raise on a non-number.
    async def cmd_num(self, event, n: int):
        yield

    add_handler(registry, cmd_num, CommandFilter("echo"))
    event = make_event("/echo x")
    await wake(config, event)
    cast(AsyncMock, event.send).assert_awaited_once()
    assert event.is_stopped()
    assert listener in event.get_extra("activated_handlers")


@pytest.mark.asyncio
async def test_disabled_plugin_is_skipped(registry, config):
    add_handler(registry, cmd_echo, CommandFilter("echo"))
    config["disabled_plugins"] = ["test_plugin"]
    event = make_event("/echo hi")
    await wake(config, event)
    assert event.get_extra("activated_handlers") == []


# Command-miss hook and redispatch.


async def run_pipeline(config, event):
    """Run the waking and process stages the way the scheduler drives them."""
    await wake(config, event)
    if event.is_stopped():
        return
    context = make_context(config)
    process = ProcessStage()
    process.ctx = context
    process.star_request_sub_stage = StarRequestSubStage()
    await process.star_request_sub_stage.initialize(context)

    async def agent(current):
        current.set_extra("agent_called", True)
        yield

    process.agent_sub_stage = cast(Any, SimpleNamespace(process=agent))
    async for _ in cast(AsyncGenerator[None, None], process.process(event)):
        if event.is_stopped():
            break


def add_miss_hook(registry, func):
    return add_handler(registry, func, event_type=EventType.OnCommandMissEvent)


@pytest.mark.asyncio
async def test_miss_hook_fires_when_only_a_listener_matched(registry, config):
    add_handler(registry, cmd_echo, CommandFilter("echo"))
    add_handler(registry, listen_all, EventMessageTypeFilter(EventMessageType.ALL))
    seen = []

    async def on_miss(self, event):
        seen.append(event.message_str)

    add_miss_hook(registry, on_miss)
    event = make_event("/play something")
    await run_pipeline(config, event)
    assert event.get_extra("listener_ran")
    assert seen == ["play something"]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/echo hi", "not addressed"])
async def test_miss_hook_skips_matched_or_unaddressed_input(registry, config, text):
    add_handler(registry, cmd_echo, CommandFilter("echo"))
    add_handler(registry, listen_all, EventMessageTypeFilter(EventMessageType.ALL))
    on_miss = AsyncMock()

    async def hook(self, event):
        await on_miss(event)

    add_miss_hook(registry, hook)
    event = make_event(text)
    await run_pipeline(config, event)
    on_miss.assert_not_awaited()


@pytest.mark.asyncio
async def test_redispatch_runs_command_under_its_current_name(registry, config):
    echo = add_handler(registry, cmd_echo, CommandFilter("echo"))
    _set_filter_fragment(cast(CommandFilter, echo.event_filters[0]), "say")

    async def on_miss(self, event):
        event.redispatch(echo.handler_full_name, ["hi"], source="intent")

    add_miss_hook(registry, on_miss)
    event = make_event("/please repeat hi")
    await run_pipeline(config, event)
    assert event.get_extra("echo_ran") == "hi"
    assert event.message_str == "say hi"


@pytest.mark.asyncio
async def test_redispatch_rechecks_permission(registry, config):
    admin = add_handler(
        registry,
        cmd_admin,
        PermissionTypeFilter(PermissionType.ADMIN),
        CommandFilter("adm"),
    )

    async def on_miss(self, event):
        event.redispatch(admin.handler_full_name, source="intent")

    add_miss_hook(registry, on_miss)
    event = make_event("/do admin things")
    await run_pipeline(config, event)
    assert event.get_extra("admin_ran") is None
    cast(AsyncMock, event.send).assert_awaited_once()
    assert event.is_stopped()


@pytest.mark.asyncio
async def test_one_redispatch_per_event(registry, config):
    echo = add_handler(registry, cmd_echo, CommandFilter("echo"))

    async def cmd_again(self, event):
        event.set_extra("again_ran", True)
        event.redispatch(echo.handler_full_name, ["loop"], source="again")
        yield

    again = add_handler(registry, cmd_again, CommandFilter("again"))
    later_hook = AsyncMock()

    async def on_miss(self, event):
        event.redispatch(again.handler_full_name, source="intent")
        event.redispatch(echo.handler_full_name, ["second"], source="intent")

    async def after(self, event):
        await later_hook(event)

    add_miss_hook(registry, on_miss)
    add_miss_hook(registry, after)
    event = make_event("/whatever")
    await run_pipeline(config, event)
    assert event.get_extra("again_ran")
    assert event.get_extra("echo_ran") is None
    later_hook.assert_not_awaited()


def test_redispatch_rejects_non_command_handlers(registry):
    listener = add_handler(
        registry, listen_all, EventMessageTypeFilter(EventMessageType.ALL)
    )
    event = make_event("/x")
    with pytest.raises(ValueError):
        event.redispatch(listener.handler_full_name, source="intent")
    with pytest.raises(ValueError):
        event.redispatch("missing_handler", source="intent")


# Per-event command list.


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["member", "admin"])
async def test_list_commands_for_follows_sender_and_session(registry, config, role):
    echo = add_handler(registry, cmd_echo, CommandFilter("echo"))
    admin = add_handler(
        registry,
        cmd_admin,
        PermissionTypeFilter(PermissionType.ADMIN),
        CommandFilter("adm"),
    )
    add_handler(registry, listen_all, EventMessageTypeFilter(EventMessageType.ALL))
    event = make_event("/x")
    event.role = role
    await wake(config, event)

    commands = list_commands_for(event, config, False)
    names = [c.handler_full_name for c in commands]
    expected = [echo.handler_full_name]
    if role == "admin":
        expected.append(admin.handler_full_name)
    assert sorted(names) == sorted(expected)
    echo_desc = next(
        c for c in commands if c.handler_full_name == echo.handler_full_name
    )
    assert echo_desc.params == [CommandParam("word", "str", required=False, default="")]

    config["disabled_plugins"] = ["test_plugin"]
    assert list_commands_for(event, config, False) == []


@pytest.mark.asyncio
async def test_docstring_args_describe_command_params(registry, config):
    async def cmd_find(self, event, title: str = ""):
        """Find a song.

        Args:
            title: Song title or alias.
        """
        yield

    cmd_find.__module__ = MODULE
    register_command("find")(cmd_find)
    md = registry.get_handler_by_full_name(f"{MODULE}_cmd_find")
    assert md is not None
    md.handler = functools.partial(cmd_find, None)
    event = make_event("/x")
    await wake(config, event)

    (find,) = list_commands_for(event, config, False)
    # Menus show the summary only.
    assert find.description == md.desc == "Find a song."
    assert find.params == [
        CommandParam(
            "title",
            "str",
            required=False,
            default="",
            description="Song title or alias.",
        )
    ]


# Command groups, failed redispatch and stage shutdown.


def add_menu_group(registry, *group_filters):
    """Register group "menu" with sub-command "sub"; returns the sub-command handler."""
    group = CommandGroupFilter("menu")

    async def menu(self, event):
        yield

    add_handler(registry, menu, *group_filters, group)
    sub = CommandFilter("sub", parent_command_names=group.get_complete_command_names())
    group.add_sub_command_filter(sub)

    async def menu_sub(self, event):
        event.set_extra("sub_ran", True)
        yield

    return add_handler(registry, menu_sub, sub)


@pytest.mark.asyncio
async def test_redispatch_checks_parent_group_permission(registry, config):
    sub = add_menu_group(registry, PermissionTypeFilter(PermissionType.ADMIN))

    async def on_miss(self, event):
        event.redispatch(sub.handler_full_name, source="intent")

    add_miss_hook(registry, on_miss)
    event = make_event("/open the menu")
    await run_pipeline(config, event)
    assert event.get_extra("sub_ran") is None
    assert event.is_stopped()


@pytest.mark.asyncio
async def test_miss_hook_fires_for_unknown_subcommand(registry, config):
    add_menu_group(registry)
    seen = []

    async def on_miss(self, event):
        seen.append(event.message_str)

    add_miss_hook(registry, on_miss)
    await run_pipeline(config, make_event("/menu missing"))
    assert seen == ["menu missing"]


@pytest.mark.asyncio
async def test_unmatched_redispatch_restores_the_input(registry, config):
    private = add_handler(
        registry,
        cmd_admin,
        EventMessageTypeFilter(EventMessageType.PRIVATE_MESSAGE),
        CommandFilter("private"),
    )

    async def on_miss(self, event):
        event.redispatch(private.handler_full_name, source="intent")

    add_miss_hook(registry, on_miss)
    event = make_event("/ask")
    await run_pipeline(config, event)
    assert event.get_extra("admin_ran") is None
    assert event.get_extra("agent_called")
    assert event.message_str == "ask"


@pytest.mark.asyncio
async def test_list_commands_for_drops_commands_the_chat_cannot_run(registry, config):
    echo = add_handler(registry, cmd_echo, CommandFilter("echo"))
    add_handler(
        registry,
        cmd_admin,
        EventMessageTypeFilter(EventMessageType.PRIVATE_MESSAGE),
        CommandFilter("private"),
    )
    add_menu_group(registry, PermissionTypeFilter(PermissionType.ADMIN))
    event = make_event("/x")
    await wake(config, event)
    names = [c.handler_full_name for c in list_commands_for(event, config, False)]
    assert names == [echo.handler_full_name]


@pytest.mark.asyncio
async def test_closing_the_stage_finishes_a_handler_llm_request(config):
    closed = []

    async def star_request(event):
        yield ProviderRequest()

    async def agent(event):
        try:
            yield
        finally:
            closed.append(True)

    process = ProcessStage()
    process.ctx = make_context(config)
    process.star_request_sub_stage = cast(Any, SimpleNamespace(process=star_request))
    process.agent_sub_stage = cast(Any, SimpleNamespace(process=agent))
    event = make_event("/llm")
    event.set_extra("activated_handlers", [object()])
    steps = cast(AsyncGenerator[None, None], process.process(event))
    await anext(steps)
    await steps.aclose()
    assert closed == [True]


@pytest.mark.asyncio
async def test_list_follows_typed_input_for_a_group_scoped_to_another_chat(
    registry, config
):
    sub = add_menu_group(
        registry, EventMessageTypeFilter(EventMessageType.PRIVATE_MESSAGE)
    )
    typed = make_event("/menu sub")
    await run_pipeline(config, typed)
    assert typed.get_extra("sub_ran")

    event = make_event("/x")
    await wake(config, event)
    names = [c.handler_full_name for c in list_commands_for(event, config, False)]
    assert sub.handler_full_name in names
