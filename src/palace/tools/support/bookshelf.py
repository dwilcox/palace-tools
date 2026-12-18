"""Turn a patron's bookshelf feed into rows a person can read."""

from __future__ import annotations

import datetime
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from palace.opds.opds2 import (
    AcquisitionObject,
    AvailabilityState,
    Link,
    Publication,
    PublicationFeed,
)

from palace.tools.constants import (
    LCP_AUDIOBOOK_TYPE,
    OPDS_ACQ_OPEN_ACCESS_REL,
    OPDS_ACQ_STANDARD_REL,
    OPDS_REVOKE_REL,
)

AUDIOBOOK_MANIFEST_TYPE = "application/audiobook+json"
LCP_LICENSE_TYPE = "application/vnd.readium.lcp.license.v1.0+json"

_ACQUISITION_RELS = {OPDS_ACQ_STANDARD_REL, OPDS_ACQ_OPEN_ACCESS_REL}

# Media types in a fulfillment chain, in words. Anything not listed is shown
# as its raw media type, which is still useful to pass to engineering.
_TYPE_NAMES = {
    "application/epub+zip": "EPUB",
    "application/pdf": "PDF",
    "application/vnd.adobe.adept+xml": "Adobe DRM",
    LCP_LICENSE_TYPE: "LCP DRM",
    LCP_AUDIOBOOK_TYPE: "LCP audiobook",
    AUDIOBOOK_MANIFEST_TYPE: "Audiobook",
    "application/vnd.librarysimplified.findaway.license+json": "Findaway audiobook",
    "application/vnd.librarysimplified.bearer-token+json": "Token-protected download",
    "application/vnd.overdrive.circulation.api+json;profile=audiobook": "OverDrive audiobook",
    "application/vnd.overdrive.circulation.api+json;profile=ebook": "OverDrive eBook",
    "application/kepub+zip": "Kobo EPUB",
    "text/html;profile=http://librarysimplified.org/terms/profiles/streaming-media": "Streaming",
}


class ShelfStatus(StrEnum):
    LOAN = "On loan"
    HOLD_READY = "Hold ready to borrow"
    HOLD = "On hold"


@dataclass(frozen=True)
class FulfillmentOption:
    """One way the patron's app can open the book."""

    href: str
    type_chain: Sequence[str]  # Outermost type first.
    cancellable: bool | None

    @property
    def label(self) -> str:
        names = [_TYPE_NAMES.get(t, t) for t in self.type_chain]
        # "LCP DRM -> LCP audiobook" reads better as just the innermost thing
        # plus the DRM, so name the content first.
        return " with ".join(reversed(names)) if len(names) > 1 else names[0]

    @property
    def is_checkable_audiobook(self) -> bool:
        """Can the audiobook checker fetch a manifest through this option?"""
        return LCP_AUDIOBOOK_TYPE in self.type_chain or (
            AUDIOBOOK_MANIFEST_TYPE in self.type_chain
            and LCP_LICENSE_TYPE not in self.type_chain
        )


@dataclass(frozen=True)
class ShelfItem:
    title: str
    authors: str
    identifier: str | None
    medium: str  # "Audiobook", "eBook", ...
    status: ShelfStatus
    since: datetime.datetime | None
    until: datetime.datetime | None
    hold_position: int | None
    hold_total: int | None
    cover_url: str | None
    fulfillment: Sequence[FulfillmentOption]
    can_return: bool

    @property
    def checkable_fulfillment(self) -> FulfillmentOption | None:
        return next((f for f in self.fulfillment if f.is_checkable_audiobook), None)


def summarize_bookshelf(feed: PublicationFeed) -> list[ShelfItem]:
    """Loans first, then holds that are ready, then other holds."""
    items = [_shelf_item(pub) for pub in feed.publications]
    order = list(ShelfStatus)
    return sorted(items, key=lambda i: order.index(i.status))


def acquisition_links(publication: Publication) -> list[Link]:
    return [
        link for link in publication.links if _ACQUISITION_RELS.intersection(link.rels)
    ]


def _shelf_item(pub: Publication) -> ShelfItem:
    links = acquisition_links(pub)
    borrow_links = [
        link
        for link in pub.links
        if "http://opds-spec.org/acquisition/borrow" in link.rels
    ]
    # Availability and hold details live on the loan's acquisition link, or on
    # the borrow link while the book is on hold.
    sources = links or borrow_links
    availability = (
        sources[0].properties.availability if sources else pub.metadata.availability
    )
    holds = sources[0].properties.holds if sources else None

    if links:
        status = ShelfStatus.LOAN
    elif availability.state == AvailabilityState.ready:
        status = ShelfStatus.HOLD_READY
    else:
        status = ShelfStatus.HOLD

    return ShelfItem(
        title=str(pub.metadata.title),
        authors=", ".join(str(a.name) for a in pub.metadata.authors),
        identifier=pub.metadata.identifier,
        medium=_medium(pub.metadata.type),
        status=status,
        since=availability.since,
        until=availability.until,
        hold_position=holds.position if holds else None,
        hold_total=holds.total if holds else None,
        cover_url=_cover_url(pub),
        fulfillment=[_fulfillment(link) for link in links],
        can_return=any(OPDS_REVOKE_REL in link.rels for link in pub.links),
    )


def _fulfillment(link: Link) -> FulfillmentOption:
    chain = [link.type] if link.type else []
    indirect: Sequence[AcquisitionObject] = link.properties.indirect_acquisition
    # Follow the first branch of the indirect acquisition tree.
    while indirect:
        chain.append(indirect[0].type)
        indirect = indirect[0].children
    actions = link.properties.actions
    return FulfillmentOption(
        href=str(link.href),
        type_chain=chain or ["unknown"],
        cancellable=actions.cancellable if actions else None,
    )


def _medium(schema_type: str | None) -> str:
    if not schema_type:
        return "Unknown"
    name = schema_type.rstrip("/").rsplit("/", 1)[-1]
    return {"Audiobook": "Audiobook", "EBook": "eBook", "Book": "eBook"}.get(name, name)


def _cover_url(pub: Publication) -> str | None:
    images = list(pub.images)
    if not images:
        return None
    # Prefer a thumbnail-sized image, if one is marked.
    for image in images:
        if "http://opds-spec.org/image/thumbnail" in image.rels:
            return str(image.href)
    return str(images[0].href)
