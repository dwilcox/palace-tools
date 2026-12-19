"""Make sense of an OverDrive collection downloaded with ``download-feed overdrive``.

The file is a JSON array of products, each with the availability documents
the harvest attached to it. This answers the questions ``overdrive_feed_analyzer``
answers (copies per account, shared and unshared, lists of identifiers), and
explains which copies the Palace Manager counts for each collection.

Nothing here knows about Streamlit: the support app's OverDrive page draws it.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

# OverDrive's account ID for the main (consortium) collection. Advantage
# accounts have their own numeric IDs.
MAIN_ACCOUNT_ID = -1

# The only OverDrive formats the Palace Manager offers patrons, and what
# they are. Anything else (Kindle, magazines, video, MP3 downloads ...) is
# ignored when it imports a title.
PALACE_FORMATS = {
    "ebook-overdrive": "eBook",
    "audiobook-overdrive": "audiobook",
}


@dataclass(frozen=True)
class AccountCopies:
    """One account's entry in a title's availability document."""

    account_id: int
    owned: int
    available: int
    shared: bool


def counts_in(account: AccountCopies, collection_account: int) -> bool:
    """Whether the Palace Manager counts this account's copies in a collection.

    The same rule the Palace Manager uses: the main collection counts its own
    copies and every Advantage account's shared ones; an Advantage collection
    counts only its own copies that aren't shared, since shared ones are
    already counted in the main collection.
    """
    if collection_account == MAIN_ACCOUNT_ID:
        return account.account_id == MAIN_ACCOUNT_ID or account.shared
    return account.account_id == collection_account and not account.shared


def counted_copies(
    accounts: Iterable[AccountCopies], collection_account: int
) -> tuple[int, int]:
    """(owned, available) as the Palace Manager counts them for a collection."""
    owned = available = 0
    for account in accounts:
        if counts_in(account, collection_account):
            owned += account.owned
            available += account.available
    return owned, available


def account_label(account_id: int, names: dict[int, str] | None = None) -> str:
    if account_id == MAIN_ACCOUNT_ID:
        return "Main collection"
    name = (names or {}).get(account_id)
    label = f"Advantage account {account_id}"
    return f"{label} ({name})" if name else label


def palace_formats(formats: Iterable[str]) -> tuple[str, ...]:
    return tuple(f for f in formats if f in PALACE_FORMATS)


@dataclass(frozen=True)
class Title:
    """One product from the downloaded file, boiled down to what we show."""

    id: str
    title: str
    author: str
    media_type: str
    formats: tuple[str, ...]
    has_availability: bool
    accounts: tuple[AccountCopies, ...]
    copies_owned: int
    copies_available: int
    holds: int

    @property
    def palace_can_lend(self) -> bool:
        return bool(palace_formats(self.formats))

    def counted(self, collection_account: int) -> tuple[int, int]:
        return counted_copies(self.accounts, collection_account)

    def matches_text(self, text: str) -> bool:
        needle = text.strip().casefold()
        return not needle or any(
            needle in field.casefold() for field in (self.title, self.author, self.id)
        )


def accounts_from(availability: dict[str, Any]) -> tuple[AccountCopies, ...]:
    accounts = []
    for account in availability.get("accounts") or []:
        if not isinstance(account, dict) or "id" not in account:
            continue
        accounts.append(
            AccountCopies(
                account_id=int(account["id"]),
                owned=int(account.get("copiesOwned") or 0),
                available=int(account.get("copiesAvailable") or 0),
                shared=bool(account.get("shared", False)),
            )
        )
    return tuple(accounts)


def format_ids(document: dict[str, Any]) -> tuple[str, ...]:
    ids = []
    for fmt in document.get("formats") or []:
        if isinstance(fmt, dict) and fmt.get("id"):
            ids.append(str(fmt["id"]))
    return tuple(ids)


def creator_name(document: dict[str, Any]) -> str:
    creator = document.get("primaryCreator")
    if isinstance(creator, dict) and creator.get("name"):
        return str(creator["name"])
    for creator in document.get("creators") or []:
        if isinstance(creator, dict) and creator.get("name"):
            return str(creator["name"])
    return ""


def title_from_product(product: dict[str, Any]) -> Title:
    metadata = product.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    found = product.get("availabilityV2")
    availability: dict[str, Any] = found if isinstance(found, dict) else {}
    has_availability = bool(availability)
    return Title(
        id=str(product["id"]),
        title=str(product.get("title") or metadata.get("title") or ""),
        author=creator_name(product) or creator_name(metadata),
        media_type=str(product.get("mediaType") or metadata.get("mediaType") or ""),
        formats=format_ids(product) or format_ids(metadata),
        has_availability=has_availability,
        accounts=accounts_from(availability),
        copies_owned=int(availability.get("copiesOwned") or 0),
        copies_available=int(availability.get("copiesAvailable") or 0),
        holds=int(availability.get("numberOfHolds") or 0),
    )


class CollectionFileError(Exception):
    def __init__(self, plain: str, technical: str = "") -> None:
        super().__init__(plain)
        self.plain = plain
        self.technical = technical


@dataclass(frozen=True)
class AccountSummary:
    account_id: int
    titles: int
    owned: int
    available: int
    shared_copies: int
    unshared_copies: int
    titles_only_here: int


@dataclass(frozen=True)
class FormatSummary:
    format: str
    titles: int

    @property
    def palace_can_lend(self) -> bool:
        return self.format in PALACE_FORMATS


@dataclass(frozen=True)
class Collection:
    titles: tuple[Title, ...]
    # Entries in the file, counting a title listed twice twice.
    entries: int

    @property
    def without_availability(self) -> tuple[Title, ...]:
        return tuple(t for t in self.titles if not t.has_availability)

    @property
    def copies_owned(self) -> int:
        return sum(t.copies_owned for t in self.titles)

    @property
    def copies_available(self) -> int:
        return sum(t.copies_available for t in self.titles)

    def account_ids(self) -> list[int]:
        ids = {a.account_id for t in self.titles for a in t.accounts}
        # The main collection first, then Advantage accounts in ID order.
        return sorted(ids, key=lambda i: (i != MAIN_ACCOUNT_ID, i))

    def accounts(self) -> list[AccountSummary]:
        summaries = []
        for account_id in self.account_ids():
            titles = owned = available = shared = unshared = only = 0
            for title in self.titles:
                entries = [a for a in title.accounts if a.account_id == account_id]
                if not entries:
                    continue
                titles += 1
                if all(a.account_id == account_id for a in title.accounts):
                    only += 1
                for entry in entries:
                    owned += entry.owned
                    available += entry.available
                    if entry.shared:
                        shared += entry.owned
                    else:
                        unshared += entry.owned
            summaries.append(
                AccountSummary(
                    account_id, titles, owned, available, shared, unshared, only
                )
            )
        return summaries

    def formats(self) -> list[FormatSummary]:
        counts: dict[str, int] = {}
        for title in self.titles:
            for fmt in set(title.formats):
                counts[fmt] = counts.get(fmt, 0) + 1
        return [
            FormatSummary(fmt, n)
            for fmt, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    def cannot_lend(self) -> tuple[Title, ...]:
        """Titles none of whose formats the Palace Manager offers."""
        return tuple(t for t in self.titles if t.formats and not t.palace_can_lend)


def load_collection(data: bytes) -> Collection:
    """Read a file written by ``download-feed overdrive``."""
    try:
        products = json.loads(data)
    except UnicodeDecodeError as e:
        raise CollectionFileError(
            "That file isn't text. Choose the .json file download-feed wrote.",
            repr(e),
        ) from e
    except json.JSONDecodeError as e:
        raise CollectionFileError(
            "That file isn't complete JSON. If the download was stopped part way, "
            "run it again; a file from a download that failed is still readable.",
            str(e),
        ) from e

    if not isinstance(products, list):
        raise CollectionFileError(
            "That file isn't an OverDrive collection: it should be a list of "
            "titles, as written by download-feed overdrive."
        )

    titles: dict[str, Title] = {}
    for n, product in enumerate(products, start=1):
        if not isinstance(product, dict) or not product.get("id"):
            raise CollectionFileError(
                f"Entry {n} in that file isn't an OverDrive title (it has no id). "
                "Choose a file written by download-feed overdrive.",
                json.dumps(product)[:500],
            )
        title = title_from_product(product)
        # The same title listed twice is the same title.
        titles.setdefault(title.id.lower(), title)

    return Collection(titles=tuple(titles.values()), entries=len(products))


class SharedStatus(StrEnum):
    ALL = "all"
    SHARED = "shared"
    UNSHARED = "unshared"


@dataclass(frozen=True)
class TitleFilter:
    """Which titles to list; the same choices as ``list-identifiers``.

    The account, shared and only-this-account choices are about one account
    entry at a time: a title matches when any one of its entries matches all
    of them. With none of them chosen, every title is listed, including those
    with no availability (which ``list-identifiers`` always leaves out).
    """

    account: int | None = None
    shared: SharedStatus = SharedStatus.ALL
    only_this_account: bool = False
    formats: frozenset[str] = frozenset()
    text: str = ""

    @property
    def about_accounts(self) -> bool:
        return (
            self.account is not None
            or self.shared != SharedStatus.ALL
            or self.only_this_account
        )

    def matches(self, title: Title) -> bool:
        if self.formats and not self.formats.intersection(title.formats):
            return False
        if not title.matches_text(self.text):
            return False
        if not self.about_accounts:
            return True
        return any(self._entry_matches(title, entry) for entry in title.accounts)

    def _entry_matches(self, title: Title, entry: AccountCopies) -> bool:
        if self.account is not None and entry.account_id != self.account:
            return False
        if self.only_this_account and len(title.accounts) != 1:
            return False
        if self.shared == SharedStatus.SHARED and not entry.shared:
            return False
        if self.shared == SharedStatus.UNSHARED and entry.shared:
            return False
        return True


def filter_titles(titles: Iterable[Title], title_filter: TitleFilter) -> list[Title]:
    return [t for t in titles if title_filter.matches(t)]


def identifiers_text(titles: Iterable[Title]) -> str:
    """One OverDrive ID per line, sorted: what ``list-identifiers`` writes."""
    return "".join(f"{i}\n" for i in sorted({t.id for t in titles}))


def accounts_text(title: Title, names: dict[int, str] | None = None) -> str:
    parts = []
    for a in title.accounts:
        sharing = "shared" if a.shared else "not shared"
        parts.append(
            f"{account_label(a.account_id, names)}: {a.owned} owned, "
            f"{a.available} available, {sharing}"
        )
    return "; ".join(parts)


TITLES_CSV_COLUMNS = (
    "OverDrive ID",
    "Title",
    "Author",
    "Media type",
    "Formats",
    "Palace can lend",
    "Copies owned",
    "Copies available",
    "Holds",
    "Accounts",
)


def titles_csv(titles: Sequence[Title]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(TITLES_CSV_COLUMNS)
    for t in titles:
        writer.writerow(
            (
                t.id,
                t.title,
                t.author,
                t.media_type,
                " ".join(t.formats),
                "yes" if t.palace_can_lend else "no",
                t.copies_owned,
                t.copies_available,
                t.holds,
                accounts_text(t),
            )
        )
    # utf-8-sig, so Excel shows accented titles properly.
    return out.getvalue().encode("utf-8-sig")
