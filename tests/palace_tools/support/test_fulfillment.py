from __future__ import annotations

import io
import json
import zipfile
from typing import Any

import httpx
import pytest
import respx

from palace.tools.constants import LCP_AUDIOBOOK_TYPE
from palace.tools.support.bookshelf import AUDIOBOOK_MANIFEST_TYPE, LCP_LICENSE_TYPE
from palace.tools.support.fulfillment import (
    FulfillmentError,
    clean_fulfillment_url,
    fetch_manifest_for_loan,
)

FULFILL_URL = "https://cm.example.com/fulfill/1"
BOOK_URL = "https://storage.example.com/book.lcpau"
AUTH = {"Authorization": "Bearer patron-token"}
MANIFEST = json.dumps({"readingOrder": [], "metadata": {"title": "T"}}).encode()


def lcp_license(publication_url: str = BOOK_URL) -> dict[str, Any]:
    b64 = "AAAA"
    return {
        "id": "license-1",
        "issued": "2026-12-01T00:00:00Z",
        "provider": "https://provider.example.com",
        "encryption": {
            "profile": "http://readium.org/lcp/profile-1.0",
            "content_key": {"algorithm": "aes", "encrypted_value": b64},
            "user_key": {"algorithm": "sha256", "text_hint": "PIN", "key_check": b64},
        },
        "links": [
            {"rel": "hint", "href": "https://provider.example.com/hint"},
            {"rel": "publication", "href": publication_url, "type": LCP_AUDIOBOOK_TYPE},
        ],
        "signature": {"algorithm": "rsa", "certificate": b64, "value": b64},
    }


def audiobook_zip(padding: int = 2_000_000) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        # The audio comes first, as in real packages, so the manifest is at the end.
        zf.writestr("audio/track1.mp3", b"\0" * padding)
        zf.writestr("manifest.json", MANIFEST)
    return buffer.getvalue()


def ranged(body: bytes, ranges_seen: list[str]) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        header = request.headers.get("Range")
        if header is None:
            return httpx.Response(200, content=body)
        ranges_seen.append(header)
        start_s, end_s = header.removeprefix("bytes=").split("-")
        start, end = int(start_s), min(int(end_s), len(body) - 1)
        return httpx.Response(
            206,
            content=body[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(body)}"},
        )

    return handler


@respx.mock
async def test_lcp_manifest_is_read_without_downloading_the_book() -> None:
    book = audiobook_zip()
    ranges: list[str] = []
    fulfill = respx.get(FULFILL_URL).respond(
        200, json=lcp_license(), headers={"Content-Type": LCP_LICENSE_TYPE}
    )
    respx.get(BOOK_URL).mock(side_effect=ranged(book, ranges))

    fetched = await fetch_manifest_for_loan(FULFILL_URL, AUTH)

    assert fetched.content == MANIFEST
    assert fulfill.calls.last.request.headers["Authorization"] == AUTH["Authorization"]
    assert fetched.audiobook_size == len(book)
    assert 0 < fetched.bytes_downloaded < len(book) / 4
    assert all("Authorization" not in c.request.headers for c in respx.calls[1:])


@respx.mock
async def test_lcp_manifest_falls_back_to_full_download() -> None:
    book = audiobook_zip(padding=10_000)
    respx.get(FULFILL_URL).respond(200, json=lcp_license())
    respx.get(BOOK_URL).respond(200, content=book)  # Ignores Range.

    fetched = await fetch_manifest_for_loan(FULFILL_URL, AUTH)

    assert fetched.content == MANIFEST
    assert fetched.bytes_downloaded == len(book)
    assert "whole" in fetched.source


@respx.mock
async def test_open_audiobook_manifest_is_used_directly() -> None:
    respx.get(FULFILL_URL).respond(
        200, content=MANIFEST, headers={"Content-Type": AUDIOBOOK_MANIFEST_TYPE}
    )

    fetched = await fetch_manifest_for_loan(FULFILL_URL, AUTH)

    assert fetched.content == MANIFEST
    assert fetched.bytes_downloaded == 0


@respx.mock
async def test_refused_loan_explains_itself() -> None:
    respx.get(FULFILL_URL).respond(401, json={"title": "Invalid credentials"})

    with pytest.raises(FulfillmentError) as error:
        await fetch_manifest_for_loan(FULFILL_URL, AUTH)

    assert "refused" in error.value.plain
    assert "HTTP 401" in error.value.technical


@respx.mock
async def test_unsupported_type_explains_itself() -> None:
    respx.get(FULFILL_URL).respond(
        200,
        content=b"<xml/>",
        headers={"Content-Type": "application/vnd.adobe.adept+xml"},
    )

    with pytest.raises(FulfillmentError) as error:
        await fetch_manifest_for_loan(FULFILL_URL, AUTH)

    assert "can read yet" in error.value.plain
    assert "adobe" in error.value.technical


@respx.mock
async def test_zip_without_manifest_explains_itself() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("audio/track1.mp3", b"\0" * 100)
    respx.get(FULFILL_URL).respond(200, json=lcp_license())
    respx.get(BOOK_URL).mock(side_effect=ranged(buffer.getvalue(), []))

    with pytest.raises(FulfillmentError) as error:
        await fetch_manifest_for_loan(FULFILL_URL, AUTH)

    assert "no manifest.json" in error.value.plain


@pytest.mark.parametrize(
    "pasted, expected",
    [
        (FULFILL_URL, FULFILL_URL),
        (f"  {FULFILL_URL}\n", FULFILL_URL),
        # What the bookshelf's details box used to put on the clipboard.
        (
            f"{FULFILL_URL}\n{LCP_LICENSE_TYPE} → {LCP_AUDIOBOOK_TYPE}",
            FULFILL_URL,
        ),
        (f"{FULFILL_URL} {LCP_LICENSE_TYPE} → {LCP_AUDIOBOOK_TYPE}", FULFILL_URL),
        (f"<{FULFILL_URL}>", FULFILL_URL),
        ("", None),
        ("   ", None),
        ("cm.example.com/fulfill/1", None),
        ("ftp://cm.example.com/fulfill/1", None),
        ("https://", None),
        ("not a url", None),
    ],
)
def test_clean_fulfillment_url(pasted: str, expected: str | None) -> None:
    assert clean_fulfillment_url(pasted) == expected
