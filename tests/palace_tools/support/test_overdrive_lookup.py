from __future__ import annotations

from typing import Any

import httpx
import pytest
import respx

from palace.tools.feeds.overdrive import PROD_BASE_URL, QA_BASE_URL, TOKEN_ENDPOINT
from palace.tools.support.overdrive_collection import MAIN_ACCOUNT_ID, AccountCopies
from palace.tools.support.overdrive_lookup import (
    CollectionAnswer,
    Credentials,
    Level,
    OverdriveLookupError,
    TitleLookup,
    collection_verdict,
    format_verdict,
    library_id_from_text,
    lookup_title,
    overdrive_id_from_text,
)

CREDENTIALS = Credentials("client-key-1234", "secret")
LIBRARY_ID = 4425
TITLE_ID = "76c1b7d0-17f4-4c05-8397-c66c17411584"
MAIN_TOKEN = "main-token"
ADV_TOKEN = "adv-token"
API = PROD_BASE_URL


def availability(*accounts: dict[str, Any], holds: int = 0) -> dict[str, Any]:
    return {
        "reserveId": TITLE_ID,
        "accounts": list(accounts),
        "availabilityType": "Normal",
        "available": True,
        "copiesOwned": sum(a["copiesOwned"] for a in accounts),
        "copiesAvailable": sum(a["copiesAvailable"] for a in accounts),
        "numberOfHolds": holds,
    }


def acct(
    account_id: int, owned: int, available: int, shared: bool = False
) -> dict[str, Any]:
    return {
        "id": account_id,
        "copiesOwned": owned,
        "copiesAvailable": available,
        "shared": shared,
    }


def mock_overdrive(
    main_availability: dict[str, Any] | None,
    *,
    adv_availability: dict[str, Any] | None = None,
    formats: tuple[str, ...] = ("ebook-overdrive", "ebook-kindle"),
    base: str = API,
) -> respx.Route:
    token = respx.post(TOKEN_ENDPOINT).respond(
        200, json={"access_token": "bearer-token", "expires_in": 3600}
    )
    respx.get(f"{base}/v1/libraries/{LIBRARY_ID}").respond(
        200,
        json={
            "collectionToken": MAIN_TOKEN,
            "links": {
                "advantageAccounts": {
                    "href": f"{base}/v1/libraries/{LIBRARY_ID}/advantageAccounts"
                }
            },
        },
    )
    respx.get(f"{base}/v1/libraries/{LIBRARY_ID}/advantageAccounts").respond(
        200,
        json={
            "id": LIBRARY_ID,
            "advantageAccounts": [
                {"id": 101, "name": "Teen Library", "collectionToken": ADV_TOKEN}
            ],
        },
    )
    for collection, doc in (
        (MAIN_TOKEN, main_availability),
        (ADV_TOKEN, adv_availability),
    ):
        route = respx.get(
            f"{base}/v2/collections/{collection}/products/{TITLE_ID}/availability"
        )
        if doc is None:
            route.respond(404, json={"errorCode": "NotFound", "message": "Not found"})
        else:
            route.respond(200, json=doc)
    respx.get(
        f"{base}/v1/collections/{MAIN_TOKEN}/products/{TITLE_ID}/metadata"
    ).respond(
        200,
        json={
            "id": TITLE_ID,
            "title": "The Book",
            "mediaType": "eBook",
            "creators": [{"role": "Author", "name": "A. Writer"}],
            "formats": [{"id": f} for f in formats],
        },
    )
    return token


class TestParsing:
    def test_overdrive_id_from_text(self) -> None:
        url = (
            f"https://cm.example.com/admin/web/book/Overdrive%20ID%2F{TITLE_ID.upper()}"
        )
        assert overdrive_id_from_text(url) == TITLE_ID
        assert overdrive_id_from_text(f"  {TITLE_ID} ") == TITLE_ID
        assert overdrive_id_from_text("12345") is None

    def test_library_id_from_text(self) -> None:
        assert library_id_from_text(" 4425 ") == 4425
        assert library_id_from_text("44a") is None
        assert library_id_from_text("") is None

    def test_key_hint_hides_most_of_the_key(self) -> None:
        assert CREDENTIALS.key_hint == "…1234"
        assert Credentials("abc", "s").key_hint == "…"


class TestLookup:
    @respx.mock
    def test_main_collection(self) -> None:
        token = mock_overdrive(
            availability(acct(-1, 2, 1), acct(101, 3, 3, shared=True), holds=2)
        )

        lookup = lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID)

        assert token.calls.last.request.headers["Authorization"].startswith("Basic ")
        assert (lookup.title, lookup.author, lookup.media_type) == (
            "The Book",
            "A. Writer",
            "eBook",
        )
        assert lookup.formats == ("ebook-overdrive", "ebook-kindle")
        assert lookup.account_names == {101: "Teen Library"}
        [answer] = lookup.answers
        assert answer.found
        assert answer.counted == (5, 4)
        assert answer.holds == 2
        verdict = collection_verdict(lookup, answer)
        assert verdict.level == Level.SUCCESS
        assert (
            verdict.title
            == "Palace counts 5 copies in the main collection, 4 available now"
        )
        assert verdict.body == "2 patrons are waiting."
        # Every API request carries the bearer token.
        api_calls = [
            c for c in respx.calls if c.request.url.host == "api.overdrive.com"
        ]
        assert api_calls and all(
            c.request.headers["Authorization"] == "Bearer bearer-token"
            for c in api_calls
        )

    @respx.mock
    def test_an_advantage_collection_too(self) -> None:
        doc = availability(acct(-1, 1, 0), acct(101, 2, 2))
        mock_overdrive(doc, adv_availability=doc)

        lookup = lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID, advantage_id=101)

        main, adv = lookup.answers
        assert main.counted == (1, 0)
        assert adv.counted == (2, 2)
        assert collection_verdict(lookup, main).title == (
            "The only copy in the main collection is on loan"
        )
        assert collection_verdict(lookup, adv).title == (
            "Palace counts 2 copies in Advantage account 101 (Teen Library), "
            "2 available now"
        )

    @respx.mock
    def test_not_in_the_collection(self) -> None:
        mock_overdrive(None)

        lookup = lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID)

        [answer] = lookup.answers
        assert not answer.found
        verdict = collection_verdict(lookup, answer)
        assert verdict.level == Level.ERROR
        assert verdict.title == "Not in the main collection"
        assert "Advantage account ID" in verdict.body

    @respx.mock
    def test_test_servers(self) -> None:
        mock_overdrive(availability(acct(-1, 1, 1)), base=QA_BASE_URL)
        credentials = Credentials("k", "s", use_test_servers=True)

        lookup = lookup_title(credentials, LIBRARY_ID, TITLE_ID)

        assert lookup.answers[0].counted == (1, 1)

    @respx.mock
    @pytest.mark.parametrize("status", [400, 401])
    def test_bad_credentials(self, status: int) -> None:
        respx.post(TOKEN_ENDPOINT).respond(status, json={"error": "invalid_client"})

        with pytest.raises(OverdriveLookupError) as raised:
            lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID)

        assert "didn't accept that client key and secret" in raised.value.plain
        assert "invalid_client" in raised.value.technical

    @respx.mock
    def test_unknown_library(self) -> None:
        respx.post(TOKEN_ENDPOINT).respond(200, json={"access_token": "t"})
        respx.get(f"{API}/v1/libraries/{LIBRARY_ID}").respond(404, json={})

        with pytest.raises(OverdriveLookupError) as raised:
            lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID)

        assert raised.value.plain.startswith(
            f"OverDrive doesn't know a library with ID {LIBRARY_ID}."
        )

    @respx.mock
    def test_unknown_advantage_account(self) -> None:
        mock_overdrive(availability(acct(-1, 1, 1)))
        respx.get(f"{API}/v1/libraries/{LIBRARY_ID}/advantageAccounts/999").respond(
            404, json={}
        )

        with pytest.raises(OverdriveLookupError) as raised:
            lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID, advantage_id=999)

        assert "doesn't have an Advantage account with ID 999" in raised.value.plain

    @respx.mock
    def test_overdrive_unreachable(self) -> None:
        respx.post(TOKEN_ENDPOINT).mock(side_effect=httpx.ConnectError("down"))

        with pytest.raises(OverdriveLookupError) as raised:
            lookup_title(CREDENTIALS, LIBRARY_ID, TITLE_ID)

        assert raised.value.plain == "Couldn't reach OverDrive's sign-in service."


def lookup_with(
    *answers: CollectionAnswer, formats: tuple[str, ...] | None = ()
) -> TitleLookup:
    return TitleLookup(
        overdrive_id=TITLE_ID,
        library_id=LIBRARY_ID,
        title="",
        author="",
        media_type="",
        formats=formats,
        answers=answers,
        account_names={101: "Teens"},
    )


def answer(account_id: int, *accounts: AccountCopies) -> CollectionAnswer:
    return CollectionAnswer(account_id, True, True, accounts, 0, "Normal", {})


class TestVerdicts:
    def test_explains_copies_the_main_collection_doesnt_count(self) -> None:
        ans = answer(MAIN_ACCOUNT_ID, AccountCopies(101, 2, 2, shared=False))
        verdict = collection_verdict(lookup_with(ans), ans)

        assert verdict.level == Level.WARNING
        assert verdict.title == "Palace counts 0 copies in the main collection"
        assert (
            "Advantage account 101 (Teens) owns 2 copies but doesn't share them"
            in verdict.body
        )

    def test_explains_copies_an_advantage_collection_doesnt_count(self) -> None:
        ans = answer(
            101, AccountCopies(-1, 1, 1, False), AccountCopies(101, 3, 0, True)
        )
        verdict = collection_verdict(lookup_with(ans), ans)

        assert (
            verdict.title == "Palace counts 0 copies in Advantage account 101 (Teens)"
        )
        assert "The main collection's 1 copy count there, not here." in verdict.body
        assert (
            "shares its 3 copies, so they count in the main collection" in verdict.body
        )

    def test_nobody_owns_it(self) -> None:
        ans = CollectionAnswer(MAIN_ACCOUNT_ID, True, False, (), 0, None, {})
        verdict = collection_verdict(lookup_with(ans), ans)
        assert verdict.title == "OverDrive says no collection owns it"

    def test_formats(self) -> None:
        assert format_verdict(lookup_with(formats=None)) is None
        empty = format_verdict(lookup_with(formats=()))
        assert empty is not None and empty.level == Level.WARNING

        kindle = format_verdict(lookup_with(formats=("ebook-kindle", "ebook-pdf-open")))
        assert kindle is not None
        assert kindle.level == Level.ERROR
        assert kindle.title == "Palace can't lend this title"
        assert kindle.body.startswith("Its formats are ebook-kindle, ebook-pdf-open.")

        both = format_verdict(
            lookup_with(formats=("audiobook-overdrive", "audiobook-mp3"))
        )
        assert both is not None
        assert both.title == "Palace can lend this audiobook"
        assert both.body == "Format Palace uses: audiobook-overdrive"
