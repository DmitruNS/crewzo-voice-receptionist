"""Telephone-quality audio: G.711 mu-law 8 kHz, 300-3400 Hz band, 20 ms frames.

The true end of speech is computed from the source signal (10 ms frame energy), not from the pipeline VAD, so the
pause gate of the pipeline is included in the latency metric.
"""
import subprocess

import numpy as np

SR = 8000
FRAME_MS = 20
FRAME = SR * FRAME_MS // 1000  # 160 samples = 160 mu-law bytes

# --- G.711 mu-law (ITU-T G.711), vectorized ---
_BIAS = 0x84
_CLIP = 32635


def lin2ulaw(pcm: np.ndarray) -> bytes:
    x = pcm.astype(np.int32)
    sign = (x < 0)
    x = np.abs(x)
    x = np.minimum(x, _CLIP) + _BIAS
    exp = np.floor(np.log2(x)).astype(np.int32) - 7
    exp = np.clip(exp, 0, 7)
    mant = (x >> (exp + 3)) & 0x0F
    u = ~((sign.astype(np.int32) << 7) | (exp << 4) | mant) & 0xFF
    return u.astype(np.uint8).tobytes()


def ulaw2lin(data: bytes) -> np.ndarray:
    u = ~np.frombuffer(data, dtype=np.uint8).astype(np.int32) & 0xFF
    sign = u & 0x80
    exp = (u >> 4) & 0x07
    mant = u & 0x0F
    x = (((mant << 3) + _BIAS) << exp) - _BIAS
    return np.where(sign != 0, -x, x).astype(np.int16)


def to_phone_pcm(src: str, noise: str | None = None, snr_db: float | None = None) -> np.ndarray:
    """Any file -> int16 8 kHz mono after a 300-3400 Hz filter (same chain as the WER measurement scripts)."""
    out = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", src, "-af", "highpass=f=300,lowpass=f=3400",
                          "-ar", str(SR), "-ac", "1", "-f", "s16le", "-"], check=True, capture_output=True).stdout
    pcm = np.frombuffer(out, dtype=np.int16).astype(np.float32)
    if noise is not None:
        nz = subprocess.run(["ffmpeg", "-loglevel", "error", "-stream_loop", "-1", "-i", noise, "-t",
                             f"{len(pcm) / SR:.3f}", "-af", "highpass=f=300,lowpass=f=3400",
                             "-ar", str(SR), "-ac", "1", "-f", "s16le", "-"],
                            check=True, capture_output=True).stdout
        nz = np.frombuffer(nz, dtype=np.int16).astype(np.float32)[: len(pcm)]
        if len(nz) < len(pcm):
            nz = np.pad(nz, (0, len(pcm) - len(nz)))
        ps = np.mean(pcm[np.abs(pcm) > 0] ** 2) if np.any(pcm) else 1.0
        pn = np.mean(nz ** 2) or 1.0
        nz *= np.sqrt(ps / (pn * 10 ** (snr_db / 10)))
        pcm = pcm + nz
    pcm = np.clip(pcm, -32768, 32767).astype(np.int16)
    # pass through the codec: store what the agent will actually hear
    return ulaw2lin(lin2ulaw(pcm))


def frame_db(pcm: np.ndarray, win: int = 80) -> np.ndarray:
    """Level in dBFS over 10 ms windows."""
    n = len(pcm) // win
    x = pcm[: n * win].astype(np.float32).reshape(n, win) / 32768.0
    rms = np.sqrt(np.mean(x ** 2, axis=1)) + 1e-9
    return 20 * np.log10(rms)


def speech_bounds(pcm: np.ndarray, thr_db: float | None = None, win: int = 80) -> tuple[float, float]:
    """(start, end) of speech in seconds from the energy of the source signal: first and last 10 ms frame above the
    threshold.

    The default threshold is relative: max(peak - 35 dB, noise floor (10th percentile) + 12 dB). A fixed -40 dBFS
    cut off the quiet word endings of FLEURS recordings ("Pla-", "razli-").
    """
    db = frame_db(pcm, win)
    if thr_db is None:
        thr_db = max(float(db.max()) - 35.0, float(np.percentile(db, 10)) + 12.0)
    idx = np.nonzero(db > thr_db)[0]
    if len(idx) == 0:
        return 0.0, 0.0
    return idx[0] * win / SR, (idx[-1] + 1) * win / SR


def is_sound(frame_pcm: np.ndarray, thr_db: float = -40.0) -> bool:
    """First audible sound of the reply: a 20 ms frame above the threshold (same rule as for the end of speech)."""
    x = frame_pcm.astype(np.float32) / 32768.0
    return 20 * np.log10(np.sqrt(np.mean(x ** 2)) + 1e-9) > thr_db


def write_wav(path: str, pcm: np.ndarray, sr: int = SR) -> None:
    import wave
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.astype(np.int16).tobytes())
