"""Wording shared by the support app's screens."""

from __future__ import annotations

import datetime

from palace.tools.support.bookshelf import ShelfItem, ShelfStatus


def human_duration(seconds: int | float) -> str:
    """11h 32m, 4m 05s, 0s."""
    seconds = int(round(seconds))
    sign = "-" if seconds < 0 else ""
    hours, rest = divmod(abs(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{sign}{hours}h {minutes:02d}m"
    if minutes:
        return f"{sign}{minutes}m {secs:02d}s"
    return f"{sign}{secs}s"


def clock(seconds: int | float) -> str:
    """A position in the book, as H:MM:SS."""
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}"


def human_bytes(count: int) -> str:
    size = float(count)
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError("unreachable")


def human_date(when: datetime.datetime | None) -> str | None:
    if when is None:
        return None
    return f"{when:%b} {when.day}, {when.year}"


def mask_barcode(barcode: str) -> str:
    """Enough of a barcode to recognize it on screen, not to reuse it."""
    barcode = barcode.strip()
    if len(barcode) <= 4:
        return "•" * len(barcode)
    return "•" * (len(barcode) - 4) + barcode[-4:]


def status_detail(item: ShelfItem) -> str:
    """The one line under a title that says where the patron stands."""
    match item.status:
        case ShelfStatus.LOAN:
            due = human_date(item.until)
            return f"Due back {due}" if due else "No due date given"
        case ShelfStatus.HOLD_READY:
            until = human_date(item.until)
            return f"Ready to borrow until {until}" if until else "Ready to borrow now"
        case ShelfStatus.HOLD:
            if item.hold_position is not None and item.hold_total:
                return f"Number {item.hold_position} of {item.hold_total} in line"
            if item.hold_position is not None:
                return f"Number {item.hold_position} in line"
            return "Waiting in line"
    raise AssertionError(f"Unhandled status {item.status}")
