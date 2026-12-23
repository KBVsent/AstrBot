"""Recalling messages from QQ button interactions."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from botpy.interaction import Interaction

from astrbot.core.platform.sources.qqofficial.qqofficial_message_event import (
    QQOfficialMessageEvent,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "path"),
    [
        ({"chat_type": 1, "group_openid": "g1"}, "/v2/groups/g1/messages/m1"),
        ({"chat_type": 2, "user_openid": "u1"}, "/v2/users/u1/messages/m1"),
    ],
)
async def test_recall_from_interaction(payload, path):
    request = AsyncMock()
    event: Any = object.__new__(QQOfficialMessageEvent)
    event.bot = SimpleNamespace(
        api=SimpleNamespace(_http=SimpleNamespace(request=request))
    )
    api: Any = None
    data: Any = {**payload, "data": {"resolved": {}}}
    interaction = Interaction(api, "ev", data)
    event.message_obj = SimpleNamespace(raw_message=interaction)
    event.last_sent_message_id = "newest"

    assert await event.recall(message_id="m1")

    ((route,), _) = request.await_args_list[0]
    assert route.method == "DELETE"
    assert route.url.endswith(path)
