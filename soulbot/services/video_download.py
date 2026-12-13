"""Bounded extraction of short public Douyin/Bilibili clips without cookies."""

import asyncio
import importlib.util
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from soulbot.services.media_service import MediaError
from soulbot.services.video_frames import MAX_VIDEO_BYTES, stop_process_tree

DOWNLOAD_TIMEOUT_SECONDS = 50
MAX_CLIP_SECONDS = 24
MAX_TEMP_BYTES = MAX_VIDEO_BYTES * 2


async def _wait_for_download(process, directory):
    """Stop a download when intermediate fragments exceed the scratch allowance."""
    while process.returncode is None:
        size = 0
        for path in directory.rglob("*"):
            try:
                if path.is_file():
                    size += path.stat().st_size
            except FileNotFoundError:
                pass  # yt-dlp may have just renamed a completed fragment.
        if size > MAX_TEMP_BYTES:
            raise MediaError("视频下载临时文件超过64MB，已停止")
        try:
            await asyncio.wait_for(process.wait(), 0.1)
        except TimeoutError:
            continue


def supported_video_url(value):
    if not isinstance(value, str) or len(value) > 2048:
        return False
    try:
        url = urlsplit(value)
        host = (url.hostname or "").lower().rstrip(".")
        return (
            url.scheme == "https"
            and not url.username
            and not url.password
            and not url.fragment
            and url.port in {None, 443}
            and (
                host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
                and re.fullmatch(r"/video/(?:BV[0-9A-Za-z]+|av[0-9]+)/?", url.path)
                or host in {"douyin.com", "www.douyin.com", "m.douyin.com"}
                and re.fullmatch(r"/video/[0-9]+/?", url.path)
            )
        )
    except ValueError:
        return False


async def download_public_clip(value):
    """Download at most the first 24 seconds of one public, unlisted clip."""
    if not supported_video_url(value):
        raise MediaError("只接受抖音或哔哩哔哩的 HTTPS 公开视频链接")
    if not shutil.which("ffmpeg"):
        raise MediaError("读取在线视频需要本机 FFmpeg；当前没有下载视频")
    if not importlib.util.find_spec("yt_dlp"):
        raise MediaError("当前环境未安装 yt-dlp；没有读取或下载视频")
    with tempfile.TemporaryDirectory(prefix="soulbot-video-") as temporary:
        output_template = str(Path(temporary) / "clip.%(ext)s")
        command = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-config",
            "--use-extractors",
            "BiliBili,Douyin",
            "--no-playlist",
            "--no-cache-dir",
            "--no-cookies-from-browser",
            "--no-progress",
            "--no-warnings",
            "--quiet",
            "--socket-timeout",
            "8",
            "--retries",
            "1",
            "--fragment-retries",
            "1",
            "--max-filesize",
            str(MAX_VIDEO_BYTES),
            "--download-sections",
            f"*0-{MAX_CLIP_SECONDS}",
            "--force-keyframes-at-cuts",
            "--downloader-args",
            f"ffmpeg:-fs {MAX_VIDEO_BYTES} -threads 1",
            "--format",
            "best[height<=720][ext=mp4]/best[height<=720]/best[ext=mp4]/best",
            "--output",
            output_template,
            value,
        ]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=os.name != "nt",
            )
            async with asyncio.timeout(DOWNLOAD_TIMEOUT_SECONDS):
                await _wait_for_download(process, Path(temporary))
        except TimeoutError:
            raise MediaError("视频提取超过50秒，已停止") from None
        finally:
            if "process" in locals():
                await stop_process_tree(process)
        if process.returncode:
            raise MediaError(
                "公开视频当前无法读取（可能要求登录、已失效或平台拒绝访问）；未使用 Cookie"
            )
        files = [
            path for path in Path(temporary).iterdir() if path.is_file() and not path.is_symlink()
        ]
        if len(files) != 1 or files[0].stat().st_size > MAX_VIDEO_BYTES:
            raise MediaError("视频片段超过32MB或格式无法确认")
        return files[0].read_bytes()
