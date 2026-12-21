"""Regression tests for atomic FFmpeg audio mux publication."""
from __future__ import annotations

import subprocess
from pathlib import Path

from modules.ai_video_studio.media.audio import mux_audio_into_video


def _inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    video = tmp_path / "silent.mp4"
    audio = tmp_path / "voice.wav"
    output = tmp_path / "voiced.mp4"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    return video, audio, output


def test_mux_timeout_removes_partial_and_preserves_existing_output(tmp_path, monkeypatch):
    video, audio, output = _inputs(tmp_path)
    output.write_bytes(b"previous-valid-output")

    def timeout(command, **kwargs):
        Path(command[-1]).write_bytes(b"partial")
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr("subprocess.run", timeout)

    result = mux_audio_into_video(video, audio, output)

    assert result["muxed"] is False
    assert output.read_bytes() == b"previous-valid-output"
    assert list(tmp_path.glob("*.partial.mp4")) == []
    assert list(tmp_path.glob(".*.partial.mp4")) == []


def test_mux_nonzero_exit_removes_partial_and_preserves_existing_output(tmp_path, monkeypatch):
    video, audio, output = _inputs(tmp_path)
    output.write_bytes(b"previous-valid-output")

    def failed(command, **kwargs):
        Path(command[-1]).write_bytes(b"partial")
        return subprocess.CompletedProcess(command, 1, "", "mux failed")

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr("subprocess.run", failed)

    result = mux_audio_into_video(video, audio, output)

    assert result["muxed"] is False
    assert output.read_bytes() == b"previous-valid-output"
    assert list(tmp_path.glob(".*.partial.mp4")) == []


def test_mux_success_atomically_publishes_output(tmp_path, monkeypatch):
    video, audio, output = _inputs(tmp_path)

    def succeeded(command, **kwargs):
        Path(command[-1]).write_bytes(b"complete-mp4")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr("shutil.which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr("subprocess.run", succeeded)

    result = mux_audio_into_video(video, audio, output)

    assert result["muxed"] is True
    assert output.read_bytes() == b"complete-mp4"
    assert result["bytes"] == len(b"complete-mp4")
    assert list(tmp_path.glob(".*.partial.mp4")) == []
