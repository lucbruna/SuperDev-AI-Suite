"""Regression tests for RGB24 validation in streamed FFmpeg frames."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from modules.ai_video_studio.media.video import stream_frames_to_video


@pytest.mark.parametrize(
    "bad_frame",
    [
        np.zeros((8, 8), dtype=np.uint8),
        np.zeros((8, 8, 4), dtype=np.uint8),
    ],
)
def test_stream_rejects_non_rgb_frame_after_first_frame(tmp_path, monkeypatch, bad_frame):
    output = tmp_path / "final.mp4"
    output.write_bytes(b"previous-valid-mp4")
    written = []

    class FakeStdin:
        def write(self, data):
            written.append(data)
            return len(data)

        def close(self):
            pass

    class FakeProcess:
        def __init__(self, command, **kwargs):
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

    frames = iter([
        np.zeros((8, 8, 3), dtype=np.uint8),
        bad_frame,
    ])
    with pytest.raises(ValueError, match="RGB dimensions"):
        stream_frames_to_video(frames, output, fps=2, encode_timeout=2)

    assert len(written) == 1
    assert len(written[0]) == 8 * 8 * 3
    assert output.read_bytes() == b"previous-valid-mp4"
    assert list(tmp_path.glob(".*.partial.mp4")) == []
