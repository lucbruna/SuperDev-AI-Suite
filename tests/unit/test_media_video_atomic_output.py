"""Regression tests for atomic streaming MP4 output."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from modules.ai_video_studio.media.video import stream_frames_to_video


def test_stream_encode_failure_keeps_previous_output_and_removes_partial(tmp_path, monkeypatch):
    output = tmp_path / "final.mp4"
    output.write_bytes(b"previous-valid-mp4")
    captured = {}

    class FakeStdin:
        def write(self, data):
            return len(data)

        def close(self):
            pass

    class FakeProcess:
        def __init__(self, command, **kwargs):
            captured.update(kwargs)
            self.stdin = FakeStdin()
            self.returncode = None
            Path(command[-1]).write_bytes(b"partial-mp4")

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = -15

        def kill(self):
            self.returncode = -9

        def wait(self, timeout=None):
            if self.returncode is None:
                self.returncode = 0
            return self.returncode

    monkeypatch.setattr("modules.ai_video_studio.media.video.ffmpeg_available", lambda: True)
    monkeypatch.setattr("modules.ai_video_studio.media.video.subprocess.Popen", FakeProcess)

    def frames():
        yield np.zeros((8, 8, 3), dtype=np.uint8)
        yield np.zeros((4, 4, 3), dtype=np.uint8)

    with pytest.raises(ValueError, match="All frames must share"):
        stream_frames_to_video(frames(), output, fps=2, encode_timeout=2)

    assert captured["stdout"] is __import__("subprocess").DEVNULL
    assert captured["stderr"] is __import__("subprocess").DEVNULL
    assert output.read_bytes() == b"previous-valid-mp4"
    assert list(tmp_path.glob(".*.partial.mp4")) == []


def test_stream_encode_timeout_kills_ffmpeg_and_removes_partial(tmp_path, monkeypatch):
    import subprocess

    output = tmp_path / "timeout.mp4"
    output.write_bytes(b"previous-valid-mp4")

    class FakeStdin:
        def write(self, data):
            return len(data)

        def close(self):
            pass

    class FakeProcess:
        def __init__(self, command, **kwargs):
            self.stdin = FakeStdin()
            self.returncode = None
            Path(command[-1]).write_bytes(b"partial-mp4")
            self.wait_calls = 0
            self.killed = False

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.wait_calls += 1
            if self.wait_calls == 1:
                raise subprocess.TimeoutExpired("ffmpeg", timeout)
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9

    process = None

    def make_process(command, **kwargs):
        nonlocal process
        process = FakeProcess(command, **kwargs)
        return process

    monkeypatch.setattr("modules.ai_video_studio.media.video.ffmpeg_available", lambda: True)
    monkeypatch.setattr("modules.ai_video_studio.media.video.subprocess.Popen", make_process)

    frames = (np.zeros((8, 8, 3), dtype=np.uint8) for _ in range(2))
    with pytest.raises(TimeoutError, match="FFmpeg encode timed out"):
        stream_frames_to_video(frames, output, fps=2, encode_timeout=0.01)

    assert process is not None and process.killed
    assert output.read_bytes() == b"previous-valid-mp4"
    assert list(tmp_path.glob(".*.partial.mp4")) == []
