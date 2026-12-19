"""Drive the OverDrive page: a downloaded collection, and a live lookup."""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any

import pytest
import respx

from palace.tools.feeds.overdrive import TOKEN_ENDPOINT
from tests.palace_tools.support.test_overdrive_collection import (
    as_bytes,
    sample_products,
)
from tests.palace_tools.support.test_overdrive_lookup import (
    LIBRARY_ID,
    TITLE_ID,
    acct,
    availability,
    mock_overdrive,
)

streamlit_testing = pytest.importorskip("streamlit.testing.v1")

_spec = find_spec("palace.tools.web.support_app")
assert _spec is not None and _spec.origin is not None
APP_PATH = _spec.origin


def open_overdrive_page(monkeypatch: pytest.MonkeyPatch) -> Any:
    at = streamlit_testing.AppTest.from_file(APP_PATH, default_timeout=10)
    # The app opens on the bookshelf page, whose sidebar reads the registry.
    monkeypatch.setenv("PALACE_REGISTRY_URL", "https://registry.example.com")
    respx.get("https://registry.example.com/libraries").respond(
        200, json={"catalogs": []}
    )
    at.run()
    at.radio[0].set_value("OverDrive collection").run()
    assert not at.exception
    return at


def text_input(at: Any, label: str) -> Any:
    [found] = [t for t in at.text_input if t.label == label]
    return found


def look_up(at: Any, key: str | None = "client-key-1234") -> None:
    if key is not None:
        text_input(at, "Client key").input(key)
        text_input(at, "Client secret").input("secret")
    text_input(at, "OverDrive library ID").input(str(LIBRARY_ID))
    text_input(at, "Title's OverDrive ID").input(f"Overdrive ID/{TITLE_ID}")
    [submit] = [b for b in at.button if b.label == "Look it up"]
    submit.click().run()
    assert not at.exception


@respx.mock
def test_looks_a_title_up_and_keeps_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_overdrive(availability(acct(-1, 1, 1), acct(101, 2, 0)))
    at = open_overdrive_page(monkeypatch)

    look_up(at)

    assert [s.value for s in at.subheader] == ["The Book"]
    assert [s.title for s in at.success] == [
        "Palace can lend this eBook",
        "Palace counts 1 copy in the main collection, 1 available now",
    ]
    assert not at.error
    captions = [c.value for c in at.caption]
    assert "Using OverDrive client key …1234 (live servers)." in " ".join(captions)
    # The key isn't asked for again, and the secret isn't shown anywhere.
    assert not [t for t in at.text_input if t.label == "Client key"]
    assert "secret" not in " ".join(c.value for c in at.caption)

    # A second lookup uses the kept key.
    look_up(at, key=None)
    assert [s.value for s in at.subheader] == ["The Book"]

    [forget] = [b for b in at.button if b.label == "Forget the key"]
    forget.click().run()
    assert [t for t in at.text_input if t.label == "Client key"]
    assert not at.subheader


@respx.mock
def test_bad_key_is_not_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    respx.post(TOKEN_ENDPOINT).respond(401, json={"error": "invalid_client"})
    at = open_overdrive_page(monkeypatch)

    look_up(at)

    assert at.error[0].value.startswith(
        "OverDrive didn't accept that client key and secret."
    )
    assert [t for t in at.text_input if t.label == "Client key"]


@respx.mock
def test_explains_bad_input_before_asking_overdrive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    at = open_overdrive_page(monkeypatch)
    text_input(at, "Client key").input("k")
    text_input(at, "Client secret").input("s")
    text_input(at, "OverDrive library ID").input("4425")
    text_input(at, "Title's OverDrive ID").input("not an id")
    [submit] = [b for b in at.button if b.label == "Look it up"]
    submit.click().run()

    assert at.error[0].value.startswith("That doesn't contain an OverDrive ID.")
    assert not respx.calls


@respx.mock
def test_explores_a_downloaded_collection(monkeypatch: pytest.MonkeyPatch) -> None:
    at = open_overdrive_page(monkeypatch)
    at.segmented_control[0].set_value("Explore a downloaded collection").run()

    at.file_uploader[0].set_value(
        ("collection.json", as_bytes(sample_products()), "application/json")
    ).run()
    assert not at.exception

    assert [m.value for m in at.metric] == ["6", "14", "10", "1"]
    assert at.info[0].value.startswith("1 title came without copy counts")
    accounts, formats, titles = at.dataframe
    assert list(accounts.value["Account"]) == [
        "Main collection",
        "Advantage account 101",
        "Advantage account 102",
    ]
    assert list(titles.value["OverDrive ID"]) == ["a", "b", "c", "d", "e", "f"]

    # Filter the way list-identifiers does.
    [account] = [s for s in at.selectbox if s.label == "Account"]
    account.set_value(102).run()
    [titles] = at.dataframe[2:]
    assert list(titles.value["OverDrive ID"]) == ["d", "e"]
    at.segmented_control[1].set_value("Not shared").run()
    [titles] = at.dataframe[2:]
    assert list(titles.value["OverDrive ID"]) == ["e"]
    assert "1 title of 6." in " ".join(c.value for c in at.caption)
