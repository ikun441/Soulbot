"""NoneBot2/OneBot V11 transport. Core code never imports framework events."""

import asyncio
import base64
import hashlib
import math
import re
import secrets
from urllib.parse import urlsplit

import nonebot
from nonebot.adapters.onebot.v11 import (
    Adapter,
    Bot,
    GroupMessageEvent,
    MessageEvent,
    MessageSegment,
)

from soulbot.adapters.qzone import probe_qzone
from soulbot.app import create_web_app
from soulbot.core.events import ChatEvent, IncomingImage, IncomingVideo
from soulbot.services.audio_service import MAX_AUDIO_BYTES, AudioPayload
from soulbot.services.media_service import ImagePayload, MediaError

MAX_GROUP_HISTORY_COUNT = 100
GROUP_HISTORY_TIMEOUT_SECONDS = 15
MAX_GROUP_HISTORY_MESSAGE_TEXT = 4000
_QQ_ID_PATTERN = re.compile(r"[1-9][0-9]{4,19}")
_CQ_SEGMENT_PATTERN = re.compile(r"\[CQ:([a-zA-Z0-9_-]+)(?:,[^\]]*)?\]")


class GroupHistoryError(RuntimeError):
    """The OneBot adapter could not return a valid group history page."""


def _history_text(message):
    if isinstance(message, str):
        # Some adapters return CQ-coded strings instead of segment arrays. Keep the
        # visible text while discarding every CQ parameter (including file paths).
        def replace_cq(match):
            kind = match.group(1).lower()
            labels = {"image": "[图片]", "video": "[视频]", "record": "[语音]"}
            return labels.get(kind, "")

        bounded = message[: MAX_GROUP_HISTORY_MESSAGE_TEXT * 4]
        return _CQ_SEGMENT_PATTERN.sub(replace_cq, bounded).replace("\x00", "")[
            :MAX_GROUP_HISTORY_MESSAGE_TEXT
        ]
    if not isinstance(message, list):
        return ""

    parts = []
    remaining = MAX_GROUP_HISTORY_MESSAGE_TEXT
    labels = {
        "image": "[图片]",
        "video": "[视频]",
        "record": "[语音]",
        "file": "[文件]",
        "face": "[表情]",
        "forward": "[合并转发]",
    }
    for segment in message[:100]:
        if not isinstance(segment, dict):
            continue
        kind = segment.get("type")
        data = segment.get("data")
        if kind == "text" and isinstance(data, dict) and isinstance(data.get("text"), str):
            value = data["text"][:remaining]
        elif kind == "at" and isinstance(data, dict):
            target = data.get("qq")
            valid_target = isinstance(target, str) and _QQ_ID_PATTERN.fullmatch(target)
            value = f"@{target}" if target == "all" or valid_target else "@某人"
        else:
            value = labels.get(kind, "") if isinstance(kind, str) else ""
        value = value.replace("\x00", "")
        if value and remaining > 0:
            value = value[:remaining]
            parts.append(value)
            remaining -= len(value)
        if remaining <= 0:
            break
    return "".join(parts)


def _sanitize_history_message(message):
    if not isinstance(message, dict):
        return None
    sender = message.get("sender")
    nickname = sender.get("nickname") if isinstance(sender, dict) else ""
    if not isinstance(nickname, str):
        nickname = ""
    user_id = message.get("user_id")
    message_id = message.get("message_id")
    timestamp = message.get("time")

    def identifier(value, limit):
        if isinstance(value, str):
            return value[:limit]
        if type(value) is int and value.bit_length() <= limit * 4:
            return str(value)[:limit]
        return ""

    valid_timestamp = False
    if type(timestamp) is int:
        valid_timestamp = 0 < timestamp < 1_000_000_000_000
    elif type(timestamp) is float:
        valid_timestamp = math.isfinite(timestamp) and 0 < timestamp < 1_000_000_000_000
    return {
        "message_id": identifier(message_id, 40),
        "user_id": identifier(user_id, 20),
        "time": timestamp if valid_timestamp else None,
        "sender_name": nickname[:100].replace("\x00", ""),
        "text": _history_text(message.get("message")),
    }


def normalize(event: MessageEvent, known_bot_ids=()):
    bot_id, user_id = str(event.self_id), str(event.user_id)
    mentions = [
        str(segment.data.get("qq", ""))
        for segment in event.original_message
        if segment.type == "at"
    ]
    reply = "none"
    recordings = [segment for segment in event.original_message if segment.type == "record"]
    if event.reply and event.reply.sender.user_id is not None:
        reply = "bot" if str(event.reply.sender.user_id) == bot_id else "other"
    return ChatEvent(
        bot_id=bot_id,
        user_id=user_id,
        message_id=str(event.message_id),
        text=event.message.extract_plain_text().strip(),
        group_id=str(event.group_id) if isinstance(event, GroupMessageEvent) else None,
        directed=event.is_tome() or bot_id in mentions,
        reply_target=reply,
        reply_user_id=str(event.reply.sender.user_id)[:20] if reply != "none" else "",
        reply_user_name=(
            str(getattr(event.reply.sender, "card", "") or event.reply.sender.nickname or "")[:100]
            if reply != "none" else ""
        ),
        reply_text=event.reply.message.extract_plain_text().strip()[:1000] if event.reply else "",
        mentions_other=any(value not in {bot_id, "all", ""} for value in mentions),
        mentioned_users=tuple(
            dict.fromkeys(
                value
                for value in mentions
                if value != bot_id and re.fullmatch(r"[1-9][0-9]{4,11}", value)
            )
        )[:7],
        is_bot=user_id in known_bot_ids or bool(getattr(event.sender, "is_bot", False)),
        role=event.sender.role or "member",
        user_name=str(event.sender.nickname or "")[:100],
        group_card=str(getattr(event.sender, "card", "") or "")[:100],
        group_name=str(getattr(event, "group_name", "") or "")[:100],
        images=tuple(
            IncomingImage(
                file_id=str(segment.data.get("file_id") or segment.data.get("file") or "")[:240],
                url=str(segment.data.get("url") or "")[:8193],
            )
            for segment in [part for part in event.original_message if part.type == "image"][:5]
        ),
        videos=tuple(
            IncomingVideo(
                file_id=str(segment.data.get("file_id") or segment.data.get("file") or "")[:240],
                url=str(segment.data.get("url") or "")[:8193],
            )
            for segment in [part for part in event.original_message if part.type == "video"][:1]
        ),
        record_file=str(recordings[0].data.get("file", "")) if len(recordings) == 1 else None,
    )


class NoneBotTransport:
    async def qzone_capability(self, bot_id):
        return await probe_qzone(nonebot.get_bot(bot_id), bot_id)

    async def qzone_publish(self, bot_id, content, ugc_right, connection, guard, images=None):
        bot = nonebot.get_bot(bot_id)
        if bot is not connection or not guard():
            raise ValueError("空间发布连接或审批已失效")
        payloads = images or []
        if len(payloads) > 3 or any(
            not isinstance(item, ImagePayload) or len(item.data) > 4 * 1024 * 1024
            for item in payloads
        ):
            raise ValueError("空间图片数量或大小无效")
        for item in payloads:
            from soulbot.services.media_service import inspect_image

            inspect_image(item.data)
        if bot is not nonebot.get_bot(bot_id) or not guard():
            raise ValueError("空间发布权限或连接已变化")
        return await bot.call_api(
            "send_qzone_msg",
            content=content,
            images=["base64://" + base64.b64encode(item.data).decode() for item in payloads],
            ugc_right=ugc_right,
        )

    async def directory_friends(self, bot_id):
        async with asyncio.timeout(15):
            return await nonebot.get_bot(bot_id).call_api("get_friend_list")

    async def directory_groups(self, bot_id):
        async with asyncio.timeout(15):
            return await nonebot.get_bot(bot_id).call_api("get_group_list")

    async def directory_members(self, bot_id, group_id):
        async with asyncio.timeout(15):
            return await nonebot.get_bot(bot_id).call_api(
                "get_group_member_list", group_id=int(group_id)
            )

    async def group_history(self, event, count=50):
        """Read a bounded, sanitized page of group messages for trusted plugins."""
        if (
            not isinstance(event, ChatEvent)
            or not isinstance(event.group_id, str)
            or not _QQ_ID_PATTERN.fullmatch(event.group_id)
            or not isinstance(event.bot_id, str)
            or not _QQ_ID_PATTERN.fullmatch(event.bot_id)
        ):
            raise GroupHistoryError("群历史读取只允许有效的 OneBot 群消息事件")
        if type(count) is not int or not 1 <= count <= MAX_GROUP_HISTORY_COUNT:
            raise ValueError(f"群历史条数必须是 1 到 {MAX_GROUP_HISTORY_COUNT} 之间的整数")
        try:
            async with asyncio.timeout(GROUP_HISTORY_TIMEOUT_SECONDS):
                result = await nonebot.get_bot(event.bot_id).call_api(
                    "get_group_msg_history",
                    group_id=int(event.group_id),
                    message_seq=0,
                    count=count,
                )
        except TimeoutError:
            raise GroupHistoryError("读取群历史超时") from None
        except Exception:
            raise GroupHistoryError(
                "NapCat 未能读取群历史，请检查 get_group_msg_history 支持情况"
            ) from None

        messages = result.get("messages") if isinstance(result, dict) else result
        if isinstance(result, dict) and messages is None:
            data = result.get("data")
            messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            raise GroupHistoryError("OneBot 返回了不受支持的群历史格式")
        return [
            safe
            for item in messages[:count]
            if (safe := _sanitize_history_message(item)) is not None
        ]

    async def fetch_record(self, event):
        # Current NapCat emits an opaque UUID. Never send arbitrary URLs/paths to it.
        if not event.record_file or not re.fullmatch(
            r"[a-zA-Z0-9_-]{1,180}(?:\.(?:amr|silk|mp3|wav))?", event.record_file
        ):
            raise MediaError("录音标识不是受支持的 NapCat 文件 ID，已拒绝读取路径或网址")
        try:
            async with asyncio.timeout(20):
                result = await nonebot.get_bot(event.bot_id).call_api(
                    "get_record", file_id=event.record_file, out_format="wav"
                )
            content = result.get("base64") if isinstance(result, dict) else None
            if not isinstance(content, str) or len(content) > ((MAX_AUDIO_BYTES + 2) // 3) * 4:
                raise ValueError
            return base64.b64decode(content, validate=True)
        except Exception:
            raise MediaError(
                "NapCat 未返回受支持的录音 Base64；请检查 get_record、FFmpeg 与文件是否仍有效"
            ) from None

    async def fetch_image(self, event, reference):
        from soulbot.services.incoming_images import download_image, file_id, platform_url

        if platform_url(reference.url):
            try:
                return await download_image(reference.url)
            except MediaError:
                pass  # Expired Tencent URL: ask NapCat for a refreshed URL.
        if not file_id(reference.file_id):
            raise MediaError("图片缺少有效的 NapCat 文件 ID，不能读取路径或任意网址")
        try:
            async with asyncio.timeout(10):
                result = await nonebot.get_bot(event.bot_id).call_api(
                    "get_image", file_id=reference.file_id
                )
            url = result.get("url") if isinstance(result, dict) else None
            # Ignore NapCat's local file paths. This also works when NapCat is remote.
            return await download_image(url)
        except MediaError:
            raise
        except Exception:
            raise MediaError("NapCat 未能刷新图片链接，请重新发送图片") from None

    async def fetch_video(self, event, reference, *, max_bytes=32 * 1024 * 1024):
        """Fetch one current-message video through a trusted QQ URL, never a local path."""
        from urllib.parse import urlsplit

        import httpx

        value = reference.url
        if not value and re.fullmatch(r"[a-zA-Z0-9_{}.-]{1,240}", reference.file_id):
            try:
                result = await asyncio.wait_for(
                    nonebot.get_bot(event.bot_id).call_api("get_file", file=reference.file_id),
                    8,
                )
                value = result.get("url", "") if isinstance(result, dict) else ""
            except Exception:
                value = ""
        try:
            parsed = urlsplit(value)
            host = (parsed.hostname or "").lower()
            trusted = (
                parsed.scheme == "https"
                and not parsed.username
                and not parsed.password
                and not parsed.fragment
                and parsed.port in {None, 443}
                and (
                    host == "multimedia.nt.qq.com.cn"
                    or host == "vweixinf.tc.qq.com"
                    or host == "qpic.cn"
                    or host.endswith(".qpic.cn")
                )
            )
        except ValueError:
            trusted = False
        if not trusted:
            raise MediaError("视频来源不是受支持的 QQ HTTPS 媒体链接，已拒绝读取")
        try:
            async with asyncio.timeout(15):
                async with httpx.AsyncClient(
                    timeout=10, follow_redirects=False, trust_env=False
                ) as client:
                    async with client.stream("GET", value) as response:
                        if response.status_code != 200:
                            raise MediaError("QQ 视频链接已过期或下载失败")
                        content = bytearray()
                        async for chunk in response.aiter_bytes():
                            content.extend(chunk)
                            if len(content) > max_bytes:
                                raise MediaError("视频超过32MB读取限制")
            if not content:
                raise MediaError("视频文件为空")
            return bytes(content)
        except (httpx.HTTPError, TimeoutError):
            raise MediaError("QQ 视频下载超时或网络中断") from None

    @staticmethod
    def connected():
        return sorted(nonebot.get_bots())

    async def __call__(self, event, text):
        bot = nonebot.get_bot(event.bot_id)
        message = (
            MessageSegment.record("base64://" + base64.b64encode(text.data).decode())
            if isinstance(text, AudioPayload)
            else MessageSegment.image("base64://" + base64.b64encode(text.data).decode())
            if isinstance(text, ImagePayload)
            else MessageSegment.text(text)
        )
        if event.group_id:
            result = await bot.send_group_msg(group_id=int(event.group_id), message=message)
        else:
            result = await bot.send_private_msg(user_id=int(event.user_id), message=message)
        if not isinstance(result, dict) or "message_id" not in result:
            raise ValueError("OneBot 未返回有效发送回执")

    async def status(self):
        states = []
        for bot_id in self.connected():
            try:
                async with asyncio.timeout(5):
                    status = await nonebot.get_bot(bot_id).get_status()
                online = status.get("online") is True and status.get("good") is True
                states.append({"bot_id": bot_id, "online": online})
            except Exception:
                states.append({"bot_id": bot_id, "online": False})
        ok = bool(states) and all(item["online"] for item in states)
        return {
            "ok": ok,
            "bots": states,
            "message": "NapCat 已实际响应，QQ 在线"
            if ok
            else "适配器已连接，但 QQ 状态未确认；请检查 NapCat 登录",
        }


class OneBotGate:
    def __init__(self, app, services):
        self.app, self.services = app, services

    async def __call__(self, scope, receive, send):
        reverse_path = urlsplit(
            self.services.running_config.qq.receiver_url(self.services.running_config.web)
        ).path
        custom_reverse = scope["type"] == "websocket" and scope.get("path") == reverse_path
        if scope["type"] in {"websocket", "http"} and (
            scope.get("path", "").startswith("/onebot/") or custom_reverse
        ):
            current = getattr(self.services, "config", None)
            tokenless_remote = getattr(
                self.services, "running_token_digest", None
            ) == hashlib.sha256(b"").hexdigest() and (scope.get("client") or ("", 0))[0] not in {
                "127.0.0.1",
                "::1",
            }
            if (
                not self.services.running_config.qq.enabled
                or tokenless_remote
                or (current and not current.current.qq.enabled)
            ):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await send({"type": "http.response.start", "status": 403, "headers": []})
                    await send({"type": "http.response.body", "body": b"QQ adapter disabled"})
                return
            if custom_reverse:
                scope = {**scope, "path": "/onebot/v11/ws", "raw_path": b"/onebot/v11/ws"}
        await self.app(scope, receive, send)


def create_runtime(services):
    settings = services.running_config
    token = services.secrets.get("onebot_access_token")
    if settings.qq.enabled and not token and settings.qq.requires_token(settings.web):
        raise ValueError("非本机 QQ 接入需要 Access Token，请先在 WebUI 中设置")
    urls = (
        [settings.qq.test_url]
        if settings.qq.enabled and settings.qq.connection == "forward"
        else []
    )
    nonebot.init(
        driver="~fastapi+~httpx+~websockets",
        host=settings.web.host,
        port=settings.web.port,
        onebot_access_token=token or (None if settings.qq.enabled else secrets.token_urlsafe(32)),
        onebot_ws_urls=urls,
        log_level="WARNING",
        _env_file=None,
    )
    driver = nonebot.get_driver()
    driver.register_adapter(Adapter)
    services.qq_runtime = True
    transport = NoneBotTransport()
    services.qq_transport = transport
    services.agent.executor.sender = transport
    matcher = nonebot.on_message(priority=50, block=False)
    group_names = {}

    @matcher.handle()
    async def receive_message(bot: Bot, event: MessageEvent):
        try:
            normalized = normalize(event, transport.connected())
            if normalized.group_id and services.agent.decision.access(
                services.config.current, normalized
            ):
                import time
                from dataclasses import replace

                cached = group_names.get(normalized.group_id)
                if cached is None or cached[1] < time.time():
                    try:
                        info = await asyncio.wait_for(
                            bot.get_group_info(group_id=int(normalized.group_id)), 2
                        )
                        name = str(info.get("group_name", ""))[:100]
                        cached = (name, time.time() + 86400)
                    except Exception:
                        cached = ("", time.time() + 60)
                    if len(group_names) >= 500:
                        group_names.clear()
                    group_names[normalized.group_id] = cached
                normalized = replace(normalized, group_name=cached[0])
            if normalized.record_file is not None:
                await services.agent.accept_record(normalized)
            else:
                await services.agent.accept(normalized)
        except Exception:
            # Do not let framework exception logging include private event text.
            await asyncio.to_thread(services.db.audit, "event_failed", "internal")

    web = create_web_app(services.root, services)
    nonebot.get_app().mount("/", web)

    async def shutdown():
        await services.identity_sync.close()
        await services.plugins.close()
        await services.reflection.close()
        await services.emoji.close()
        await services.search.close()
        await services.qzone.close()
        await services.diary.close()
        await services.scheduler.close()
        await services.meme.close()
        await services.agent.close()
        await services.speech.close()
        await services.recognition.close()
        await services.images.close()
        await services.providers.close()

    driver.on_shutdown(shutdown)
    driver.on_startup(services.meme.startup)
    driver.on_startup(services.scheduler.startup)
    driver.on_startup(services.diary.startup)
    driver.on_startup(services.qzone.startup)
    driver.on_startup(services.search.startup)
    driver.on_startup(services.reflection.startup)
    driver.on_startup(services.emoji.startup)
    driver.on_startup(services.plugins.startup)
    driver.on_startup(services.identity_sync.startup)
    import uvicorn

    config = uvicorn.Config(
        OneBotGate(nonebot.get_asgi(), services),
        host=settings.web.host,
        port=settings.web.port,
        log_level="warning",
        access_log=False,
    )
    return uvicorn.Server(config)
