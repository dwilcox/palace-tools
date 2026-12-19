"""Sign in as a patron and read their bookshelf, with errors a person can act on."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace

import httpx
from pydantic import ValidationError

from palace.opds.opds2 import PublicationFeed

from palace.tools.constants import DEFAULT_ASYNC_TIMEOUT, OPDS_2_TYPE
from palace.tools.roles.patron import authenticate
from palace.tools.utils.http.async_client import HTTPXAsyncClient


class PatronLookupError(Exception):
    """The bookshelf couldn't be read. ``plain`` is meant for support staff."""

    def __init__(self, plain: str, technical: str = "") -> None:
        super().__init__(plain)
        self.plain = plain
        self.technical = technical


@dataclass(frozen=True)
class PatronBookshelf:
    library_title: str
    feed: PublicationFeed
    # Where the bookshelf came from, so it can be read again.
    bookshelf_url: str
    # Enough to reload the bookshelf and open the patron's loans afterwards.
    # For token sign-in this is a short-lived token, not the PIN.
    auth_headers: Mapping[str, str]


async def lookup_bookshelf(
    *,
    auth_doc_url: str,
    username: str,
    password: str | None,
    http_client: HTTPXAsyncClient | None = None,
) -> PatronBookshelf:
    async with HTTPXAsyncClient.with_existing_client(
        existing_client=http_client, timeout=DEFAULT_ASYNC_TIMEOUT
    ) as client:
        try:
            patron = await authenticate(
                username=username,
                password=password,
                auth_doc_url=auth_doc_url,
                http_client=client,
            )
            response = await patron.fetch_patron_bookshelf(
                accept=OPDS_2_TYPE, http_client=client
            )
        except httpx.HTTPStatusError as e:
            raise _status_error(e.response) from e
        except httpx.HTTPError as e:
            raise PatronLookupError(
                "Couldn't reach the library's server. Check the library is the "
                "right one, or try again in a minute.",
                technical=repr(e),
            ) from e
        except ValidationError as e:
            raise PatronLookupError(
                "This library's sign-in setup couldn't be read. It may use a sign-in "
                "method this tool doesn't support yet (for example SAML or "
                "single sign-on).",
                technical=str(e),
            ) from e
        except ValueError as e:
            raise _value_error(e) from e

    return PatronBookshelf(
        library_title=patron.authentication_document.title,
        feed=_feed_from(response),
        bookshelf_url=str(response.request.url),
        auth_headers=dict(patron.token.as_http_headers),
    )


async def refresh_bookshelf(
    bookshelf: PatronBookshelf, http_client: HTTPXAsyncClient | None = None
) -> PatronBookshelf:
    """Read the bookshelf again with the sign-in we already have.

    No PIN is needed. If the library's token has run out, the error says to
    look the patron up again.
    """
    headers = dict(bookshelf.auth_headers) | {"Accept": OPDS_2_TYPE}
    async with HTTPXAsyncClient.with_existing_client(
        existing_client=http_client, timeout=DEFAULT_ASYNC_TIMEOUT
    ) as client:
        try:
            response = await client.get(bookshelf.bookshelf_url, headers=headers)
        except httpx.HTTPError as e:
            raise PatronLookupError(
                "Couldn't reach the library's server. Try again in a minute.",
                technical=repr(e),
            ) from e
    if response.status_code == 401:
        raise PatronLookupError(
            "The patron's sign-in has run out. Look them up again with their "
            "barcode and PIN to see the latest bookshelf.",
            technical=f"HTTP 401 from {response.request.url}",
        )
    return replace(bookshelf, feed=_feed_from(response))


def _feed_from(response: httpx.Response) -> PublicationFeed:
    if response.is_error:
        raise _status_error(response)
    try:
        return PublicationFeed.model_validate(response.json())
    except ValueError as e:
        raise PatronLookupError(
            "The library sent a bookshelf this tool couldn't read.",
            technical=str(e),
        ) from e


def _status_error(response: httpx.Response) -> PatronLookupError:
    technical = f"HTTP {response.status_code} from {response.request.url}"
    if response.status_code == 401:
        return PatronLookupError(
            "The library didn't accept that barcode and PIN. Check them with the "
            "patron. If they're right, the patron's card may be expired or blocked "
            "in the library's ILS.",
            technical=technical,
        )
    if response.status_code == 403:
        return PatronLookupError(
            "The library recognized the patron but won't let them in. Their card "
            "may be blocked or owe fines.",
            technical=technical + "\n" + response.text[:500],
        )
    return PatronLookupError(
        f"The library's server returned an error ({response.status_code}).",
        technical=technical + "\n" + response.text[:500],
    )


def _value_error(e: ValueError) -> PatronLookupError:
    message = str(e)
    if "Unable to authorize patron" in message or "Unsupported" in message:
        plain = (
            "This library uses a sign-in method this tool doesn't support yet "
            "(only barcode and PIN sign-in works today)."
        )
    elif "is required" in message:
        plain = "Enter the patron's barcode or username."
    else:
        plain = "Something about this library's setup stopped the lookup."
    return PatronLookupError(plain, technical=message)
