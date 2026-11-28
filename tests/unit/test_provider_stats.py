"""Each chat provider call writes one ProviderStat, attributed to the calling plugin."""

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from astrbot.core.platform.astr_message_event import current_message_event
from astrbot.core.provider import manager as provider_manager
from astrbot.core.provider.entities import LLMResponse, TokenUsage
from astrbot.core.star.star import StarMetadata, star_map


class FakeProvider:
    provider_config = {"id": "provider-1"}

    def get_model(self) -> str:
        return "model-a"

    async def text_chat(self, **kwargs) -> LLMResponse:
        if kwargs.get("fail"):
            raise RuntimeError("boom")
        return LLMResponse("assistant", completion_text="hi", usage=TokenUsage(3, 4, 5))

    async def text_chat_stream(self, **kwargs):
        await asyncio.sleep(0.01)
        yield LLMResponse("assistant", completion_text="h", is_chunk=True)
        yield LLMResponse("assistant", completion_text="hi", usage=TokenUsage(1, 2, 3))


class FakeDB:
    def __init__(self) -> None:
        self.rows = []

    async def insert_provider_stat(self, stat) -> None:
        self.rows.append(stat)


async def _recorded(provider: FakeProvider, db: FakeDB, call):
    provider_manager._record_calls(provider, db)  # type: ignore[arg-type]
    try:
        return await call()
    finally:
        await asyncio.gather(*provider_manager._pending_stat_writes)


@pytest.mark.asyncio
async def test_plugin_call_is_recorded_with_usage_and_session(monkeypatch):
    monkeypatch.setitem(star_map, "data.plugins.demo.main", StarMetadata(name="demo"))
    plugin_module: dict[str, Any] = {"__name__": "data.plugins.demo.agents"}
    exec(
        "async def ask(provider):\n"
        "    return await provider.text_chat(conversation_id='conv-1')\n",
        plugin_module,
    )
    provider, db = FakeProvider(), FakeDB()
    token = current_message_event.set(
        SimpleNamespace(unified_msg_origin="qq:GroupMessage:1")  # type: ignore[arg-type]
    )
    try:
        await _recorded(provider, db, lambda: plugin_module["ask"](provider))
    finally:
        current_message_event.reset(token)

    [stat] = db.rows
    assert stat.plugin_name == "demo"
    assert stat.umo == "qq:GroupMessage:1"
    assert stat.conversation_id == "conv-1"
    assert (stat.provider_id, stat.provider_model) == ("provider-1", "model-a")
    assert (stat.token_input_other, stat.token_input_cached, stat.token_output) == (
        3,
        4,
        5,
    )
    assert stat.status == "completed"


@pytest.mark.asyncio
async def test_stream_call_records_final_usage_and_first_token_latency():
    provider, db = FakeProvider(), FakeDB()

    async def consume():
        return [r async for r in provider.text_chat_stream()]

    await _recorded(provider, db, consume)

    [stat] = db.rows
    assert stat.plugin_name is None
    assert stat.umo == ""
    assert (stat.token_input_other, stat.token_input_cached, stat.token_output) == (
        1,
        2,
        3,
    )
    assert stat.time_to_first_token >= 0.01
    assert stat.status == "completed"


@pytest.mark.asyncio
async def test_failed_call_is_recorded_as_error():
    provider, db = FakeProvider(), FakeDB()

    with pytest.raises(RuntimeError, match="boom"):
        await _recorded(provider, db, lambda: provider.text_chat(fail=True))

    [stat] = db.rows
    assert stat.status == "error"
