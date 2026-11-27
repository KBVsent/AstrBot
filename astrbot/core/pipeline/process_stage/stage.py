from collections.abc import AsyncGenerator
from contextlib import aclosing

from astrbot.core import logger
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.provider.entities import ProviderRequest
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.handler_dispatch import (
    HandlerVerdict,
    check_handler,
    message_handlers,
    parent_groups,
)
from astrbot.core.star.star_handler import (
    EventType,
    StarHandlerMetadata,
    star_handlers_registry,
)
from astrbot.core.utils.session_waiter import FILTERS, USER_SESSIONS, SessionWaiter

from ..context import PipelineContext, call_event_hook
from ..stage import Stage, register_stage
from .method.agent_request import AgentRequestSubStage
from .method.star_request import StarRequestSubStage


@register_stage
class ProcessStage(Stage):
    async def initialize(self, ctx: PipelineContext) -> None:
        self.ctx = ctx
        self.plugin_manager = ctx.plugin_manager

        # initialize agent sub stage
        self.agent_sub_stage = AgentRequestSubStage()
        await self.agent_sub_stage.initialize(ctx)

        # initialize star request sub stage
        self.star_request_sub_stage = StarRequestSubStage()
        await self.star_request_sub_stage.initialize(ctx)

    async def process(
        self,
        event: AstrMessageEvent,
    ) -> None | AsyncGenerator[None, None]:
        """处理事件"""
        # Dispatch after access/safety checks and preprocessing, before plugins.
        for session_filter in tuple(FILTERS):
            session_id = session_filter.filter(event)
            session = USER_SESSIONS.get(session_id)
            if session and not session.session_controller.future.done():
                await SessionWaiter.trigger(session_id, event)
                event.stop_event()
                return

        activated_handlers: list[StarHandlerMetadata] = event.get_extra(
            "activated_handlers",
        )
        # 有插件 Handler 被激活
        # The forwarding generators are closed explicitly so closing this stage
        # reaches the agent's aclosing() and its cleanup runs before aclose() returns.
        if activated_handlers:
            async with aclosing(self._run_star_handlers(event)) as steps:
                async for _ in steps:
                    yield

        if self._is_command_miss(event):
            await call_event_hook(
                event,
                EventType.OnCommandMissEvent,
                until=lambda: event._redispatch is not None or event._has_send_oper,
            )
        # The only place a redispatch runs, whether a handler or the miss hook asked for it.
        async with aclosing(self._run_redispatch(event)) as steps:
            async for _ in steps:
                yield

        # 调用 LLM 相关请求
        if not self.ctx.astrbot_config["provider_settings"].get("enable", True):
            return

        if (
            not event._has_send_oper
            and event.is_at_or_wake_command
            and not event.call_llm
        ):
            # 是否有过发送操作 and 是否是被 @ 或者通过唤醒前缀
            if (
                event.get_result() and not event.is_stopped()
            ) or not event.get_result():
                async with aclosing(self.agent_sub_stage.process(event)) as responses:
                    async for _ in responses:
                        yield

    async def _run_star_handlers(
        self,
        event: AstrMessageEvent,
    ) -> AsyncGenerator[None, None]:
        """Run the handlers stored in the event's activated_handlers extra."""
        async for resp in self.star_request_sub_stage.process(event):
            # 生成器返回值处理
            if isinstance(resp, ProviderRequest):
                # Handler 的 LLM 请求
                event.set_extra("provider_request", resp)
                _t = False
                async with aclosing(self.agent_sub_stage.process(event)) as responses:
                    async for _ in responses:
                        _t = True
                        yield
                if not _t:
                    yield
            else:
                yield

    @staticmethod
    def _is_command_miss(event: AstrMessageEvent) -> bool:
        """Input addressed to the bot that no command or regex handler took or redispatched."""
        return (
            event.is_at_or_wake_command
            and not event.get_extra("command_matched", False)
            and not event._has_send_oper
            and not event.is_stopped()
            and not event.is_callback_event()
            and not isinstance(event, AgentWakeupEvent)
            and event._redispatch is None
        )

    async def _run_redispatch(
        self,
        event: AstrMessageEvent,
    ) -> AsyncGenerator[None, None]:
        """Run the command requested via event.redispatch(), checked like typed input."""
        request, event._redispatch = event._redispatch, None
        if request is None or event.is_stopped():
            return
        event._redispatched = True
        handler = star_handlers_registry.get_handler_by_full_name(
            request.handler_full_name
        )
        config = self.ctx.plugin_manager.context.get_config(
            umo=event.unified_msg_origin
        )
        handlers = message_handlers(
            event,
            config,
            self.ctx.astrbot_config.get("disable_builtin_commands", False),
        )
        if handler is None or handler not in handlers:
            logger.info(
                f"Redispatch from {request.source} skipped: "
                f"{request.handler_full_name} is not available in this session."
            )
            event.trace.record(
                "redispatch",
                source=request.source,
                handler_full_name=request.handler_full_name,
                status="unavailable",
            )
            return

        # event.redispatch() only accepts handlers that carry a CommandFilter.
        command_filter = next(
            f for f in handler.event_filters if isinstance(f, CommandFilter)
        )
        original = (event.message_str, event.is_at_or_wake_command)
        event.message_str = " ".join(
            [command_filter.get_complete_command_names()[0], *request.args]
        ).strip()
        event.is_at_or_wake_command = True
        no_permission_reply = self.ctx.astrbot_config["platform_settings"].get(
            "no_permission_reply", True
        )
        # A group that does not match leaves its sub-command runnable, as with typed input.
        verdict, params = HandlerVerdict.UNMATCHED, None
        for checked in (*parent_groups(handler, handlers), handler):
            verdict, params = await check_handler(
                event, checked, config, no_permission_reply
            )
            if event.is_stopped():
                break
        event.trace.record(
            "redispatch",
            source=request.source,
            handler_full_name=request.handler_full_name,
            status=verdict.name.lower(),
        )
        if verdict is HandlerVerdict.UNMATCHED:
            # The default LLM reply after a miss must see what the user wrote.
            event.message_str, event.is_at_or_wake_command = original
        if verdict is not HandlerVerdict.PASSED:
            return
        event.set_extra("activated_handlers", [handler])
        event.set_extra(
            "handlers_parsed_params",
            {handler.handler_full_name: params} if params is not None else {},
        )
        event.set_extra("redispatch_source", request.source)
        async with aclosing(self._run_star_handlers(event)) as steps:
            async for _ in steps:
                yield
