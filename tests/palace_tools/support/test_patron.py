from __future__ import annotations

from typing import Any

import pytest
import respx

from palace.tools.constants import (
    OPDS_AUTH_DOC_REL,
    PATRON_AUTH_BASIC_TOKEN_TYPE,
    PATRON_AUTH_BASIC_TYPE,
    PATRON_BOOKSHELF_REL,
)
from palace.tools.services.registry import LibraryRegistryService
from palace.tools.support.patron import (
    PatronLookupError,
    lookup_bookshelf,
    refresh_bookshelf,
)
from palace.tools.utils.http.async_client import HTTPXAsyncClient

AUTH_DOC_URL = "https://cm.example.com/lib/authentication_document"
SHELF_URL = "https://cm.example.com/lib/loans/"
TOKEN_URL = "https://cm.example.com/lib/patrons/me/token/"


def auth_document(mechanism_type: str = PATRON_AUTH_BASIC_TYPE) -> dict[str, Any]:
    mechanism: dict[str, Any] = {
        "type": mechanism_type,
        "description": "Library Barcode",
        "labels": {"login": "Barcode", "password": "PIN"},
        "inputs": {
            "login": {"keyboard": "Default"},
            "password": {"keyboard": "Default"},
        },
    }
    if mechanism_type == PATRON_AUTH_BASIC_TOKEN_TYPE:
        mechanism["links"] = [{"rel": "authenticate", "href": TOKEN_URL}]
    return {
        "id": AUTH_DOC_URL,
        "title": "Example Public Library",
        "authentication": [mechanism],
        "links": [
            {"rel": PATRON_BOOKSHELF_REL, "href": SHELF_URL},
        ],
        "features": {"enabled": [], "disabled": []},
        "announcements": [],
        "service_description": "Example Public Library",
        "public_key": {"type": "RSA", "value": "key"},
    }


@respx.mock
async def test_lookup_with_token_sign_in(bookshelf_feed: dict[str, Any]) -> None:
    respx.get(AUTH_DOC_URL).respond(
        200, json=auth_document(PATRON_AUTH_BASIC_TOKEN_TYPE)
    )
    respx.post(TOKEN_URL).respond(
        200,
        json={"access_token": "tok", "token_type": "Bearer", "expires_in": 3600},
    )
    shelf = respx.get(SHELF_URL).respond(200, json=bookshelf_feed)

    result = await lookup_bookshelf(
        auth_doc_url=AUTH_DOC_URL, username="2333301234", password="1234"
    )

    assert result.library_title == "Example Public Library"
    assert len(result.feed.publications) == 4
    assert result.auth_headers == {"Authorization": "Bearer tok"}
    assert shelf.calls.last.request.headers["Authorization"] == "Bearer tok"
    # The PIN isn't kept: only the token is.
    assert "1234" not in repr(result.auth_headers)


async def _signed_in(bookshelf_feed: dict[str, Any]) -> Any:
    respx.get(AUTH_DOC_URL).respond(
        200, json=auth_document(PATRON_AUTH_BASIC_TOKEN_TYPE)
    )
    respx.post(TOKEN_URL).respond(
        200,
        json={"access_token": "tok", "token_type": "Bearer", "expires_in": 3600},
    )
    respx.get(SHELF_URL).respond(200, json=bookshelf_feed)
    return await lookup_bookshelf(
        auth_doc_url=AUTH_DOC_URL, username="2333301234", password="1234"
    )


@respx.mock
async def test_refresh_reads_the_shelf_again_with_the_token(
    bookshelf_feed: dict[str, Any],
) -> None:
    before = await _signed_in(bookshelf_feed)
    assert before.bookshelf_url == SHELF_URL

    shorter = dict(bookshelf_feed, publications=bookshelf_feed["publications"][:1])
    shelf = respx.get(SHELF_URL).respond(200, json=shorter)
    calls_before = len(respx.calls)

    after = await refresh_bookshelf(before)

    assert len(after.feed.publications) == 1
    assert after.library_title == before.library_title
    assert after.auth_headers == before.auth_headers
    request = shelf.calls.last.request
    assert request.headers["Authorization"] == "Bearer tok"
    assert "opds" in request.headers["Accept"]
    # One request, to the shelf only: no new sign-in, so no PIN is needed.
    assert [str(c.request.url) for c in respx.calls[calls_before:]] == [SHELF_URL]


@respx.mock
async def test_refresh_with_an_expired_token_says_to_look_up_again(
    bookshelf_feed: dict[str, Any],
) -> None:
    before = await _signed_in(bookshelf_feed)
    respx.get(SHELF_URL).respond(401, json={"title": "Expired"})

    with pytest.raises(PatronLookupError) as error:
        await refresh_bookshelf(before)

    assert "Look them up again" in error.value.plain
    assert "HTTP 401" in error.value.technical


@respx.mock
async def test_wrong_pin_is_explained() -> None:
    respx.get(AUTH_DOC_URL).respond(200, json=auth_document())
    respx.get(SHELF_URL).respond(401, json={"title": "Invalid credentials"})

    with pytest.raises(PatronLookupError) as error:
        await lookup_bookshelf(auth_doc_url=AUTH_DOC_URL, username="x", password="y")

    assert "didn't accept that barcode and PIN" in error.value.plain
    assert "HTTP 401" in error.value.technical


@respx.mock
async def test_unsupported_sign_in_is_explained() -> None:
    respx.get(AUTH_DOC_URL).respond(
        200, json=auth_document("http://librarysimplified.org/authtype/SAML-2.0")
    )

    with pytest.raises(PatronLookupError) as error:
        await lookup_bookshelf(auth_doc_url=AUTH_DOC_URL, username="x", password="y")

    assert "sign-in method" in error.value.plain


@respx.mock
async def test_unreachable_library_is_explained() -> None:
    import httpx

    respx.get(AUTH_DOC_URL).mock(side_effect=httpx.ConnectError("nope"))

    with pytest.raises(PatronLookupError) as error:
        await lookup_bookshelf(auth_doc_url=AUTH_DOC_URL, username="x", password="y")

    assert "Couldn't reach" in error.value.plain


@respx.mock
async def test_registry_lists_libraries_and_finds_one_by_name() -> None:
    respx.get("https://registry.example.com/libraries").respond(
        200,
        json={
            "catalogs": [
                {
                    "metadata": {"title": "Example Public Library"},
                    "links": [{"rel": OPDS_AUTH_DOC_REL, "href": AUTH_DOC_URL}],
                },
                {"metadata": {"title": "No Links Library"}, "links": []},
            ]
        },
    )
    registry = LibraryRegistryService("https://registry.example.com/")

    async with HTTPXAsyncClient() as client:
        libraries = await registry.libraries(http_client=client)
        found = await registry.library_auth_doc_url(
            " example public LIBRARY ", http_client=client
        )

    assert [(lib.name, lib.auth_doc_url) for lib in libraries] == [
        ("Example Public Library", AUTH_DOC_URL),
        ("No Links Library", None),
    ]
    assert found == AUTH_DOC_URL
    # Works without a client passed in, too.
    assert await registry.library_auth_doc_url("Example Public Library") == AUTH_DOC_URL
