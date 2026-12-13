"""Decode a few low-resolution stills from bounded in-memory video bytes."""

import asyncio
import os
import shutil
import signal

from soulbot.services.media_service import MediaError, inspect_image

MAX_VIDEO_BYTES = 32 * 1024 * 1024
MAX_CONTACT_SHEET_BYTES = 8 * 1024 * 1024


async def stop_process_tree(process):
    """Reap the worker and any decoder children, including after cancellation."""
    if os.name == "nt":
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(process.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            await asyncio.wait_for(killer.wait(), 5)
        except TimeoutError:
            killer.kill()
            await killer.wait()
            if process.returncode is None:
                process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    await process.wait()


async def _bounded_output(stream):
    output = bytearray()
    while chunk := await stream.read(64 * 1024):
        if len(output) + len(chunk) > MAX_CONTACT_SHEET_BYTES:
            raise MediaError("视频取帧结果超过大小限制")
        output.extend(chunk)
    return bytes(output)


async def contact_sheet(content):
    """Return a JPEG contact sheet sampled from the first 24 seconds."""
    if not content or len(content) > MAX_VIDEO_BYTES:
        raise MediaError("视频为空或超过32MB读取限制")
    executable = shutil.which("ffmpeg")
    if not executable:
        raise MediaError("视频取帧需要安装 FFmpeg；当前没有修改或保存原视频")
    process = await asyncio.create_subprocess_exec(
        executable,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-max_alloc",
        "134217728",
        "-protocol_whitelist",
        "pipe,crypto,data",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-i",
        "pipe:0",
        "-t",
        "24",
        "-vf",
        (
            "fps=1/8:start_time=0:round=up,"
            "scale=480:480:force_original_aspect_ratio=decrease:force_divisible_by=2,"
            "pad=480:480:(ow-iw)/2:(oh-ih)/2,tile=3x1"
        ),
        "-frames:v",
        "1",
        "-an",
        "-sn",
        "-dn",
        "-f",
        "image2pipe",
        "-vcodec",
        "mjpeg",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    )

    async def feed():
        try:
            process.stdin.write(content)
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    tasks = [
        asyncio.create_task(feed()),
        asyncio.create_task(_bounded_output(process.stdout)),
    ]
    try:
        async with asyncio.timeout(12):
            _, output = await asyncio.gather(*tasks)
            await process.wait()
    except TimeoutError:
        raise MediaError("视频解码超过12秒，已停止取帧") from None
    finally:
        await stop_process_tree(process)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    if process.returncode or not output:
        raise MediaError("视频格式无法读取或没有可用画面")
    inspect_image(output)
    return output
