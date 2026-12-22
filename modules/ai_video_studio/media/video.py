"""Video assembly — turn rendered frames into real video files.

Uses FFmpeg (already installed in the environment) to encode a frame
sequence into MP4/WebM. If FFmpeg is not available, falls back to writing an
animated GIF with Pillow so pipelines never fail.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def _validate_frame_dimensions(frames: list[Any], expected: tuple[int, int] | None = None) -> tuple[int, int]:
    """Validate RGB frame dimensions before either FFmpeg or GIF encoding."""
    dimensions = expected
    for index, frame in enumerate(frames):
        arr = np.asarray(frame)
        if arr.ndim != 3 or arr.shape[2] != 3:
            raise ValueError(f"Frame {index} must have shape (height, width, 3); got {arr.shape}")
        current = arr.shape[:2]
        if dimensions is None:
            dimensions = current
        elif current != dimensions:
            raise ValueError(
                f"All frames must share the same dimensions; got {dimensions} and {current}"
            )
    if dimensions is None:
        raise ValueError("No frames to encode")
    return dimensions


def frames_to_video(
    frames: list[np.ndarray] | list[Any],
    output_path: str | Path,
    *,
    fps: int = 24,
    codec: str = "libx264",
    crf: int = 23,
    preset: str = "medium",
    progress: bool = False,
    require_mp4: bool = False,
) -> dict[str, Any]:
    """Encode a list of numpy frames into a real video file.

    For large frame counts use :func:`stream_frames_to_video`, which keeps
    memory constant instead of holding every frame. Returns
    ``{"output_path", "frames", "fps", "codec", "bytes", "engine"}``.
    """
    if not frames:
        raise ValueError("No frames to encode")
    _validate_frame_dimensions(frames)
    if fps <= 0:
        raise ValueError("fps must be positive")

    out = Path(output_path)
    if require_mp4 and out.suffix.lower() != ".mp4":
        raise ValueError("MP4 output required: output_path must end with .mp4")
    if not ffmpeg_available():
        if require_mp4:
            raise RuntimeError("FFmpeg is required to produce MP4; install FFmpeg or disable require_mp4")
        return _encode_gif(frames, output_path, fps=fps)

    out.parent.mkdir(parents=True, exist_ok=True)

    def _iter() -> Any:
        for frame in frames:
            yield np.asarray(frame, dtype=np.uint8)

    return stream_frames_to_video(
        _iter(), output_path, fps=fps, codec=codec, crf=crf, preset=preset, total_frames=len(frames),
        require_mp4=require_mp4,
    )


def stream_frames_to_video(
    frame_iter: Any,
    output_path: str | Path,
    *,
    fps: int = 24,
    codec: str = "libx264",
    crf: int = 23,
    preset: str = "medium",
    total_frames: int | None = None,
    encode_timeout: float = 1800.0,
    require_mp4: bool = False,
) -> dict[str, Any]:
    """Encode frames from an iterator, streaming raw RGB24 to FFmpeg stdin.

    Memory stays O(1) in the frame count — safe for long videos (e.g. 10
    minutes at 24 fps). Only the first frame is buffered (to learn the
    dimensions); every subsequent frame is written straight to FFmpeg.
    ``total_frames`` is optional and only used to report the count back; when
    omitted the real encoded count is returned. ``encode_timeout`` bounds how
    long FFmpeg may take (default 30 min — long 10-min encodes on CPU need it).
    """
    if fps <= 0:
        raise ValueError("fps must be positive")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    if require_mp4 and out.suffix.lower() != ".mp4":
        raise ValueError("MP4 output required: output_path must end with .mp4")
    if not ffmpeg_available():
        if require_mp4:
            raise RuntimeError("FFmpeg is required to produce MP4; install FFmpeg or disable require_mp4")
        # GIF fallback needs all frames materialized (short videos only).
        buffered = list(frame_iter)
        _validate_frame_dimensions(buffered)
        return _encode_gif(buffered, output_path, fps=fps)

    # Buffer the first frame to learn the dimensions, then stream the rest.
    it = iter(frame_iter)
    try:
        first = np.asarray(next(it), dtype=np.uint8)
    except StopIteration:
        raise ValueError("No frames to encode") from None
    if first.ndim != 3 or first.shape[2] != 3:
        raise ValueError(f"Frame 0 must have shape (height, width, 3); got {first.shape}")
    height, width = first.shape[:2]

    # Encode to a sibling temporary MP4. A failed encode must never replace a
    # previously valid destination or leave a corrupt file under its final name.
    temp_out = out.with_name(f".{out.stem}.{uuid.uuid4().hex}.partial{out.suffix}")
    cmd = [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{width}x{height}",
        "-r", str(fps),
        "-i", "pipe:0",
        "-c:v", codec,
        "-crf", str(crf),
        "-preset", preset,
        "-pix_fmt", "yuv420p",
        str(temp_out),
    ]
    # Do not use PIPE for stderr: an unread stderr pipe can fill while frames
    # are being written, deadlocking the encoder before communicate() starts.
    process = subprocess.Popen(
        cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    encoded = 0
    writer_errors: list[BaseException] = []
    stdin = process.stdin
    if stdin is None:
        process.kill()
        process.wait()
        temp_out.unlink(missing_ok=True)
        raise RuntimeError("FFmpeg stdin pipe could not be opened")

    def _write_frames() -> None:
        nonlocal encoded
        try:
            stdin.write(first.tobytes())
            encoded += 1
            for frame in it:
                arr = np.asarray(frame, dtype=np.uint8)
                if arr.ndim != 3 or arr.shape != (height, width, 3):
                    raise ValueError(
                        "All frames must share RGB dimensions "
                        f"(height, width, 3); expected {(height, width, 3)}, got {arr.shape}"
                    )
                stdin.write(arr.tobytes())
                encoded += 1
        except BaseException as exc:  # propagate iterator and pipe failures to caller
            writer_errors.append(exc)
            if process.poll() is None:
                process.terminate()
        finally:
            try:
                stdin.close()
            except OSError:
                pass

    writer = threading.Thread(target=_write_frames, name="ffmpeg-frame-writer", daemon=True)
    try:
        writer.start()
        try:
            process.wait(timeout=encode_timeout)
        except subprocess.TimeoutExpired as exc:
            if process.poll() is None:
                process.kill()
            process.wait()
            writer.join(timeout=1)
            raise TimeoutError(f"FFmpeg encode timed out after {encode_timeout} seconds") from exc
        writer.join(timeout=1)
        if writer.is_alive():
            raise TimeoutError("Frame streaming did not finish before FFmpeg exited")
        if writer_errors:
            raise writer_errors[0]
        if process.returncode != 0:
            raise RuntimeError(f"FFmpeg encode failed with exit code {process.returncode}")
        if not temp_out.is_file() or temp_out.stat().st_size <= 0:
            raise RuntimeError("FFmpeg completed without producing a non-empty MP4")
        os.replace(temp_out, out)
    finally:
        # On failure close the child process, reap it and remove only our
        # temporary output; an existing valid destination remains untouched.
        if process.poll() is None:
            process.kill()
            process.wait()
        writer.join(timeout=1)
        temp_out.unlink(missing_ok=True)

    return {
        "output_path": str(out),
        "frames": total_frames if total_frames is not None else encoded,
        "fps": fps,
        "codec": codec,
        "bytes": out.stat().st_size,
        "engine": "ffmpeg",
    }


def _encode_gif(frames: list[np.ndarray], output_path: str | Path, *, fps: int) -> dict[str, Any]:
    """Pillow-based animated GIF fallback (short videos only)."""
    if not frames:
        raise ValueError("No frames to encode")
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    gif_path = out.with_suffix(".gif")
    _write_gif(frames, gif_path, fps=fps)
    return {
        "output_path": str(gif_path),
        "frames": len(frames),
        "fps": fps,
        "codec": "gif",
        "bytes": gif_path.stat().st_size,
        "engine": "pillow-gif",
    }


def _write_gif(frames: list[np.ndarray], path: Path, *, fps: int) -> None:
    """Pillow-based animated GIF fallback."""
    from PIL import Image

    images = [Image.fromarray(np.asarray(f, dtype=np.uint8)) for f in frames]
    images[0].save(
        path,
        save_all=True,
        append_images=images[1:],
        duration=max(1, int(1000 / fps)),
        loop=0,
        optimize=False,
    )
