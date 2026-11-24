"""事件总线, 用于处理事件的分发和处理
事件总线是一个异步队列, 用于接收各种消息事件, 并将其发送到Scheduler调度器进行处理
其中包含了一个无限循环的调度函数, 用于从事件队列中获取新的事件, 并创建一个新的异步任务来执行管道调度器的处理逻辑

class:
    EventBus: 事件总线, 用于处理事件的分发和处理

工作流程:
1. 维护一个异步队列, 来接受各种消息事件
2. 无限循环的调度函数, 从事件队列中获取新的事件, 并创建一个新的异步任务来执行管道调度器的处理逻辑
"""

import asyncio
from asyncio import Queue
from collections.abc import Callable

from astrbot.core import logger
from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
from astrbot.core.config import AstrBotConfig
from astrbot.core.pipeline.scheduler import PipelineScheduler
from astrbot.core.platform.message_type import MessageType
from astrbot.core.sns_recorder import get_sns_writer

from .platform import AstrMessageEvent
from .utils.active_event_registry import active_event_registry

_MISSING_SCHEDULER_TRACE_ERROR = (
    "Message discarded: no pipeline scheduler for the selected profile."
)

UNIQUE_SESSION_ID_BUILDERS: dict[str, Callable[[AstrMessageEvent], str | None]] = {
    "aiocqhttp": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "slack": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "dingtalk": lambda e: e.get_sender_id(),
    "qq_official": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "qq_official_webhook": lambda e: f"{e.get_sender_id()}_{e.get_group_id()}",
    "lark": lambda e: f"{e.get_sender_id()}%{e.get_group_id()}",
    "misskey": lambda e: f"{e.get_session_id()}_{e.get_sender_id()}",
    "matrix": lambda e: f"{e.get_sender_id()}_{e.get_group_id() or e.get_session_id()}",
}


class EventBus:
    """用于处理事件的分发和处理"""

    def __init__(
        self,
        event_queue: Queue,
        pipeline_scheduler_mapping: dict[str, PipelineScheduler],
        astrbot_config_mgr: AstrBotConfigManager,
    ) -> None:
        self.event_queue = event_queue  # 事件队列
        # abconf uuid -> scheduler
        self.pipeline_scheduler_mapping = pipeline_scheduler_mapping
        self.astrbot_config_mgr = astrbot_config_mgr
        # 持有正在执行的 pipeline 任务的强引用, 防止 task 在 pending 状态被 GC 回收
        self._pending_tasks: dict[asyncio.Task, AstrMessageEvent] = {}
        self.stopped_platforms: set[str] = set()

    async def dispatch(self) -> None:
        while True:
            event: AstrMessageEvent = await self.event_queue.get()
            if event.get_platform_id() in self.stopped_platforms:
                event.trace.record("pipeline_end", status="cancelled")
                continue
            original_umo = event.unified_msg_origin
            # The pipeline rewrites the chain in place, so record it before starting it.
            if (sns_writer := get_sns_writer()) is not None:
                sns_writer.record_inbound(event)
            conf_info = self.astrbot_config_mgr.get_conf_info(original_umo)
            conf_id = conf_info["id"]
            scheduler = self.pipeline_scheduler_mapping.get(conf_id)
            if not scheduler:
                logger.error(
                    f"PipelineScheduler not found for id: {conf_id}, event ignored."
                )
                event.trace.record(
                    "pipeline_end", status="error", error=_MISSING_SCHEDULER_TRACE_ERROR
                )
                continue
            self._apply_session_isolation(event, scheduler.ctx.astrbot_config)
            if event.unified_msg_origin != original_umo:
                # Isolation changes the routing key. Match the scheduler to the
                # same final UMO used by providers and other configuration readers.
                conf_info = self.astrbot_config_mgr.get_conf_info(
                    event.unified_msg_origin
                )
                conf_id = conf_info["id"]
                scheduler = self.pipeline_scheduler_mapping.get(conf_id)
                if not scheduler:
                    logger.error(
                        f"PipelineScheduler not found for id: {conf_id}, event ignored."
                    )
                    event.trace.record(
                        "pipeline_end",
                        status="error",
                        error=_MISSING_SCHEDULER_TRACE_ERROR,
                    )
                    continue
            # 指令日志（StarRequestSubStage）显示的配置档名
            event.set_extra("_inbound_log_conf_name", conf_info.get("name") or conf_id)
            task = asyncio.create_task(scheduler.execute(event))
            self._pending_tasks[task] = event
            task.add_done_callback(self._on_task_done)

    async def stop_platform(self, platform_id: str) -> None:
        """Block queued messages and drain an adapter's active executions.

        Args:
            platform_id: Exact adapter instance being deleted.
        """
        self.stopped_platforms.add(platform_id)
        retained = []
        while not self.event_queue.empty():
            event = self.event_queue.get_nowait()
            if event.get_platform_id() == platform_id:
                event.trace.record("pipeline_end", status="cancelled")
            else:
                retained.append(event)
        for event in retained:
            self.event_queue.put_nowait(event)
        tasks = [
            task
            for task, event in self._pending_tasks.items()
            if event.get_platform_id() == platform_id
        ]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await active_event_registry.stop_platform(platform_id)

    def _apply_session_isolation(
        self,
        event: AstrMessageEvent,
        config: AstrBotConfig,
    ) -> None:
        """Finalize the session before pipeline registration and stop lookup.

        Args:
            event: Incoming event whose original UMO was used to select a profile.
            config: Selected profile's configuration controlling session isolation.
        """
        if event.get_extra("_session_resolved") is True:
            return
        event.set_extra("_session_isolated", False)
        platform_settings = config.get("platform_settings", {})
        if platform_settings.get("unique_session", False) and (
            event.message_obj.type == MessageType.GROUP_MESSAGE
        ):
            builder = UNIQUE_SESSION_ID_BUILDERS.get(event.get_platform_name())
            sid = builder(event) if builder else None
            if sid:
                event.session_id = sid
                event.set_extra("_session_isolated", True)

    def _on_task_done(self, task: asyncio.Task) -> None:
        """pipeline 任务结束回调: 移除强引用并暴露未捕获的异常"""
        self._pending_tasks.pop(task, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Pipeline task failed.", exc_info=exc)
