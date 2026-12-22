"""Speech Alignment — places synthesized clips on the dub timeline.

Each synthesized line is time-stretched (phase vocoder, pitch preserved) to
its allocated slot so the final dub fits the video exactly.
"""
from __future__ import annotations

import math
from typing import Any

from modules.ai_video_studio.media import dsp

MAX_STRETCH = 1.6


def place_clips(lines: list[dict[str, Any]], *, sample_rate: int = dsp.SAMPLE_RATE) -> list[dict[str, Any]]:
    """Place speech clips on the timeline without allowing slot overruns.

    Short clips keep their natural duration and leave silence in the rest of
    the slot. Only clips longer than their slot are sped up; clips requiring
    an unsupported speed-up fail explicitly. Phase-vocoder rounding is
    corrected to the exact slot length.
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")

    tracks: list[dict[str, Any]] = []
    for line in lines:
        start = float(line["start"])
        end = float(line["end"])
        if not math.isfinite(start) or not math.isfinite(end) or end <= start:
            raise ValueError("speech clip start/end must define a finite positive slot")

        audio, _ = dsp.read_audio(line["audio_path"], target_sr=sample_rate)
        if len(audio) == 0:
            raise ValueError("speech clip audio is empty")

        slot = end - start
        target_samples = max(1, int(round(slot * sample_rate)))
        current = len(audio) / sample_rate
        rate = current / slot
        if rate > MAX_STRETCH:
            scene = line.get("scene_index")
            label = f"scene {scene} " if scene is not None else ""
            raise ValueError(
                f"{label}speech clip requires speed-up ratio {rate:.3f}; "
                f"maximum supported ratio is {MAX_STRETCH:.1f}"
            )

        if rate > 1.0:
            stretched = dsp.time_stretch(audio, rate)
            if len(stretched) >= len(audio):
                scene = line.get("scene_index")
                label = f"scene {scene} " if scene is not None else ""
                raise ValueError(
                    f"{label}speech clip is too short for pitch-preserving time stretch; "
                    "refusing pitch-changing resample fallback"
                )
            audio = dsp.resample(stretched, target_samples)
        audio = dsp.normalize_peak(audio, 0.9)
        tracks.append({
            "samples": audio,
            "offset": start,
            "gain": line.get("gain", 1.0),
            "line": line.get("text", ""),
        })
    return tracks
