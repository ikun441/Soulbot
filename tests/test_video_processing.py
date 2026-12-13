import asyncio
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from soulbot.services import video_download, video_frames
from soulbot.services.media_service import MediaError, inspect_image


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/video.mp4",
        "http://www.bilibili.com/video/BV123",
        "https://www.bilibili.com.evil.invalid/video/BV123",
        "https://www.bilibili.com@127.0.0.1/video",
        "https://www.douyin.com:8443/video/123",
        "https://www.douyin.com/video/123#fragment",
        None,
    ],
)
def test_public_video_source_rejects_non_platform_addresses(url):
    assert not video_download.supported_video_url(url)
    with pytest.raises(MediaError):
        asyncio.run(video_download.download_public_clip(url))


def test_download_checks_intermediate_scratch_size(tmp_path, monkeypatch):
    (tmp_path / "clip.part").write_bytes(b"0123456789")
    monkeypatch.setattr(video_download, "MAX_TEMP_BYTES", 8)
    with pytest.raises(MediaError, match="临时文件"):
        asyncio.run(video_download._wait_for_download(SimpleNamespace(returncode=None), tmp_path))


def test_frame_output_is_rejected_while_reading(monkeypatch):
    monkeypatch.setattr(video_frames, "MAX_CONTACT_SHEET_BYTES", 4)

    async def check():
        stream = asyncio.StreamReader()
        stream.feed_data(b"12345")
        with pytest.raises(MediaError, match="大小限制"):
            await video_frames._bounded_output(stream)

    asyncio.run(check())


def test_cancelled_decoder_reaps_its_process(monkeypatch):
    class Input:
        def write(self, content):
            pass

        async def drain(self):
            pass

        def close(self):
            pass

    async def check():
        started = asyncio.Event()
        process = SimpleNamespace(stdin=Input(), stdout=asyncio.StreamReader())
        stopped = []

        async def spawn(*args, **kwargs):
            assert kwargs["start_new_session"] == (video_frames.os.name != "nt")
            started.set()
            return process

        async def stop(current):
            stopped.append(current)

        monkeypatch.setattr(video_frames.shutil, "which", lambda name: name)
        monkeypatch.setattr(video_frames.asyncio, "create_subprocess_exec", spawn)
        monkeypatch.setattr(video_frames, "stop_process_tree", stop)
        task = asyncio.create_task(video_frames.contact_sheet(b"video"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped == [process]

    asyncio.run(check())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is not installed")
@pytest.mark.parametrize("seconds", [1, 10, 26])
def test_actual_short_and_long_videos_produce_bounded_contact_sheets(seconds):
    video = subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:r=10",
            "-t",
            str(seconds),
            "-c:v",
            "mpeg4",
            "-movflags",
            "frag_keyframe+empty_moov",
            "-f",
            "mp4",
            "pipe:1",
        ],
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    output = asyncio.run(video_frames.contact_sheet(video))
    assert inspect_image(output)[2:] == (1440, 480)
    assert len(output) <= video_frames.MAX_CONTACT_SHEET_BYTES
