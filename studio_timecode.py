"""Locate a frame in an in-memory cut review CSV."""

import csv
import io
import math
from collections.abc import Sequence


def _finite(value):
    return (isinstance(value, int) and not isinstance(value, bool)) or (
        isinstance(value, float) and math.isfinite(value)
    )


def _parse_frame(tick, row):
    if None in row or None in row.values():
        raise ValueError("Row width does not match the header")
    if not row["tick"].isdecimal() or int(row["tick"]) != tick:
        raise ValueError("Ticks must be consecutive integers starting at zero")
    x, north = float(row["x"]), float(row["north"])
    if not math.isfinite(x) or not math.isfinite(north):
        raise ValueError("Coordinates must be finite")
    return row, x, north


def _read_frames(csv_text):
    if not isinstance(csv_text, str) or not csv_text:
        raise ValueError("Expected CSV text")

    reader = csv.DictReader(io.StringIO(csv_text, newline=""), strict=True)
    try:
        headers = reader.fieldnames or []
        if not {"tick", "x", "north"}.issubset(headers) or len(headers) != len(set(headers)):
            raise ValueError("Expected unique columns including tick, x and north")

        frames = [_parse_frame(tick, row) for tick, row in enumerate(reader)]
    except csv.Error as exc:
        raise ValueError("Malformed CSV") from exc

    if not frames:
        raise ValueError("Expected at least one frame")
    return frames


def locate(csv_text, seconds, fps, origin, scale):
    """Return the original row, screen position and tick anchor at the given time."""
    if isinstance(fps, bool) or not isinstance(fps, int) or fps <= 0:
        raise ValueError("Expected a positive integer frame rate")
    if not _finite(seconds) or seconds < 0:
        raise ValueError("Expected a finite nonnegative time")
    if (
        not isinstance(origin, Sequence)
        or isinstance(origin, (bytes, bytearray))
        or len(origin) != 2
        or not all(_finite(value) for value in origin)
    ):
        raise ValueError("Expected two finite origin coordinates")
    if not _finite(scale):
        raise ValueError("Expected a finite scale")

    frames = _read_frames(csv_text)
    end = len(frames) / fps
    if seconds > end:
        raise ValueError("Time exceeds the cut duration")
    tick = len(frames) - 1 if seconds == end else math.floor(seconds * fps)
    # A time just below the end can round up during multiplication.
    tick = min(tick, len(frames) - 1)
    # A frame timestamp generated as index / fps must seek back to index.
    # Compare adjacent boundaries directly, preserving times just before a cut.
    if tick + 1 < len(frames) and seconds >= (tick + 1) / fps:
        tick += 1
    elif tick > 0 and seconds < tick / fps:
        tick -= 1
    row, x, north = frames[tick]
    return row, (origin[0] + scale * x, origin[1] - scale * north), f"#tick={tick}"
