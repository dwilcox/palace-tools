from __future__ import annotations

from typing import Any

import pytest

from palace.tools.constants import (
    LCP_AUDIOBOOK_TYPE,
    OPDS_ACQ_STANDARD_REL,
    OPDS_REVOKE_REL,
)
from palace.tools.support.bookshelf import LCP_LICENSE_TYPE

AUDIOBOOK_TYPE = "http://schema.org/Audiobook"
EBOOK_TYPE = "http://schema.org/Book"


def publication(
    title: str,
    links: list[dict[str, Any]],
    *,
    schema_type: str = AUDIOBOOK_TYPE,
    images: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "metadata": {
            "@type": schema_type,
            "title": title,
            "identifier": f"urn:isbn:{abs(hash(title)) % 10**13:013d}",
            "author": [{"name": "A. Writer"}],
        },
        "images": images
        or [{"href": "https://covers.example.com/cover.jpg", "type": "image/jpeg"}],
        "links": links,
    }


@pytest.fixture()
def bookshelf_feed() -> dict[str, Any]:
    return {
        "metadata": {"title": "Bookshelf"},
        "links": [{"rel": "self", "href": "https://cm.example.com/loans/"}],
        "publications": [
            publication(
                "Waiting Hold",
                [
                    {
                        "rel": "http://opds-spec.org/acquisition/borrow",
                        "href": "https://cm.example.com/borrow/3",
                        "type": "application/opds-publication+json",
                        "properties": {
                            "availability": {"state": "reserved"},
                            "holds": {"position": 3, "total": 12},
                        },
                    }
                ],
            ),
            publication(
                "LCP Audiobook Loan",
                [
                    {
                        "rel": OPDS_ACQ_STANDARD_REL,
                        "href": "https://cm.example.com/fulfill/1",
                        "type": LCP_LICENSE_TYPE,
                        "properties": {
                            "availability": {
                                "state": "ready",
                                "until": "2027-01-05T12:00:00+00:00",
                            },
                            "indirectAcquisition": [{"type": LCP_AUDIOBOOK_TYPE}],
                        },
                    },
                    {"rel": OPDS_REVOKE_REL, "href": "https://cm.example.com/revoke/1"},
                ],
                images=[
                    {
                        "href": "https://covers.example.com/big.jpg",
                        "type": "image/jpeg",
                    },
                    {
                        "href": "https://covers.example.com/thumb.jpg",
                        "type": "image/jpeg",
                        "rel": "http://opds-spec.org/image/thumbnail",
                    },
                ],
            ),
            publication(
                "Adobe eBook Loan",
                [
                    {
                        "rel": OPDS_ACQ_STANDARD_REL,
                        "href": "https://cm.example.com/fulfill/2",
                        "type": "application/vnd.adobe.adept+xml",
                        "properties": {
                            "indirectAcquisition": [{"type": "application/epub+zip"}]
                        },
                    }
                ],
                schema_type=EBOOK_TYPE,
            ),
            publication(
                "Ready Hold",
                [
                    {
                        "rel": "http://opds-spec.org/acquisition/borrow",
                        "href": "https://cm.example.com/borrow/4",
                        "type": "application/opds-publication+json",
                        "properties": {"availability": {"state": "ready"}},
                    }
                ],
            ),
        ],
    }
