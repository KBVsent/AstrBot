"""Which message handlers an event may reach, and the filter checks a handler must pass.

Typed input, redispatched commands and the per-event command list all go through here,
so a command the user cannot type cannot be reached any other way.
"""

import enum
from typing import Any

from astrbot.core import logger
from astrbot.core.config import AstrBotConfig
from astrbot.core.message.message_event_result import MessageChain, MessageEventResult
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from .filter.command import CommandFilter
from .filter.command_group import CommandGroupFilter
from .filter.event_message_type import EventMessageTypeFilter
from .filter.permission import PermissionTypeFilter
from .filter.platform_adapter_type import PlatformAdapterTypeFilter
from .filter.regex import RegexFilter
from .star import star_map
from .star_handler import EventType, StarHandlerMetadata, star_handlers_registry

BUILTIN_COMMANDS_MODULE = "astrbot.builtin_stars.builtin_commands.main"


class HandlerVerdict(enum.Enum):
    PASSED = enum.auto()
    UNMATCHED = enum.auto()
    DENIED = enum.auto()
    """Permission refused; the sender was told and the event stopped."""
    ERRORED = enum.auto()
    """A filter raised; the error was sent and the event stopped."""


def is_trigger_handler(handler: StarHandlerMetadata) -> bool:
    """Whether the handler is reached by what the user typed (command or regex), not a listener."""
    return any(
        isinstance(f, CommandFilter | RegexFilter) for f in handler.event_filters
    )


def parent_groups(
    handler: StarHandlerMetadata,
    handlers: list[StarHandlerMetadata],
) -> list[StarHandlerMetadata]:
    """Group handlers among handlers whose sub-command tree holds the handler's command.

    Typed sub-commands also pass their groups' filters, so permissions set on a group apply.
    """

    def holds(group: CommandGroupFilter, target: CommandFilter) -> bool:
        return any(
            f is target or (isinstance(f, CommandGroupFilter) and holds(f, target))
            for f in group.sub_command_filters
        )

    command = next(
        (f for f in handler.event_filters if isinstance(f, CommandFilter)), None
    )
    if command is None:
        return []
    return [
        h
        for h in handlers
        if any(
            isinstance(f, CommandGroupFilter) and holds(f, command)
            for f in h.event_filters
        )
    ]


def _verdict(
    event: AstrMessageEvent,
    filters: list,
    effective_config: AstrBotConfig,
) -> HandlerVerdict:
    """Combine filter results (AND) without side effects; a filter may raise."""
    permission_raise_error: bool | None = None
    for event_filter in filters:
        if isinstance(event_filter, PermissionTypeFilter):
            if not event_filter.filter(event, effective_config):
                permission_raise_error = event_filter.raise_error
        elif not event_filter.filter(event, effective_config):
            return HandlerVerdict.UNMATCHED
    if permission_raise_error is None:
        return HandlerVerdict.PASSED
    return HandlerVerdict.DENIED if permission_raise_error else HandlerVerdict.UNMATCHED


def sender_may_run(
    event: AstrMessageEvent,
    handler: StarHandlerMetadata,
    handlers: list[StarHandlerMetadata],
    effective_config: AstrBotConfig,
) -> bool:
    """Whether the command can run for this sender and chat, judged by the filters that do not read the text.

    Groups are judged as typed input judges them: one whose chat type or platform does not
    match is skipped, so only a refused group permission blocks the sub-command.
    """

    def verdict(h: StarHandlerMetadata) -> HandlerVerdict:
        sender_filters = [
            f
            for f in h.event_filters
            if isinstance(
                f,
                PermissionTypeFilter
                | EventMessageTypeFilter
                | PlatformAdapterTypeFilter,
            )
        ]
        return _verdict(event, sender_filters, effective_config)

    return verdict(handler) is HandlerVerdict.PASSED and all(
        verdict(group) is not HandlerVerdict.DENIED
        for group in parent_groups(handler, handlers)
    )


def message_handlers(
    event: AstrMessageEvent,
    effective_config: AstrBotConfig,
    disable_builtin_commands: bool,
) -> list[StarHandlerMetadata]:
    """Message handlers enabled for the event's session, in priority order."""
    disabled_plugins = effective_config.get("disabled_plugins", [])
    handlers = []
    for handler in star_handlers_registry.get_handlers_by_event_type(
        EventType.AdapterMessageEvent,
        plugins_name=event.plugins_name,
    ):
        plugin = star_map.get(handler.handler_module_path)
        if plugin and not plugin.reserved and plugin.name in disabled_plugins:
            continue
        if (
            disable_builtin_commands
            and handler.handler_module_path == BUILTIN_COMMANDS_MODULE
        ):
            continue
        if not handler.event_filters:
            continue
        handlers.append(handler)
    return handlers


async def check_handler(
    event: AstrMessageEvent,
    handler: StarHandlerMetadata,
    effective_config: AstrBotConfig,
    no_permission_reply: bool,
) -> tuple[HandlerVerdict, dict[str, Any] | None]:
    """Run the handler's filters (AND) against the event.

    Returns the verdict and, for a passing command, the parameters its filter parsed.
    """
    try:
        try:
            verdict = _verdict(event, handler.event_filters, effective_config)
        except Exception as e:
            await event.send(
                MessageEventResult()
                .message(f"插件 {star_map[handler.handler_module_path].name}: {e}")
                .use_markdown(False),
            )
            event.stop_event()
            return HandlerVerdict.ERRORED, None
        if verdict is HandlerVerdict.UNMATCHED:
            return HandlerVerdict.UNMATCHED, None
        if verdict is HandlerVerdict.DENIED:
            if no_permission_reply:
                await event.send(
                    MessageChain().message(
                        f"您(ID: {event.get_sender_id()})的权限不足以使用此指令。通过 /sid 获取 ID 并请管理员添加。",
                    ),
                )
            logger.info(
                f"User ID {event.get_sender_id()} lacks permission to trigger "
                f"{star_map[handler.handler_module_path].name}.",
            )
            event.stop_event()
            return HandlerVerdict.DENIED, None
        return HandlerVerdict.PASSED, event.get_extra("parsed_params")
    finally:
        event._extras.pop("parsed_params", None)
