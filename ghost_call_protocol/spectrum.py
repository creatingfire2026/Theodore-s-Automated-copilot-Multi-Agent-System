
"""FFT of a uniformly sampled real series.

Temporal "wavelength" is defined as the period in seconds (1 / f).
It is not a spatial wavelength and is not reported in metres.
"""

from __future__ import annotations

from typing import Any

import numpy as np

TEMPORAL_WAVELENGTH_NOTE = (
    "temporal_wavelength_seconds equals the period (1 / dominant_frequency_hz). "
    "It is a time duration, not a spatial wavelength."
)
BAND_POWER_NOTE = (
    "Sum of squared rFFT magnitudes after linear detrend and a Hann window. "
    "This is not a physically calibrated power spectral density."
)
MIN_SAMPLES = 8
ENERGY_EPS = 1e-18


def _hann(n: int) -> np.ndarray:
    if hasattr(np, "hanning"):
        return np.hanning(n)
    return np.windows.hann(n)


def _detrend_linear(x: np.ndarray) -> np.ndarray:
    n = x.size
    if n < 2:
        return x - np.mean(x)
    t = np.arange(n, dtype=float)
    A = np.column_stack((t, np.ones(n)))
    coef, *_ = np.linalg.lstsq(A, x, rcond=None)
    return x - (coef[0] * t + coef[1])


def analyze_series(
    values: list[float] | np.ndarray,
    fs_hz: float,
    *,
    unit: str,
    kind: str,
    description: str,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a spectrum object, or an unavailable object if the series is unusable."""
    if fs_hz <= 0:
        return {
            "available": False,
            "reason": f"Sampling rate must be positive, got fs_hz={fs_hz!r}.",
        }
    x = np.asarray(values, dtype=float)
    if x.size < MIN_SAMPLES:
        return {
            "available": False,
            "reason": (
                f"Need at least {MIN_SAMPLES} uniformly sampled points for an FFT; "
                f"got {int(x.size)}."
            ),
        }
    if not np.all(np.isfinite(x)):
        return {
            "available": False,
            "reason": "Series contains non-finite values; refusing to invent a spectrum.",
        }

    series_mean = float(np.mean(x))
    series_std = float(np.std(x))
    detrended = _detrend_linear(x)
    window = _hann(detrended.size)
    windowed = detrended * window
    freqs = np.fft.rfftfreq(windowed.size, d=1.0 / fs_hz)
    spectrum = np.fft.rfft(windowed)
    power = np.abs(spectrum) ** 2
    band_power = float(np.sum(power))

    result: dict[str, Any] = {
        "available": True,
        "kind": kind,
        "unit": unit,
        "description": description,
        "fs_hz": float(fs_hz),
        "n_samples": int(x.size),
        "series_mean": series_mean,
        "series_std": series_std,
        "band_power": band_power,
        "band_power_unit": f"({unit})^2",
        "band_power_note": BAND_POWER_NOTE,
        "temporal_wavelength_note": TEMPORAL_WAVELENGTH_NOTE,
    }
    if metadata:
        result["metadata"] = metadata

    # Ignore DC (index 0) when locating a peak.
    if power.size <= 1 or band_power <= ENERGY_EPS or float(np.max(power[1:])) <= ENERGY_EPS:
        result["dominant_frequency_hz"] = 0.0
        result["period_seconds"] = None
        result["temporal_wavelength_seconds"] = None
        result["spectral_centroid_hz"] = 0.0
        result["peak_note"] = (
            "No spectral peak: energy after linear detrend and Hann window is near zero."
        )
        return result

    peak_idx = 1 + int(np.argmax(power[1:]))
    dominant = float(freqs[peak_idx])
    period = (1.0 / dominant) if dominant > 0.0 else None
    pos_power = power[1:]
    pos_freqs = freqs[1:]
    centroid = float(np.sum(pos_freqs * pos_power) / np.sum(pos_power))

    result["dominant_frequency_hz"] = dominant
    result["period_seconds"] = period
    result["temporal_wavelength_seconds"] = period
    result["spectral_centroid_hz"] = centroid
    # The first positive bin is fs/n, the Rayleigh limit of this window.
    if peak_idx == 1:
        result["peak_note"] = (
            "Dominant frequency is at the first positive FFT bin (fs/n), "
            "the resolution limit of this window. It may be a trend residual "
            "rather than a periodic cycle."
        )
    return result
