"""Small integer-interval primitives, not a replacement for MindIE accounting.

merge_intervals, union_length and subtract_length are copied from:
https://github.com/mindie-agent/profiler/blob/be418c78f8101b708757276c4ac161e849c668cb/mindie_profiler/accounting.py
The independent Type-7 projection below is NOT MindIE's percentile function.

MIT License
Copyright (c) 2026 vllm-ascend-workspace

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
"""
from __future__ import annotations

from fractions import Fraction
from typing import Sequence

Interval = tuple[int, int]


def merge_intervals(intervals: Sequence[Interval]) -> list[Interval]:
    ordered = sorted((left, right) for left, right in intervals if right > left)
    if not ordered:
        return []
    merged: list[Interval] = [ordered[0]]
    for left, right in ordered[1:]:
        last_left, last_right = merged[-1]
        if left <= last_right:
            if right > last_right:
                merged[-1] = (last_left, right)
        else:
            merged.append((left, right))
    return merged


def union_length(intervals: Sequence[Interval]) -> int:
    return sum(right - left for left, right in merge_intervals(intervals))


def subtract_length(intervals: Sequence[Interval], cover: Sequence[Interval]) -> int:
    """Length of intervals not covered by cover (both merged here)."""
    uncovered = merge_intervals(intervals)
    covered = merge_intervals(cover)
    if not uncovered or not covered:
        return union_length(uncovered)
    total = 0
    cover_idx = 0
    for left, right in uncovered:
        cursor = left
        while cover_idx < len(covered) and covered[cover_idx][1] <= cursor:
            cover_idx += 1
        probe = cover_idx
        while probe < len(covered) and cursor < right:
            cover_left, cover_right = covered[probe]
            if cover_right <= cursor:
                probe += 1
                continue
            if cover_left >= right:
                break
            if cover_left > cursor:
                total += min(cover_left, right) - cursor
            cursor = max(cursor, cover_right)
            if cursor >= right:
                break
            probe += 1
        if cursor < right:
            total += right - cursor
        cover_idx = probe
    return max(0, total)


def type7(values: Sequence[int], probability: Fraction | float) -> int | float | None:
    """Hyndman-Fan Type 7, integer-exact until final fractional presentation.

    Integral results stay int, including values above IEEE-754's exact range.
    Fractions are only converted after subtracting adjacent integer samples.
    """
    if not values:
        return None
    p = Fraction(str(probability)) if not isinstance(probability, Fraction) else probability
    if not 0 <= p <= 1:
        raise ValueError("probability must be in [0, 1]")
    ordered = sorted(values)
    index = (len(ordered) - 1) * p
    lower = index.numerator // index.denominator
    fraction = index - lower
    result = Fraction(ordered[lower])
    if fraction:
        result += fraction * (ordered[lower + 1] - ordered[lower])
    return result.numerator if result.denominator == 1 else float(result)


def distribution(values: Sequence[int]) -> dict:
    """Full-call population only; no clipped calls belong here."""
    return {
        "method": "Type7", "count": len(values),
        "min_ns": min(values) if values else None,
        "p50_ns": type7(values, Fraction(1, 2)),
        "p90_ns": type7(values, Fraction(9, 10)),
        "p95_ns": type7(values, Fraction(95, 100)),
        "p99_ns": type7(values, Fraction(99, 100)),
        "max_ns": max(values) if values else None,
    }
