# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2025-2026 Gord Tulloch

"""Histogram and midtones-transfer stretch of the Imaging preview (IMG-190, IMG-240).

The model is Siril's Histogram Transformation: a *shadows* (black) point, a *highlights* (white) point
and a *midtones* balance, all on a 0..1 scale of the camera's full range, and an autostretch that
derives them from the frame's median and noise. Plain numpy, no Qt: it only ever makes the 8-bit
preview and never changes a frame.

A frame is first :func:`prepare`\\ d into 16-bit levels with one 65536-bin histogram per channel. After
that a new stretch is a table lookup, and the histogram of the stretched picture is derived from the
input histogram without reading a pixel again.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

LEVELS = 65536
MAX_LEVEL = LEVELS - 1

#: Siril's autostretch: shadows sit this many normalised median absolute deviations below the median.
SHADOWS_SIGMA = 2.8
#: The stretch slider's starting place, and the strength of Autostretch.
DEFAULT_STRETCH_LEVEL = 48
#: The stretch slider's ends, as the brightness (0..1) the sky background is brought to.
MIN_BACKGROUND, MAX_BACKGROUND = 0.02, 0.50


@dataclass(frozen=True)
class StretchParams:
    """One channel's stretch. The default is linear: the data shown as it is."""

    shadows: float = 0.0
    midtones: float = 0.5
    highlights: float = 1.0


@dataclass(frozen=True)
class Source:
    """A frame ready to stretch: 16-bit levels, ``(channels, 65536)`` histograms and the raw value
    that level 65535 stands for."""

    levels: np.ndarray
    histograms: np.ndarray
    full_scale: float
    linked: bool = False        # autostretch the channels together: the colours are already calibrated


def prepare(data: np.ndarray) -> Source:
    """*data* (``(h, w)`` or ``(h, w, 3)``) as 16-bit levels of its type's full range."""
    data = np.asarray(data)
    if data.dtype == np.uint16:
        levels, full = data, float(MAX_LEVEL)
    elif data.dtype == np.uint8:
        levels, full = data.astype(np.uint16) * 257, 255.0
    else:
        clean = np.nan_to_num(data.astype(np.float32), posinf=0.0, neginf=0.0)
        peak = float(clean.max()) if clean.size else 0.0
        unit = np.issubdtype(data.dtype, np.floating) and peak <= 1.0
        full = 1.0 if unit else max(float(MAX_LEVEL), peak)
        levels = np.clip(clean * (MAX_LEVEL / full), 0, MAX_LEVEL).astype(np.uint16)
    planes = [levels] if levels.ndim == 2 else [levels[..., i] for i in range(levels.shape[2])]
    histograms = np.stack([np.bincount(p.ravel(), minlength=LEVELS) for p in planes])
    return Source(levels, histograms, full)


def mtf(midtones: float, x):
    """The midtones transfer function: 0 stays 0, 1 stays 1 and *midtones* becomes one half."""
    x = np.clip(x, 0.0, 1.0)
    m = min(max(float(midtones), 1e-6), 1.0 - 1e-6)
    return ((m - 1.0) * x) / ((2.0 * m - 1.0) * x - m)


def statistics(histogram: np.ndarray) -> dict[str, float]:
    """Median, mean, noise (normalised median absolute deviation), minimum and maximum, on 0..1."""
    total = int(histogram.sum())
    if not total:
        return {"median": 0.0, "mean": 0.0, "noise": 0.0, "min": 0.0, "max": 0.0}
    present = np.flatnonzero(histogram)
    counts = histogram[present]
    half = total / 2.0
    median = present[np.searchsorted(np.cumsum(counts), half)]
    deviation = np.abs(present - median)
    order = np.argsort(deviation, kind="stable")
    mad = deviation[order][np.searchsorted(np.cumsum(counts[order]), half)]
    return {
        "median": float(median) / MAX_LEVEL,
        "mean": float(np.dot(present, counts)) / total / MAX_LEVEL,
        "noise": 1.4826 * float(mad) / MAX_LEVEL,
        "min": float(present[0]) / MAX_LEVEL,
        "max": float(present[-1]) / MAX_LEVEL,
    }


def background_for(level: int) -> float:
    """The background brightness the stretch slider's *level* (0..100) asks for. Even steps of
    brightness, so every part of the slider has a visible effect."""
    fraction = max(0, min(100, level)) / 100.0
    return MIN_BACKGROUND + fraction * (MAX_BACKGROUND - MIN_BACKGROUND)


def autostretch(histograms: np.ndarray, level: int, linked: bool = False) -> list[StretchParams]:
    """Siril's autostretch, one :class:`StretchParams` per channel. Unlinked channels are each
    stretched on their own, which balances a colour camera's background; linked keeps its colour."""
    if linked and len(histograms) > 1:
        return [autostretch(histograms.sum(axis=0, keepdims=True), level)[0]] * len(histograms)
    target = background_for(level)
    result = []
    for histogram in histograms:
        stats = statistics(histogram)
        noise = stats["noise"]
        shadows = min(max(stats["median"] - SHADOWS_SIGMA * noise, 0.0), 0.999) if noise else 0.0
        above = (stats["median"] - shadows) / (1.0 - shadows)
        midtones = float(mtf(target, above)) if 0.0 < above < 1.0 else 0.5
        result.append(StretchParams(shadows, midtones, 1.0))
    return result


def lookup_table(params: StretchParams) -> np.ndarray:
    """The 8-bit display value of each of the 65536 input levels."""
    x = np.linspace(0.0, 1.0, LEVELS)
    span = max(params.highlights - params.shadows, 1.0 / MAX_LEVEL)
    return np.round(mtf(params.midtones, (x - params.shadows) / span) * 255).astype(np.uint8)


def render(source: Source, params: list[StretchParams]) -> np.ndarray:
    """The 8-bit preview of *source*, the same shape as its levels."""
    if source.levels.ndim == 2:
        return lookup_table(params[0])[source.levels]
    return np.stack([lookup_table(params[i])[source.levels[..., i]]
                     for i in range(source.levels.shape[2])], axis=-1)


def output_histogram(histogram: np.ndarray, params: StretchParams) -> np.ndarray:
    """The 256-bin histogram of one channel after stretching."""
    return np.bincount(lookup_table(params), weights=histogram, minlength=256)


def rebin(histogram: np.ndarray, low: float, high: float, bins: int) -> np.ndarray:
    """The counts between *low* and *high* (0..1 of *histogram*'s range) in *bins* equal steps,
    for drawing a zoomed histogram at any width."""
    size = len(histogram)
    edges = np.linspace(low, high, bins + 1) * size
    cumulative = np.concatenate([[0.0], np.cumsum(histogram, dtype=np.float64)])
    return np.diff(np.interp(edges, np.arange(size + 1), cumulative))


def clipped_percent(histogram: np.ndarray, params: StretchParams) -> tuple[float, float]:
    """Percentage of pixels made pure black by the shadows point and pure white by the highlights point."""
    total = histogram.sum()
    if not total:
        return 0.0, 0.0
    low = int(np.ceil(params.shadows * MAX_LEVEL))
    high = int(np.floor(params.highlights * MAX_LEVEL))
    black = histogram[:low].sum() if params.shadows > 0 else 0
    white = histogram[high + 1:].sum() if params.highlights < 1 else 0
    return 100.0 * float(black) / float(total), 100.0 * float(white) / float(total)
