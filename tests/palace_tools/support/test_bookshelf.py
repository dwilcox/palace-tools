from __future__ import annotations

import datetime
from typing import Any

from palace.opds.opds2 import PublicationFeed

from palace.tools.support.bookshelf import ShelfStatus, summarize_bookshelf
from palace.tools.support.formatting import (
    human_bytes,
    human_duration,
    mask_barcode,
    status_detail,
)


def test_summary_orders_loans_then_ready_then_waiting(
    bookshelf_feed: dict[str, Any],
) -> None:
    items = summarize_bookshelf(PublicationFeed.model_validate(bookshelf_feed))

    assert [(i.title, i.status) for i in items] == [
        ("LCP Audiobook Loan", ShelfStatus.LOAN),
        ("Adobe eBook Loan", ShelfStatus.LOAN),
        ("Ready Hold", ShelfStatus.HOLD_READY),
        ("Waiting Hold", ShelfStatus.HOLD),
    ]


def test_lcp_audiobook_loan(bookshelf_feed: dict[str, Any]) -> None:
    [item] = [
        i
        for i in summarize_bookshelf(PublicationFeed.model_validate(bookshelf_feed))
        if i.title == "LCP Audiobook Loan"
    ]

    assert item.medium == "Audiobook"
    assert item.authors == "A. Writer"
    assert item.cover_url == "https://covers.example.com/thumb.jpg"
    assert item.can_return
    assert item.until == datetime.datetime(2027, 1, 5, 12, tzinfo=datetime.UTC)
    assert status_detail(item) == "Due back Jan 5, 2027"
    [option] = item.fulfillment
    assert option.label == "LCP audiobook with LCP DRM"
    assert item.checkable_fulfillment == option


def test_ebook_loan_is_not_checkable(bookshelf_feed: dict[str, Any]) -> None:
    [item] = [
        i
        for i in summarize_bookshelf(PublicationFeed.model_validate(bookshelf_feed))
        if i.title == "Adobe eBook Loan"
    ]

    assert item.medium == "eBook"
    assert item.fulfillment[0].label == "EPUB with Adobe DRM"
    assert item.checkable_fulfillment is None
    assert not item.can_return


def test_hold_details(bookshelf_feed: dict[str, Any]) -> None:
    items = {
        i.title: i
        for i in summarize_bookshelf(PublicationFeed.model_validate(bookshelf_feed))
    }

    assert status_detail(items["Waiting Hold"]) == "Number 3 of 12 in line"
    assert status_detail(items["Ready Hold"]) == "Ready to borrow now"
    assert items["Waiting Hold"].fulfillment == []


def test_formatting_helpers() -> None:
    assert human_duration(41_520) == "11h 32m"
    assert human_duration(245) == "4m 05s"
    assert human_duration(0) == "0s"
    assert human_bytes(512) == "512 bytes"
    assert human_bytes(3 * 1024 * 1024) == "3.0 MB"
    assert mask_barcode(" 23333012345678 ") == "••••••••••5678"
    assert mask_barcode("123") == "•••"
