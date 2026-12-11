"""Adverse volatility detection on completed one-second reference candles."""

import math
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

FRESH_SECONDS = 5
SOURCE = "Volatility cash-out"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    enabled: bool = False
    short_seconds: int = Field(default=10, ge=3, le=60)
    baseline_seconds: int = Field(default=120, ge=30, le=900)
    spike_multiplier: float = Field(default=3, gt=1, le=20)
    adverse_bps: float = Field(default=8, gt=0, le=500)
    confirmation: int = Field(default=2, ge=2, le=5)


@dataclass(frozen=True)
class Reading:
    stamp: int | None = None
    ratio: float | None = None
    adverse_bps: float | None = None
    count: int = 0
    reason: str = "Waiting for fresh reference prices"


def assess(history, side, now, settings, started):
    # The timestamp labels the start of a one-second bucket. Ignore the current bucket.
    latest = next((stamp for stamp in range(math.floor(now) - 1, math.floor(now - FRESH_SECONDS), -1)
                   if stamp in history), None)
    if latest is None:
        return Reading()
    if latest < started:
        return Reading(stamp=latest, reason="Waiting for a completed observation after monitoring began")

    direction = -1 if side == "UP" else 1
    closes = {}
    earliest = latest - settings.short_seconds - settings.baseline_seconds - settings.confirmation + 1
    for stamp in range(earliest, latest + 1):
        if stamp in history:
            price = float(history[stamp]["close"])
            if math.isfinite(price) and price > 0:
                closes[stamp] = price
    returns = {stamp: math.log(price) - math.log(closes[stamp - 1])
               for stamp, price in closes.items() if stamp - 1 in closes}

    count, ratio, adverse = 0, None, None
    step_bps = settings.adverse_bps / settings.short_seconds
    for stamp in range(latest, max(latest - settings.confirmation, math.ceil(started) - 1), -1):
        start = stamp - settings.short_seconds
        short = [returns[t] for t in range(start + 1, stamp + 1) if t in returns]
        baseline = [returns[t] for t in range(start - settings.baseline_seconds + 1, start + 1) if t in returns]
        if len(short) < settings.short_seconds or len(baseline) * 5 < settings.baseline_seconds * 4:
            break
        base_variance = sum(move * move for move in baseline) / len(baseline)
        if base_variance <= 0:
            break
        sample_ratio = math.sqrt(sum(move * move for move in short) / len(short) / base_variance)
        sample_adverse = direction * (closes[stamp] / closes[start] - 1) * 10_000
        if not math.isfinite(sample_ratio) or not math.isfinite(sample_adverse):
            break
        if stamp == latest:
            ratio, adverse = sample_ratio, sample_adverse
        # A single adverse print cannot keep confirming as it ages in overlapping windows.
        if (sample_ratio < settings.spike_multiplier or sample_adverse < settings.adverse_bps
                or direction * (closes[stamp] / closes[stamp - 1] - 1) * 10_000 < step_bps):
            break
        count += 1
    reason = "Waiting for sufficient reference history" if ratio is None else "Watching for a confirmed adverse spike"
    return Reading(latest, ratio, adverse, count, reason)
