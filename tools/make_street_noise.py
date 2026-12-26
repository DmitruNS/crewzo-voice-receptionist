"""Generate assets/street_noise.wav: the background noise the synthetic caller mixes under its speech (scenario
"ulica_sum", receptionist/caller_bot.py). Fully synthetic and deterministic (fixed seed), so the file holds no recorded
sound: a low rumble of traffic (brown noise), a broadband hiss (pink noise) and a few passing cars (band-limited noise
swelling and fading). 12 s, 16 kHz, mono, 16 bit.

Usage, from the repository root: .venv/bin/python tools/make_street_noise.py
"""
import os
import wave

import numpy as np

SR = 16000
SECONDS = 12.0
SEED = 20261226
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "assets", "street_noise.wav")
TARGET_RMS = 950.0  # about -31 dBFS: the caller mixes it at a scenario SNR, the absolute level only sets the scale


def _spectral(rng: np.random.Generator, n: int, exponent: float) -> np.ndarray:
    """Noise with power falling as 1/f**exponent (1: pink, 2: brown), unit RMS."""
    spec = rng.standard_normal(n // 2 + 1) + 1j * rng.standard_normal(n // 2 + 1)
    f = np.fft.rfftfreq(n, 1 / SR)
    f[0] = f[1]
    x = np.fft.irfft(spec / f ** (exponent / 2), n)
    return x / np.sqrt(np.mean(x ** 2))


def _band(x: np.ndarray, lo: float, hi: float) -> np.ndarray:
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    spec[(f < lo) | (f > hi)] = 0
    y = np.fft.irfft(spec, len(x))
    return y / np.sqrt(np.mean(y ** 2))


def main():
    rng = np.random.default_rng(SEED)
    n = int(SR * SECONDS)
    t = np.arange(n) / SR
    x = 1.0 * _spectral(rng, n, 2.0) + 0.35 * _spectral(rng, n, 1.0)
    cars = _band(rng.standard_normal(n), 80, 2500)
    for center, width, level in ((2.5, 1.6, 1.4), (6.8, 2.2, 1.0), (10.3, 1.3, 1.7)):
        x += level * cars * np.exp(-0.5 * ((t - center) / (width / 2)) ** 2)
    edge = np.minimum(1.0, np.minimum(t, SECONDS - t) / 0.05)  # 50 ms fade at both ends: no click when it loops
    x = x * edge
    x = x * TARGET_RMS / np.sqrt(np.mean(x ** 2))
    pcm = np.clip(np.round(x), -32768, 32767).astype("<i2")
    with wave.open(OUT, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    print(f"{OUT}: {n / SR:.1f} s, rms {np.sqrt(np.mean(pcm.astype(float) ** 2)):.0f}")


if __name__ == "__main__":
    main()
