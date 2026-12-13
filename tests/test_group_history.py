import asyncio
from dataclasses import replace

import pytest

from soulbot.core.events import ChatEvent


def event(**changes):
    base = ChatEvent(
        bot_id="34567",
        user_id="23456",
        message_id="1",
        text="",
        group_id="56789",
    )
    return replace(base, **changes)


def test_group_history_calls_napcat_and_sanitizes_result(monkeypatch):
    import nonebot

    from soulbot.adapters.onebot_v11 import NoneBotTransport

    calls = []

    class Bot:
        async def call_api(self, action, **params):
            calls.append((action, params))
            return {
                "data": {
                    "messages": [
                        {
                            "message_id": 8,
                            "user_id": 23456,
                            "time": 1712345678,
                            "sender": {"nickname": "Alice", "card": "private card"},
                            "message": [
                                {"type": "text", "data": {"text": "hello "}},
                                {"type": "image", "data": {"file": "/secret/path.png"}},
                                {"type": "at", "data": {"qq": "34567"}},
                                {"type": "text", "data": {"text": "!"}},
                            ],
                            "raw_message": "must not leak",
                        }
                    ]
                }
            }

    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    result = asyncio.run(NoneBotTransport().group_history(event(), count=1))

    assert calls == [
        (
            "get_group_msg_history",
            {"group_id": 56789, "message_seq": 0, "count": 1},
        )
    ]
    assert result == [
        {
            "message_id": "8",
            "user_id": "23456",
            "time": 1712345678,
            "sender_name": "Alice",
            "text": "hello [图片]@34567!",
        }
    ]


def test_group_history_accepts_standard_messages_and_hides_cq_parameters(monkeypatch):
    import nonebot

    from soulbot.adapters.onebot_v11 import NoneBotTransport

    class Bot:
        async def call_api(self, action, **params):
            return {
                "messages": [
                    {
                        "message": "look [CQ:image,file=file:///secret] [CQ:video,file=/home/secret]",
                        "sender": {"nickname": "A\x00lice"},
                    }
                ]
            }

    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    result = asyncio.run(NoneBotTransport().group_history(event()))
    assert result[0]["text"] == "look [图片] [视频]"
    assert result[0]["sender_name"] == "Alice"
    assert set(result[0]) == {"message_id", "user_id", "time", "sender_name", "text"}


@pytest.mark.parametrize("count", [0, -1, 101, True, 1.5, "5"])
def test_group_history_rejects_invalid_count_before_calling_api(monkeypatch, count):
    import nonebot

    from soulbot.adapters.onebot_v11 import NoneBotTransport

    monkeypatch.setattr(
        nonebot,
        "get_bot",
        lambda bot_id: pytest.fail("invalid count must not access the bot"),
    )
    with pytest.raises(ValueError, match="群历史条数"):
        asyncio.run(NoneBotTransport().group_history(event(), count=count))


@pytest.mark.parametrize(
    "bad_event",
    [
        event(group_id=None),
        event(group_id="../56789"),
        event(bot_id="http://127.0.0.1"),
        None,
    ],
)
def test_group_history_rejects_private_or_invalid_event_before_calling_api(monkeypatch, bad_event):
    import nonebot

    from soulbot.adapters.onebot_v11 import GroupHistoryError, NoneBotTransport

    monkeypatch.setattr(
        nonebot,
        "get_bot",
        lambda bot_id: pytest.fail("invalid event must not access the bot"),
    )
    with pytest.raises(GroupHistoryError, match="有效的 OneBot 群消息事件"):
        asyncio.run(NoneBotTransport().group_history(bad_event))


def test_group_history_timeout_is_reported(monkeypatch):
    import nonebot

    import soulbot.adapters.onebot_v11 as adapter
    from soulbot.adapters.onebot_v11 import GroupHistoryError, NoneBotTransport

    class Bot:
        async def call_api(self, action, **params):
            await asyncio.sleep(1)

    monkeypatch.setattr(adapter, "GROUP_HISTORY_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    with pytest.raises(GroupHistoryError, match="超时"):
        asyncio.run(NoneBotTransport().group_history(event()))


@pytest.mark.parametrize("result", [None, {}, {"messages": "bad"}, {"data": {"messages": None}}])
def test_group_history_rejects_unavailable_or_malformed_api_result(monkeypatch, result):
    import nonebot

    from soulbot.adapters.onebot_v11 import GroupHistoryError, NoneBotTransport

    class Bot:
        async def call_api(self, action, **params):
            if isinstance(result, Exception):
                raise result
            return result

    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    with pytest.raises(GroupHistoryError, match="NapCat 未能读取|不受支持"):
        asyncio.run(NoneBotTransport().group_history(event()))


def test_group_history_api_exception_is_recognizable(monkeypatch):
    import nonebot

    from soulbot.adapters.onebot_v11 import GroupHistoryError, NoneBotTransport

    class Bot:
        async def call_api(self, action, **params):
            raise RuntimeError("unsupported action: get_group_msg_history")

    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    with pytest.raises(GroupHistoryError, match="get_group_msg_history"):
        asyncio.run(NoneBotTransport().group_history(event()))


def test_group_history_bounds_every_field_and_returned_count(monkeypatch):
    import nonebot

    from soulbot.adapters.onebot_v11 import NoneBotTransport

    class Bot:
        async def call_api(self, action, **params):
            return {
                "messages": [
                    {
                        "message_id": "m" * 500,
                        "user_id": "u" * 500,
                        "time": float("nan"),
                        "sender": {"nickname": "n" * 500},
                        "message": [{"type": "text", "data": {"text": "t" * 100_000}}],
                        "file": "/must/not/leak",
                    },
                    {"message": "extra message"},
                ]
            }

    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    result = asyncio.run(NoneBotTransport().group_history(event(), count=1))
    assert len(result) == 1
    assert len(result[0]["message_id"]) == 40
    assert len(result[0]["user_id"]) == 20
    assert len(result[0]["sender_name"]) == 100
    assert len(result[0]["text"]) == 4000
    assert result[0]["time"] is None


def test_group_history_ignores_bad_messages_and_segment_data(monkeypatch):
    import nonebot

    from soulbot.adapters.onebot_v11 import NoneBotTransport

    class Bot:
        async def call_api(self, action, **params):
            return {
                "messages": [
                    None,
                    "bad message",
                    {
                        "message_id": True,
                        "user_id": {},
                        "time": float("inf"),
                        "sender": {"nickname": []},
                        "message": [
                            None,
                            {"type": "text", "data": {"text": {"secret": "value"}}},
                            {"type": "at", "data": {"qq": "/secret/path"}},
                            {"type": ["image"], "data": {"file": "/secret/path"}},
                            {"type": "file", "data": {"file": "/secret/path"}},
                        ],
                    },
                ]
            }

    monkeypatch.setattr(nonebot, "get_bot", lambda bot_id: Bot())
    result = asyncio.run(NoneBotTransport().group_history(event(), count=3))
    assert result == [
        {"message_id": "", "user_id": "", "time": None, "sender_name": "", "text": "@某人[文件]"}
    ]
