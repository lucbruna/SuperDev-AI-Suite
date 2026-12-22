"""DSP toolkit — real audio primitives for the AI Voice/Audio Studio (Volume 4).

Everything here is implemented with numpy (plus scipy/soundfile when present)
and operates on float32 sample arrays in ``[-1, 1]``. It is the shared
foundation for the music generator, sound effects, audio mixer, voice clone
analysis and lip-sync subsystems, so each of those stays small and consistent.

No heavyweight ML dependencies: all algorithms are deterministic DSP.
"""
from __future__ import annotations

import math
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Any

import numpy as np

SAMPLE_RATE = 44100

# ── Oscillators ──────────────────────────────────────────────────

def sine(frequency: float, duration: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(sample_rate * duration)) / sample_rate
    return np.sin(2 * math.pi * frequency * t).astype(np.float32)


def saw(frequency: float, duration: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(sample_rate * duration)) / sample_rate
    phase = (frequency * t) % 1.0
    return (2.0 * phase - 1.0).astype(np.float32)


def square(frequency: float, duration: float, *, duty: float = 0.5, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(sample_rate * duration)) / sample_rate
    phase = (frequency * t) % 1.0
    return np.where(phase < duty, 1.0, -1.0).astype(np.float32)


def triangle(frequency: float, duration: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(int(sample_rate * duration)) / sample_rate
    phase = (frequency * t) % 1.0
    return (4.0 * np.abs(phase - 0.5) - 1.0).astype(np.float32)


def noise_white(duration: float, *, sample_rate: int = SAMPLE_RATE, seed: int = 0) -> np.ndarray:
    # round() (not int()) so callers that compute n = int(sample_rate * duration)
    # always get an array of exactly that length — float truncation otherwise
    # produces n-1 samples and breaks in-place additions.
    rng = np.random.default_rng(seed)
    return rng.uniform(-1.0, 1.0, max(1, round(sample_rate * duration))).astype(np.float32)


def noise_pink(duration: float, *, sample_rate: int = SAMPLE_RATE, seed: int = 0) -> np.ndarray:
    """Pink noise via Paul Kellet's economical filter (3 dB/oct rolloff)."""
    n = max(1, round(sample_rate * duration))
    rng = np.random.default_rng(seed)
    white = rng.uniform(-1.0, 1.0, n)
    b = np.zeros(7, dtype=np.float64)
    out = np.zeros(n, dtype=np.float64)
    for i in range(n):
        b[0] = 0.99886 * b[0] + white[i] * 0.0555179
        b[1] = 0.99332 * b[1] + white[i] * 0.0750759
        b[2] = 0.96900 * b[2] + white[i] * 0.1538520
        b[3] = 0.86650 * b[3] + white[i] * 0.3104856
        b[4] = 0.55000 * b[4] + white[i] * 0.5329522
        b[5] = -0.7616 * b[5] - white[i] * 0.0168980
        out[i] = b[0] + b[1] + b[2] + b[3] + b[4] + b[5] + b[6] + white[i] * 0.5362
        b[6] = white[i] * 0.115926
    return (out / np.max(np.abs(out))).astype(np.float32)


def noise_brown(duration: float, *, sample_rate: int = SAMPLE_RATE, seed: int = 0) -> np.ndarray:
    """Brown/red noise: integrated white noise (6 dB/oct rolloff)."""
    n = max(1, round(sample_rate * duration))
    rng = np.random.default_rng(seed)
    white = rng.uniform(-1.0, 1.0, n)
    out = np.cumsum(white)
    out -= np.linspace(out[0], out[-1], n)  # remove drift
    out /= np.max(np.abs(out)) + 1e-9
    return out.astype(np.float32)


# ── Envelopes ────────────────────────────────────────────────────

def adsr(n: int, *, attack: float = 0.01, decay: float = 0.1, sustain: float = 0.7,
         release: float = 0.2, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Classic ADSR envelope over ``n`` samples (attack/decay/release in seconds).

    Robust for short signals: the phases are scaled to fit ``n`` when the
    total would exceed it.
    """
    env = np.zeros(n, dtype=np.float32)
    if n <= 0:
        return env
    a = max(1, min(n // 2, int(attack * sample_rate)))
    r = max(1, min(n // 2, int(release * sample_rate)))
    remaining = n - a - r
    d = max(1, min(remaining // 2, int(decay * sample_rate)))
    s_len = max(0, remaining - d)
    env[:a] = np.linspace(0.0, 1.0, a, dtype=np.float32)
    env[a:a + d] = np.linspace(1.0, sustain, d, dtype=np.float32)
    if s_len > 0:
        env[a + d:a + d + s_len] = sustain
    env[n - r:] = np.linspace(sustain, 0.0, r, dtype=np.float32)
    return env


def exp_decay(n: int, *, tau: float = 0.5, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    t = np.arange(n) / sample_rate
    return np.exp(-t / tau).astype(np.float32)


def fade_io(samples: np.ndarray, *, fade_in: float = 0.01, fade_out: float = 0.1,
            sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    out = samples.copy()
    n = len(out)
    fi = max(1, int(fade_in * sample_rate))
    fo = max(1, int(fade_out * sample_rate))
    if n > 2 * fi:
        out[:fi] *= np.linspace(0.0, 1.0, fi, dtype=np.float32)
    if n > 2 * fo:
        out[n - fo:] *= np.linspace(1.0, 0.0, fo, dtype=np.float32)
    return out


# ── Filters ──────────────────────────────────────────────────────

def one_pole_lp(x: np.ndarray, cutoff: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """One-pole low-pass (smoothing) filter."""
    alpha = 1.0 - math.exp(-2.0 * math.pi * cutoff / sample_rate)
    y = np.empty_like(x)
    acc = 0.0
    for i in range(len(x)):
        acc += alpha * (x[i] - acc)
        y[i] = acc
    return y.astype(np.float32)


def one_pole_hp(x: np.ndarray, cutoff: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """One-pole high-pass filter."""
    alpha = math.exp(-2.0 * math.pi * cutoff / sample_rate)
    y = np.empty_like(x)
    prev_x = 0.0
    prev_y = 0.0
    for i in range(len(x)):
        y[i] = alpha * (prev_y + x[i] - prev_x)
        prev_x = x[i]
        prev_y = y[i]
    return y.astype(np.float32)


def biquad_peak(x: np.ndarray, freq: float, q: float, gain_db: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Cookbook biquad peaking EQ filter (real recursive filter)."""
    a = 10 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq / sample_rate
    alpha = math.sin(w0) / (2.0 * q)
    b0 = 1 + alpha * a
    b1 = -2 * math.cos(w0)
    b2 = 1 - alpha * a
    a0 = 1 + alpha / a
    a1 = -2 * math.cos(w0)
    a2 = 1 - alpha / a
    return _biquad(x, b0, b1, b2, a0, a1, a2)


def biquad_lowshelf(x: np.ndarray, freq: float, gain_db: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    a = 10 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq / sample_rate
    alpha = math.sin(w0) / math.sqrt(2.0)
    b0 = a * ((a + 1) - (a - 1) * math.cos(w0) + 2 * math.sqrt(a) * alpha)
    b1 = 2 * a * ((a - 1) - (a + 1) * math.cos(w0))
    b2 = a * ((a + 1) - (a - 1) * math.cos(w0) - 2 * math.sqrt(a) * alpha)
    a0 = (a + 1) + (a - 1) * math.cos(w0) + 2 * math.sqrt(a) * alpha
    a1 = -2 * ((a - 1) + (a + 1) * math.cos(w0))
    a2 = (a + 1) + (a - 1) * math.cos(w0) - 2 * math.sqrt(a) * alpha
    return _biquad(x, b0, b1, b2, a0, a1, a2)


def biquad_highshelf(x: np.ndarray, freq: float, gain_db: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    a = 10 ** (gain_db / 40.0)
    w0 = 2.0 * math.pi * freq / sample_rate
    alpha = math.sin(w0) / math.sqrt(2.0)
    b0 = a * ((a + 1) + (a - 1) * math.cos(w0) + 2 * math.sqrt(a) * alpha)
    b1 = -2 * a * ((a - 1) + (a + 1) * math.cos(w0))
    b2 = a * ((a + 1) + (a - 1) * math.cos(w0) - 2 * math.sqrt(a) * alpha)
    a0 = (a + 1) - (a - 1) * math.cos(w0) + 2 * math.sqrt(a) * alpha
    a1 = 2 * ((a - 1) - (a + 1) * math.cos(w0))
    a2 = (a + 1) - (a - 1) * math.cos(w0) - 2 * math.sqrt(a) * alpha
    return _biquad(x, b0, b1, b2, a0, a1, a2)


def _biquad(x: np.ndarray, b0: float, b1: float, b2: float, a0: float, a1: float, a2: float) -> np.ndarray:
    y = np.zeros_like(x, dtype=np.float64)
    x1 = x2 = y1 = y2 = 0.0
    a0i = 1.0 / a0
    for i in range(len(x)):
        y[i] = b0 * a0i * x[i] + b1 * a0i * x1 + b2 * a0i * x2 - a1 * a0i * y1 - a2 * a0i * y2
        x2, x1 = x1, x[i]
        y2, y1 = y1, y[i]
    return y.astype(np.float32)


def resonant_lp(x: np.ndarray, cutoff: float, resonance: float = 1.0, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Simple state-variable resonant low-pass (Chamberlin SVF)."""
    f = 2.0 * math.sin(math.pi * min(cutoff, sample_rate * 0.49) / sample_rate)
    q = max(0.1, resonance)
    low = high = band = 0.0
    out = np.empty_like(x, dtype=np.float32)
    for i in range(len(x)):
        low += f * band
        high = x[i] - low - q * band
        band += f * high
        out[i] = low
    return out


def comb(x: np.ndarray, delay_s: float, feedback: float = 0.5, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    d = max(1, int(delay_s * sample_rate))
    y = np.zeros_like(x)
    for i in range(len(x)):
        y[i] = x[i] + feedback * (y[i - d] if i >= d else 0.0)
    return y.astype(np.float32)


def allpass(x: np.ndarray, delay_s: float, feedback: float = 0.5, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    d = max(1, int(delay_s * sample_rate))
    y = np.zeros_like(x)
    for i in range(len(x)):
        xn = x[i]
        delayed = y[i - d] if i >= d else 0.0
        y[i] = -feedback * xn + delayed + feedback * (x[i - d] if i >= d else 0.0)
    return y.astype(np.float32)


# ── Phase vocoder (pitch shift / time stretch) ───────────────────

def _phase_vocoder(x: np.ndarray, rate: float, *, window: int = 2048, hop: int = 512) -> np.ndarray:
    """Time-stretch a mono signal by ``rate`` using the phase vocoder.

    ``rate > 1`` speeds up (pitch preserved), ``rate < 1`` slows down.
    """
    if rate <= 0:
        return x.copy()
    n = len(x)
    if n <= window:
        return x.copy()
    n_out = int(n / rate)
    win = np.hanning(window).astype(np.float32)
    out = np.zeros(n_out + window, dtype=np.float64)
    acc = np.zeros(n_out + window, dtype=np.float64)
    phase_adv = 2 * math.pi * hop / window
    prev_phase = 0.0
    in_idx = 0
    out_idx = 0
    while in_idx + window <= n and out_idx + window <= n_out:
        frame = x[in_idx:in_idx + window] * win
        spec = np.fft.rfft(frame)
        mag = np.abs(spec)
        phase = np.angle(spec)
        # expected phase advance per bin
        expected = prev_phase + hop * 2 * math.pi * np.arange(len(mag)) / window
        delta = phase - expected
        delta = np.mod(delta + math.pi, 2 * math.pi) - math.pi
        new_phase = prev_phase + delta + phase_adv * np.arange(len(mag))
        prev_phase = phase
        resyn = mag * np.exp(1j * new_phase)
        out[out_idx:out_idx + window] += np.fft.irfft(resyn, window) * win
        acc[out_idx:out_idx + window] += win * win
        in_idx += hop
        out_idx += int(hop * rate)
    acc[acc < 1e-6] = 1.0
    out /= acc
    return out[:n_out].astype(np.float32)


def pitch_shift(x: np.ndarray, semitones: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Shift pitch by ``semitones`` while keeping duration (phase vocoder)."""
    if abs(semitones) < 0.01:
        return x.copy()
    rate = 2 ** (-semitones / 12.0)
    stretched = _phase_vocoder(x, rate)
    return resample(stretched, len(x))


def time_stretch(x: np.ndarray, rate: float) -> np.ndarray:
    """Time-stretch by ``rate`` (>1 faster) with pitch preserved."""
    return _phase_vocoder(x, rate)


def resample(x: np.ndarray, target_len: int) -> np.ndarray:
    """Linear resample to a target length."""
    if target_len <= 0 or len(x) == target_len:
        return x.copy()
    if len(x) == 0:
        return np.zeros(target_len, dtype=np.float32)
    idx = np.linspace(0, len(x) - 1, target_len)
    x0 = np.floor(idx).astype(int)
    x1 = np.minimum(x0 + 1, len(x) - 1)
    frac = (idx - x0).astype(np.float32)
    if x.ndim > 1:
        frac = frac.reshape((-1,) + (1,) * (x.ndim - 1))
    return (x[x0] * (1 - frac) + x[x1] * frac).astype(np.float32)


# ── Analysis ─────────────────────────────────────────────────────

def rms(samples: np.ndarray) -> float:
    if len(samples) == 0:
        return 0.0
    return float(np.sqrt(np.mean(np.square(samples.astype(np.float64)))))


def peak(samples: np.ndarray) -> float:
    return float(np.max(np.abs(samples))) if len(samples) else 0.0


def normalize_peak(samples: np.ndarray, target: float = 0.95) -> np.ndarray:
    p = peak(samples)
    if p < 1e-9:
        return samples.copy()
    return (samples * (target / p)).astype(np.float32)


def normalize_rms(samples: np.ndarray, target: float = 0.2) -> np.ndarray:
    r = rms(samples)
    if r < 1e-9:
        return samples.copy()
    return (samples * (target / r)).astype(np.float32)


def limiter(samples: np.ndarray, threshold: float = 0.98, *, release: float = 0.1,
            lookahead: float = 0.005, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Lookahead peak limiter with linked gain for stereo channel-image stability."""
    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim not in (1, 2):
        raise ValueError("limiter expects mono or multi-channel frame arrays")
    n = len(audio)
    if n == 0:
        return audio.copy()
    la = min(n - 1, max(1, int(lookahead * sample_rate))) if n > 1 else 0
    envelope = np.abs(audio.astype(np.float64))
    if audio.ndim == 2:
        envelope = np.max(envelope, axis=1)
    desired = np.minimum(1.0, threshold / (envelope + 1e-9))
    if la == 0:
        return (audio * desired[:, None]).astype(np.float32) if audio.ndim == 2 else (audio * desired).astype(np.float32)
    if la + 1 < n:
        windows = np.lib.stride_tricks.sliding_window_view(desired, la + 1)
        slide_min = np.min(windows, axis=1)
    else:
        slide_min = np.array([float(np.min(desired))])
    gain = np.ones(n, dtype=np.float64)
    gain[:la] = np.minimum.accumulate(desired[:la])
    tail_len = min(n - la, len(slide_min))
    gain[la:la + tail_len] = slide_min[:tail_len]
    rt = math.exp(-1.0 / (release * sample_rate))
    current = 1.0
    for index in range(n):
        target = float(gain[index])
        current = target if target < current else rt * current + (1 - rt)
        gain[index] = current
    delayed = np.concatenate([np.zeros((la,) + audio.shape[1:], dtype=np.float32), audio[:-la]], axis=0)
    return (delayed * (gain[:, None] if audio.ndim == 2 else gain)).astype(np.float32)

def compressor(
    samples: np.ndarray, *, threshold_db: float = -18.0, ratio: float = 3.0,
    attack: float = 0.01, release: float = 0.12, makeup_db: float = 0.0,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Apply a linked-channel RMS compressor with smoothed 10 ms gain blocks."""
    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim not in (1, 2):
        raise ValueError("compressor expects mono or stereo audio")
    if not all(math.isfinite(v) for v in (threshold_db, ratio, attack, release, makeup_db)):
        raise ValueError("compressor controls must be finite")
    if not -60 <= threshold_db <= 0 or not 1 <= ratio <= 20 or not 0.001 <= attack <= 2 or not 0.001 <= release <= 5 or not -12 <= makeup_db <= 24:
        raise ValueError("compressor controls are outside supported ranges")
    if audio.size == 0:
        return audio.copy()
    frames = audio if audio.ndim == 2 else audio[:, None]
    block = max(1, int(round(sample_rate * 0.01)))
    padded = np.pad(frames, ((0, (-len(frames)) % block), (0, 0)))
    blocks = padded.reshape(-1, block, frames.shape[1])
    rms = np.sqrt(np.mean(blocks.astype(np.float64) ** 2, axis=(1, 2)) + 1e-12)
    level_db = 20 * np.log10(np.maximum(rms, 1e-8))
    over = np.maximum(0.0, level_db - threshold_db)
    reduction_db = over * (1.0 - 1.0 / ratio)
    target_gain = 10 ** (-reduction_db / 20.0)
    gain = np.ones_like(target_gain)
    current = 1.0
    attack_coeff = math.exp(-block / (sample_rate * attack))
    release_coeff = math.exp(-block / (sample_rate * release))
    for index, target in enumerate(target_gain):
        coefficient = attack_coeff if target < current else release_coeff
        current = float(target) + coefficient * (current - float(target))
        gain[index] = current
    shaped = np.repeat(gain, block)[:len(frames)]
    shaped *= 10 ** (makeup_db / 20.0)
    result = frames * shaped[:, None]
    return result.astype(np.float32) if audio.ndim == 2 else result[:, 0].astype(np.float32)


def three_band_eq(
    samples: np.ndarray, *, low_db: float = 0.0, mid_db: float = 0.0,
    high_db: float = 0.0, sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Apply a smooth three-band EQ using linked spectral gains (120/4 kHz splits)."""
    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim not in (1, 2):
        raise ValueError("EQ expects mono or stereo audio")
    if not all(math.isfinite(v) for v in (low_db, mid_db, high_db)):
        raise ValueError("EQ gains must be finite")
    if any(not -12 <= value <= 12 for value in (low_db, mid_db, high_db)):
        raise ValueError("EQ gains must be between -12 and +12 dB")
    if audio.size == 0:
        return audio.copy()
    frames = audio if audio.ndim == 2 else audio[:, None]
    if len(frames) < 4:
        return audio.copy()
    frequencies = np.fft.rfftfreq(len(frames), d=1.0 / sample_rate)
    # Smooth crossovers prevent abrupt spectral edges; bands sum to unity.
    low_weight = 1.0 / (1.0 + (frequencies / 160.0) ** 4)
    high_weight = 1.0 / (1.0 + (4000.0 / np.maximum(frequencies, 1.0)) ** 4)
    mid_weight = np.maximum(0.0, 1.0 - low_weight - high_weight)
    gains = (
        low_weight * (10 ** (low_db / 20.0))
        + mid_weight * (10 ** (mid_db / 20.0))
        + high_weight * (10 ** (high_db / 20.0))
    )
    spectrum = np.fft.rfft(frames, axis=0)
    processed = np.fft.irfft(spectrum * gains[:, None], n=len(frames), axis=0)
    result = processed.astype(np.float32)
    return result if audio.ndim == 2 else result[:, 0]


def f0_autocorr(x: np.ndarray, *, sample_rate: int = SAMPLE_RATE, fmin: float = 60.0, fmax: float = 500.0) -> float:
    """Fundamental frequency via autocorrelation (returns 0 when unvoiced)."""
    n = len(x)
    if n < sample_rate // fmax * 2:
        return 0.0
    x = x - np.mean(x)
    lo = max(1, int(sample_rate / fmax))
    hi = min(n // 2, int(sample_rate / fmin))
    if hi <= lo:
        return 0.0
    corr = np.correlate(x, x, mode="full")[n - 1:]
    lag = lo + int(np.argmax(corr[lo:hi]))
    if lag <= 0 or corr[lag] <= 0:
        return 0.0
    rms0 = np.sqrt(np.mean(x * x)) + 1e-9
    norm = corr[lag] / (n * rms0 * rms0)
    if norm < 0.3:  # weak periodicity → unvoiced
        return 0.0
    return sample_rate / lag


def spectral_centroid(x: np.ndarray, *, sample_rate: int = SAMPLE_RATE) -> float:
    spec = np.abs(np.fft.rfft(x))
    freqs = np.fft.rfftfreq(len(x), 1.0 / sample_rate)
    total = np.sum(spec) + 1e-9
    return float(np.sum(freqs * spec) / total)


def spectral_rolloff(x: np.ndarray, percentile: float = 0.85, *, sample_rate: int = SAMPLE_RATE) -> float:
    spec = np.abs(np.fft.rfft(x))
    freqs = np.fft.rfftfreq(len(x), 1.0 / sample_rate)
    total = np.sum(spec) + 1e-9
    cum = np.cumsum(spec)
    idx = int(np.searchsorted(cum, percentile * total))
    idx = min(idx, len(freqs) - 1)
    return float(freqs[idx])


def band_energy(x: np.ndarray, lo: float, hi: float, *, sample_rate: int = SAMPLE_RATE) -> float:
    spec = np.abs(np.fft.rfft(x))
    freqs = np.fft.rfftfreq(len(x), 1.0 / sample_rate)
    mask = (freqs >= lo) & (freqs <= hi)
    return float(np.sum(spec[mask] ** 2))


def spectral_gate(x: np.ndarray, *, threshold: float = 0.02, fft_size: int = 2048,
                  sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Spectral noise gate: zero FFT bins below an adaptive noise floor.

    The floor is estimated from the signal itself (20th percentile of all
    frame-bin magnitudes) so the gate preserves speech no matter the input
    level — a fixed floor would destroy quiet-but-clean audio.
    """
    n = len(x)
    if n < fft_size:
        return x.copy()
    win = np.hanning(fft_size)
    out = np.zeros(n + fft_size)
    acc = np.zeros(n + fft_size)
    hop = fft_size // 4

    # Estimate the noise floor from the quietest 20% of frame bins.
    magnitudes: list[np.ndarray] = []
    for start in range(0, n - fft_size, hop):
        frame = x[start:start + fft_size] * win
        magnitudes.append(np.abs(np.fft.rfft(frame)))
    if not magnitudes:
        return x.copy()
    all_mags = np.concatenate(magnitudes)
    noise_floor = float(np.percentile(all_mags, 20)) * max(threshold, 0.02)

    for start in range(0, n - fft_size, hop):
        frame = x[start:start + fft_size] * win
        spec = np.fft.rfft(frame)
        mag = np.abs(spec)
        mag[mag < noise_floor] = 0.0
        cleaned = np.fft.irfft(mag * np.exp(1j * np.angle(spec)), fft_size) * win
        out[start:start + fft_size] += cleaned
        acc[start:start + fft_size] += win * win
    acc[acc < 1e-6] = 1.0
    out /= acc
    return out[:n].astype(np.float32)


def silence(duration: float, *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    return np.zeros(int(sample_rate * duration), dtype=np.float32)


def concatenate(chunks: list[np.ndarray], *, sample_rate: int = SAMPLE_RATE) -> np.ndarray:
    """Concatenate variable-length audio chunks into one buffer."""
    if not chunks:
        return silence(0.5, sample_rate=sample_rate)
    return np.concatenate([np.asarray(c, dtype=np.float32).reshape(-1) for c in chunks]).astype(np.float32)


# ── Stereo / mixing ──────────────────────────────────────────────

def to_stereo(mono: np.ndarray, *, pan: float = 0.0) -> np.ndarray:
    """Mono → stereo. ``pan`` in [-1, 1] (left → right)."""
    left = mono * min(1.0, 1.0 - pan)
    right = mono * min(1.0, 1.0 + pan)
    return np.stack([left, right], axis=-1).astype(np.float32)


def stereo_pan(stereo: np.ndarray, pan: float = 0.0) -> np.ndarray:
    """Apply pan to a stereo signal (equal-power)."""
    if stereo.ndim != 2 or stereo.shape[1] != 2:
        return to_stereo(np.asarray(stereo).reshape(-1), pan=pan)
    angle = (pan + 1.0) * 0.25 * math.pi  # 0 → π/2
    l = np.cos(angle)
    r = np.sin(angle)
    out = stereo.copy()
    out[:, 0] *= l * math.sqrt(2)
    out[:, 1] *= r * math.sqrt(2)
    return out.astype(np.float32)


def mix_tracks(
    tracks: list[dict[str, Any]],
    *,
    total_duration: float | None = None,
    sample_rate: int = SAMPLE_RATE,
) -> np.ndarray:
    """Mix ``{samples, offset, gain}`` tracks into a mono buffer.

    Pan is intentionally not accepted here: stereo placement belongs to
    ``to_stereo``/``stereo_pan`` after mono track processing.
    """
    if sample_rate <= 0:
        raise ValueError("sample_rate must be positive")
    if total_duration is not None and total_duration < 0:
        raise ValueError("total_duration must be non-negative")
    initial_duration = 1.0 if total_duration is None else total_duration
    if not tracks:
        return np.zeros(int(round(initial_duration * sample_rate)), dtype=np.float32)
    length = int(round(initial_duration * sample_rate))
    placements: list[tuple[np.ndarray, int, int, float]] = []
    for tr in tracks:
        samples = np.asarray(tr["samples"], dtype=np.float64)
        offset = int(round(tr.get("offset", 0.0) * sample_rate))
        gain = float(tr.get("gain", 1.0))
        # Negative offsets represent audio that begins before the timeline.
        # Trim that pre-roll instead of relying on NumPy's negative indexing.
        source_start = min(len(samples), max(0, -offset))
        destination_start = max(0, offset)
        available = len(samples) - source_start
        end = destination_start + available
        length = max(length, end)
        placements.append((samples, source_start, destination_start, gain))
    out = np.zeros(length, dtype=np.float64)
    for samples, source_start, destination_start, gain in placements:
        count = min(len(samples) - source_start, length - destination_start)
        if count > 0:
            out[destination_start:destination_start + count] += (
                samples[source_start:source_start + count] * gain
            )
    # Preserve the mix level when it is already in range. Only apply static
    # peak protection when summing tracks would exceed the float audio range;
    # downstream mastering can then perform the intended limiter/compression.
    max_peak = float(np.max(np.abs(out))) if out.size else 0.0
    if max_peak > 1.0:
        out /= max_peak
    return out.astype(np.float32)


# ── File IO ──────────────────────────────────────────────────────

def read_audio(path: str | Path, *, target_sr: int = SAMPLE_RATE, preserve_channels: bool = False) -> tuple[np.ndarray, int]:
    """Read audio as mono by default, or preserve its one/two channel layout."""
    p = Path(path)
    data: np.ndarray | None = None
    sr = target_sr
    if p.suffix.lower() in (".wav", ".flac", ".ogg", ".aiff", ".aif"):
        try:
            import soundfile as sf
            data, sr = sf.read(str(p), dtype="float32", always_2d=True)
        except Exception:  # noqa: BLE001
            # The stdlib WAV reader preserves samples/channels but does not
            # return metadata. Read the file's declared rate instead of
            # silently labeling it with the global default sample rate.
            with wave.open(str(p), "rb") as wav_file:
                sr = int(wav_file.getframerate())
            data = _read_wav_stdlib(p, preserve_channels=True)
    else:
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp_path = tmp.name
            result = subprocess.run(
                ["ffmpeg", "-y", "-i", str(p), "-ac", "2" if preserve_channels else "1", "-ar", str(target_sr), tmp_path],
                capture_output=True, text=True, timeout=120,
            )
            if result.returncode == 0:
                data = _read_wav_stdlib(Path(tmp_path), preserve_channels=True)
                sr = target_sr
        except Exception:  # noqa: BLE001
            data = None
        finally:
            if tmp_path:
                Path(tmp_path).unlink(missing_ok=True)
    if data is None or len(data) == 0:
        empty = np.zeros((1, 2), dtype=np.float32) if preserve_channels else np.zeros(1, dtype=np.float32)
        return empty, sr
    data = np.asarray(data, dtype=np.float32)
    if data.ndim == 1:
        data = data[:, None]
    if data.shape[1] > 2:
        data = data[:, :2]
    if not preserve_channels:
        data = np.mean(data, axis=1, dtype=np.float32)
    return data, sr


def _read_wav_stdlib(p: Path, *, preserve_channels: bool = False) -> np.ndarray:
    with wave.open(str(p), "rb") as w:
        frames, channels, width = w.getnframes(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(frames)
        if width == 1:
            data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
        elif width == 2:
            data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        elif width == 3:
            packed = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
            values = packed[:, 0].astype(np.int32) | (packed[:, 1].astype(np.int32) << 8) | (packed[:, 2].astype(np.int32) << 16)
            values = (values ^ 0x800000) - 0x800000
            data = values.astype(np.float32) / 8388608.0
        elif width == 4:
            data = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
        else:
            raise ValueError(f"unsupported WAV sample width: {width}")
        data = data.reshape(-1, channels)
    return data if preserve_channels else np.mean(data, axis=1, dtype=np.float32)


def write_audio(path: str | Path, samples: np.ndarray, *, sample_rate: int = SAMPLE_RATE,
                bitrate: str = "192k") -> Path:
    """Write mono or stereo float audio to WAV or an FFmpeg-supported format."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    audio = np.asarray(samples, dtype=np.float32)
    if audio.ndim == 1:
        audio = audio[:, None]
    if audio.ndim != 2 or audio.shape[1] not in (1, 2):
        raise ValueError("audio must have one or two channels")
    audio = np.clip(audio, -1.0, 1.0)
    pcm = (audio * 32767).astype(np.int16)
    channels = audio.shape[1]
    def write_wav(destination: str | Path) -> None:
        with wave.open(str(destination), "wb") as w:
            w.setnchannels(channels)
            w.setsampwidth(2)
            w.setframerate(sample_rate)
            w.writeframes(pcm.tobytes())
    if out.suffix.lower() == ".wav":
        write_wav(out)
        return out
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = tmp.name
    try:
        write_wav(tmp_path)
        codec_map = {".mp3": "libmp3lame", ".flac": "flac", ".ogg": "libvorbis", ".m4a": "aac"}
        codec = codec_map.get(out.suffix.lower())
        cmd = ["ffmpeg", "-y", "-i", tmp_path]
        if codec:
            cmd += ["-c:a", codec]
            if codec == "libmp3lame":
                cmd += ["-b:a", bitrate]
        cmd += [str(out)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg encode to {out.name} failed: {result.stderr[-200:]}")
    finally:
        Path(tmp_path).unlink(missing_ok=True)
    return out
