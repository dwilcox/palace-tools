"""Drive the Streamlit page itself, against a fake library."""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any

import pytest
import respx

from palace.tools.constants import PATRON_AUTH_BASIC_TOKEN_TYPE
from tests.palace_tools.support.test_patron import (
    AUTH_DOC_URL,
    SHELF_URL,
    TOKEN_URL,
    auth_document,
)

streamlit_testing = pytest.importorskip("streamlit.testing.v1")

# Found without importing it: importing the app would run the page.
_spec = find_spec("palace.tools.web.support_app")
assert _spec is not None and _spec.origin is not None
APP_PATH = _spec.origin
REGISTRY_URL = "https://registry.example.com/"


def _button(at: Any, label: str) -> Any:
    [button] = [b for b in at.button if b.label == label]
    return button


@respx.mock
def test_refresh_button_reloads_the_bookshelf(
    bookshelf_feed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PALACE_REGISTRY_URL", REGISTRY_URL)
    respx.get(REGISTRY_URL + "libraries").respond(200, json={"catalogs": []})
    respx.get(AUTH_DOC_URL).respond(
        200, json=auth_document(PATRON_AUTH_BASIC_TOKEN_TYPE)
    )
    token = respx.post(TOKEN_URL).respond(
        200,
        json={"access_token": "tok", "token_type": "Bearer", "expires_in": 3600},
    )
    respx.get(SHELF_URL).respond(200, json=bookshelf_feed)

    at = streamlit_testing.AppTest.from_file(APP_PATH, default_timeout=10)
    at.run()
    [custom] = [t for t in at.text_input if t.label.startswith("Or an auth")]
    custom.input(AUTH_DOC_URL).run()
    [barcode] = [t for t in at.text_input if t.label == "Barcode or username"]
    [pin] = [t for t in at.text_input if t.label == "PIN or password"]
    barcode.input("2333301234")
    pin.input("1234")
    _button(at, "Look up bookshelf").click().run()

    assert not at.exception
    # Loans, holds ready, holds waiting.
    assert [m.value for m in at.metric] == ["2", "1", "1"]
    first_caption = [c.value for c in at.caption if c.value.startswith("Bookshelf as")]
    assert len(first_caption) == 1
    assert token.call_count == 1

    # The patron's ready hold lapses; the refresh should show that.
    shorter = dict(bookshelf_feed, publications=bookshelf_feed["publications"][:-1])
    shelf = respx.get(SHELF_URL).respond(200, json=shorter)
    _button(at, "Refresh").click().run()

    assert not at.exception
    assert not at.error
    assert [m.value for m in at.metric] == ["2", "0", "1"]
    assert shelf.calls.last.request.headers["Authorization"] == "Bearer tok"
    assert token.call_count == 1  # No new sign-in.

    # An expired token keeps the old shelf on screen and says what to do.
    respx.get(SHELF_URL).respond(401, json={"title": "Expired"})
    _button(at, "Refresh").click().run()

    assert not at.exception
    assert any("Look them up again" in e.value for e in at.error)
    assert [m.value for m in at.metric] == ["2", "0", "1"]
