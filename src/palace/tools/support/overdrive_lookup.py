"""Ask OverDrive about one title for one library.

Answers "why can't this library see this title?" in a few requests, where
downloading a whole collection takes hours: does the collection have it, which
accounts own copies and whether they share them, how many copies the Palace
Manager counts, and whether any of its formats are ones Palace can lend.

Nothing here knows about Streamlit: the support app's OverDrive page draws it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import httpx

from palace.tools.feeds.overdrive import PROD_BASE_URL, QA_BASE_URL, TOKEN_ENDPOINT
from palace.tools.support.overdrive_collection import (
    MAIN_ACCOUNT_ID,
    PALACE_FORMATS,
    AccountCopies,
    account_label,
    accounts_from,
    counted_copies,
    counts_in,
    creator_name,
    format_ids,
    palace_formats,
)

TIMEOUT = 20.0

_OVERDRIVE_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


class OverdriveLookupError(Exception):
    """Something went wrong talking to OverDrive, in plain words and in full."""

    def __init__(self, plain: str, technical: str = "") -> None:
        super().__init__(plain)
        self.plain = plain
        self.technical = technical


@dataclass(frozen=True)
class Credentials:
    client_key: str
    client_secret: str
    use_test_servers: bool = False

    @property
    def base_url(self) -> str:
        return QA_BASE_URL if self.use_test_servers else PROD_BASE_URL

    @property
    def key_hint(self) -> str:
        """Enough of the key to recognise it by, not enough to use it."""
        key = self.client_key
        return f"…{key[-4:]}" if len(key) > 4 else "…"


def overdrive_id_from_text(text: str) -> str | None:
    """The OverDrive ID in pasted text: an ID, an API URL, a Palace work URL."""
    match = _OVERDRIVE_ID.search(text)
    return match.group(0).lower() if match else None


def library_id_from_text(text: str) -> int | None:
    text = text.strip()
    return int(text) if text.isdigit() else None


@dataclass(frozen=True)
class AdvantageAccount:
    id: int
    name: str
    collection_token: str


@dataclass(frozen=True)
class CollectionAnswer:
    """What one collection's availability document says about the title."""

    account_id: int
    found: bool
    owned_by_collections: bool | None
    accounts: tuple[AccountCopies, ...]
    holds: int
    availability_type: str | None
    document: dict[str, Any] | None

    @property
    def counted(self) -> tuple[int, int]:
        return counted_copies(self.accounts, self.account_id)


@dataclass(frozen=True)
class TitleLookup:
    overdrive_id: str
    library_id: int
    title: str
    author: str
    media_type: str
    formats: tuple[str, ...] | None
    answers: tuple[CollectionAnswer, ...]
    account_names: dict[int, str] = field(default_factory=dict)
    metadata: dict[str, Any] | None = None

    def label(self, account_id: int) -> str:
        return account_label(account_id, self.account_names)


class Level(StrEnum):
    SUCCESS = "success"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


@dataclass(frozen=True)
class Verdict:
    level: Level
    title: str
    body: str


# ---------------------------------------------------------------- requests


def _technical(response: httpx.Response) -> str:
    return f"HTTP {response.status_code} from {response.request.url}\n\n{response.text[:2000]}"


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as e:
        raise OverdriveLookupError(
            "OverDrive sent back something this tool didn't expect.",
            _technical(response),
        ) from e
    if not isinstance(data, dict):
        raise OverdriveLookupError(
            "OverDrive sent back something this tool didn't expect.",
            _technical(response),
        )
    return data


def get_token(client: httpx.Client, credentials: Credentials) -> str:
    try:
        response = client.post(
            TOKEN_ENDPOINT,
            auth=(credentials.client_key, credentials.client_secret),
            data={"grant_type": "client_credentials"},
        )
    except httpx.HTTPError as e:
        raise OverdriveLookupError(
            "Couldn't reach OverDrive's sign-in service.", repr(e)
        ) from e
    if response.status_code in (400, 401, 403):
        raise OverdriveLookupError(
            "OverDrive didn't accept that client key and secret. Check them "
            "against the Palace Manager's OverDrive collection settings.",
            _technical(response),
        )
    if response.status_code != 200:
        raise OverdriveLookupError(
            f"OverDrive's sign-in service had a problem (HTTP {response.status_code}). "
            "Try again in a minute.",
            _technical(response),
        )
    token = _json(response).get("access_token")
    if not token:
        raise OverdriveLookupError(
            "OverDrive's sign-in service didn't send a token.", _technical(response)
        )
    return str(token)


@dataclass(frozen=True)
class _Api:
    """OverDrive's API, signed in: paths are relative to its base URL."""

    client: httpx.Client
    base_url: str
    token: str

    def get(self, path_or_url: str) -> httpx.Response:
        url = path_or_url if "://" in path_or_url else self.base_url + path_or_url
        return self.client.get(url, headers={"Authorization": f"Bearer {self.token}"})


def _get(api: _Api, url: str) -> httpx.Response:
    try:
        return api.get(url)
    except httpx.HTTPError as e:
        raise OverdriveLookupError(
            "Couldn't reach OverDrive. Check your internet connection and try again.",
            repr(e),
        ) from e


def _library(api: _Api, library_id: int) -> dict[str, Any]:
    response = _get(api, f"/v1/libraries/{library_id}")
    if response.status_code == 404:
        raise OverdriveLookupError(
            f"OverDrive doesn't know a library with ID {library_id}. Check the "
            "library ID in the Palace Manager's OverDrive collection settings.",
            _technical(response),
        )
    if response.status_code in (401, 403):
        raise OverdriveLookupError(
            f"That client key isn't allowed to see library {library_id}. "
            "Check you're using the key for this library's collection.",
            _technical(response),
        )
    if response.status_code != 200:
        raise OverdriveLookupError(
            f"OverDrive had a problem looking up library {library_id} "
            f"(HTTP {response.status_code}).",
            _technical(response),
        )
    library = _json(response)
    if not library.get("collectionToken"):
        raise OverdriveLookupError(
            f"OverDrive didn't say which collection library {library_id} has.",
            _technical(response),
        )
    return library


def _advantage_accounts(api: _Api, library: dict[str, Any]) -> list[AdvantageAccount]:
    """The library's Advantage accounts, or none if we can't find out."""
    link = (library.get("links") or {}).get("advantageAccounts") or {}
    href = link.get("href") if isinstance(link, dict) else None
    if not href:
        return []
    try:
        response = api.get(href)
    except httpx.HTTPError:
        return []
    if response.status_code != 200:
        return []
    try:
        entries = response.json().get("advantageAccounts") or []
        return [
            AdvantageAccount(
                int(e["id"]), str(e.get("name") or ""), str(e["collectionToken"])
            )
            for e in entries
            if isinstance(e, dict) and "id" in e and "collectionToken" in e
        ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def _advantage_token(
    api: _Api,
    library_id: int,
    advantage_id: int,
    accounts: list[AdvantageAccount],
) -> str:
    for account in accounts:
        if account.id == advantage_id:
            return account.collection_token
    response = _get(api, f"/v1/libraries/{library_id}/advantageAccounts/{advantage_id}")
    if response.status_code == 200 and (
        token := _json(response).get("collectionToken")
    ):
        return str(token)
    raise OverdriveLookupError(
        f"Library {library_id} doesn't have an Advantage account with ID "
        f"{advantage_id}.",
        _technical(response),
    )


def _availability(
    api: _Api, token: str, overdrive_id: str, account_id: int
) -> CollectionAnswer:
    url = (
        f"/v2/collections/{quote(token, safe='')}/products/{overdrive_id}/availability"
    )
    response = _get(api, url)
    document: dict[str, Any] | None = None
    if response.status_code in (200, 404):
        try:
            parsed = response.json()
            document = parsed if isinstance(parsed, dict) else None
        except ValueError:
            document = None
    if response.status_code == 404 or (
        document is not None and document.get("errorCode") == "NotFound"
    ):
        return CollectionAnswer(account_id, False, None, (), 0, None, document)
    if response.status_code != 200 or document is None:
        raise OverdriveLookupError(
            f"OverDrive had a problem looking up this title's availability "
            f"(HTTP {response.status_code}).",
            _technical(response),
        )
    owned = document.get("isOwnedByCollections")
    return CollectionAnswer(
        account_id=account_id,
        found=True,
        owned_by_collections=owned if isinstance(owned, bool) else None,
        accounts=accounts_from(document),
        holds=int(document.get("numberOfHolds") or 0),
        availability_type=document.get("availabilityType"),
        document=document,
    )


def _metadata(api: _Api, token: str, overdrive_id: str) -> dict[str, Any] | None:
    url = f"/v1/collections/{quote(token, safe='')}/products/{overdrive_id}/metadata"
    try:
        response = api.get(url)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("errorCode"):
        return None
    return data


def lookup_title(
    credentials: Credentials,
    library_id: int,
    overdrive_id: str,
    advantage_id: int | None = None,
    http_client: httpx.Client | None = None,
) -> TitleLookup:
    """Look a title up in a library's main collection, and an Advantage one."""
    client = http_client or httpx.Client(timeout=TIMEOUT)
    try:
        api = _Api(client, credentials.base_url, get_token(client, credentials))
        library = _library(api, library_id)
        accounts = _advantage_accounts(api, library)
        main_token = str(library["collectionToken"])
        answers = [_availability(api, main_token, overdrive_id, MAIN_ACCOUNT_ID)]
        metadata = _metadata(api, main_token, overdrive_id)
        if advantage_id is not None:
            adv_token = _advantage_token(api, library_id, advantage_id, accounts)
            answers.append(_availability(api, adv_token, overdrive_id, advantage_id))
            metadata = metadata or _metadata(api, adv_token, overdrive_id)
    finally:
        if http_client is None:
            client.close()

    return TitleLookup(
        overdrive_id=overdrive_id,
        library_id=library_id,
        title=str((metadata or {}).get("title") or ""),
        author=creator_name(metadata or {}),
        media_type=str((metadata or {}).get("mediaType") or ""),
        formats=format_ids(metadata) if metadata else None,
        answers=tuple(answers),
        account_names={a.id: a.name for a in accounts if a.name},
        metadata=metadata,
    )


# ---------------------------------------------------------------- verdicts


def _copies(n: int) -> str:
    return "1 copy" if n == 1 else f"{n} copies"


def format_verdict(lookup: TitleLookup) -> Verdict | None:
    """Whether Palace can lend any of the title's formats, when we know them."""
    if lookup.formats is None:
        return None
    if not lookup.formats:
        return Verdict(
            Level.WARNING,
            "OverDrive lists no formats for this title",
            "Patrons may not be able to borrow it in the Palace apps.",
        )
    usable = palace_formats(lookup.formats)
    if usable:
        kinds = " and ".join(sorted({PALACE_FORMATS[f] for f in usable}))
        return Verdict(
            Level.SUCCESS,
            f"Palace can lend this {kinds}",
            "Format"
            + ("s" if len(usable) > 1 else "")
            + " Palace uses: "
            + ", ".join(usable),
        )
    return Verdict(
        Level.ERROR,
        "Palace can't lend this title",
        "Its formats are "
        + ", ".join(lookup.formats)
        + ". The Palace Manager only offers OverDrive's own eBook and audiobook "
        "formats (" + ", ".join(PALACE_FORMATS) + "), so it leaves this title out.",
    )


def collection_verdict(lookup: TitleLookup, answer: CollectionAnswer) -> Verdict:
    label = lookup.label(answer.account_id)
    if not answer.found:
        body = (
            "OverDrive says this collection doesn't have the title, so the Palace "
            "Manager counts 0 copies of it."
        )
        if answer.account_id == MAIN_ACCOUNT_ID:
            body += (
                " If the library bought it through OverDrive Advantage, look it up "
                "again with their Advantage account ID."
            )
        return Verdict(Level.ERROR, f"Not in {_the(label)}", body)

    if answer.owned_by_collections is False:
        return Verdict(
            Level.WARNING,
            "OverDrive says no collection owns it",
            "The Palace Manager leaves its copy counts as they were the last time "
            "it checked this title.",
        )

    owned, available = answer.counted
    if owned == 0:
        reasons = [
            _why_not_counted(lookup, answer.account_id, a)
            for a in answer.accounts
            if a.owned and not counts_in(a, answer.account_id)
        ]
        body = "None of the copies OverDrive lists count toward this collection."
        if reasons:
            body += " " + " ".join(reasons)
        return Verdict(Level.WARNING, f"Palace counts 0 copies in {_the(label)}", body)

    holds = (
        f"{answer.holds} patron{'s are' if answer.holds != 1 else ' is'} waiting."
        if answer.holds
        else "Nobody is waiting."
    )
    if available == 0:
        return Verdict(
            Level.INFO,
            (
                f"The only copy in {_the(label)} is on loan"
                if owned == 1
                else f"All {owned} copies in {_the(label)} are on loan"
            ),
            f"A patron can place a hold. {holds}",
        )
    return Verdict(
        Level.SUCCESS,
        f"Palace counts {_copies(owned)} in {_the(label)}, {available} available now",
        holds,
    )


def _the(label: str) -> str:
    return "the main collection" if label == "Main collection" else label


def _why_not_counted(
    lookup: TitleLookup, collection_account: int, account: AccountCopies
) -> str:
    who = lookup.label(account.account_id)
    copies = _copies(account.owned)
    if collection_account == MAIN_ACCOUNT_ID:
        return (
            f"{who} owns {copies} but doesn't share them, so they only count in its "
            "own Advantage collection."
        )
    if account.shared:
        return (
            f"{who} shares its {copies}, so they count in the main collection "
            "instead of here."
        )
    if account.account_id == MAIN_ACCOUNT_ID:
        return f"The main collection's {copies} count there, not here."
    return f"{who}'s {copies} belong to that account, not this one."
