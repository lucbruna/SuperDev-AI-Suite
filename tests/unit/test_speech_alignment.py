import numpy as np
import pytest

from modules.ai_video_studio.ai_dubbing import speech_alignment
from modules.ai_video_studio.media import dsp


def test_place_clips_corrects_phase_vocoder_length_to_exact_slot(monkeypatch):
    source = np.ones(1600, dtype=np.float32)
    monkeypatch.setattr(dsp, "read_audio", lambda *_args, **_kwargs: (source, 1000))
    monkeypatch.setattr(dsp, "time_stretch", lambda audio, _rate: audio[:-17])

    tracks = speech_alignment.place_clips(
        [{"text": "line", "start": 1.25, "end": 2.25, "audio_path": "voice.wav"}],
        sample_rate=1000,
    )

    assert len(tracks) == 1
    assert len(tracks[0]["samples"]) == 1000
    assert tracks[0]["offset"] == 1.25


def test_place_clips_rejects_speed_up_that_would_overrun_next_dialogue(monkeypatch):
    source = np.ones(4000, dtype=np.float32)
    monkeypatch.setattr(dsp, "read_audio", lambda *_args, **_kwargs: (source, 1000))

    with pytest.raises(ValueError, match="maximum supported ratio"):
        speech_alignment.place_clips(
            [{"text": "long line", "start": 0.0, "end": 1.0, "audio_path": "voice.wav"}],
            sample_rate=1000,
        )


def test_place_clips_rejects_invalid_slot_and_empty_audio(monkeypatch):
    with pytest.raises(ValueError, match="finite positive slot"):
        speech_alignment.place_clips(
            [{"start": 2.0, "end": 2.0, "audio_path": "voice.wav"}],
            sample_rate=1000,
        )

    monkeypatch.setattr(dsp, "read_audio", lambda *_args, **_kwargs: (np.array([], dtype=np.float32), 1000))
    with pytest.raises(ValueError, match="audio is empty"):
        speech_alignment.place_clips(
            [{"start": 0.0, "end": 1.0, "audio_path": "voice.wav"}],
            sample_rate=1000,
        )

def test_place_clips_preserves_natural_duration_for_short_speech(monkeypatch):
    source = np.ones(400, dtype=np.float32)
    monkeypatch.setattr(dsp, "read_audio", lambda *_args, **_kwargs: (source, 1000))
    monkeypatch.setattr(
        dsp, "time_stretch",
        lambda *_args, **_kwargs: pytest.fail("short speech must not be slowed down"),
    )

    tracks = speech_alignment.place_clips(
        [{"text": "short line", "start": 0.0, "end": 1.0, "audio_path": "voice.wav"}],
        sample_rate=1000,
    )

    assert len(tracks[0]["samples"]) == 400
    assert tracks[0]["offset"] == 0.0


def test_place_clips_rejects_short_audio_when_phase_vocoder_cannot_stretch(monkeypatch):
    source = dsp.sine(100.0, 1.6, sample_rate=1000)
    monkeypatch.setattr(dsp, "read_audio", lambda *_args, **_kwargs: (source, 1000))

    with pytest.raises(ValueError, match="too short for pitch-preserving time stretch"):
        speech_alignment.place_clips(
            [{"text": "short line", "start": 0.0, "end": 1.0, "audio_path": "voice.wav"}],
            sample_rate=1000,
        )
