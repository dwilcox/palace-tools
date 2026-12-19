"""Drive the feed check page against a fake two-page feed."""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any

import pytest
import respx

from tests.palace_tools.support.test_feed_check import (
    FEED_URL,
    feed_page_json,
    publication,
    sample_page,
)

streamlit_testing = pytest.importorskip("streamlit.testing.v1")

_spec = find_spec("palace.tools.web.support_app")
assert _spec is not None and _spec.origin is not None
APP_PATH = _spec.origin
PAGE_2 = FEED_URL + "?page=2"


def open_feed_page(monkeypatch: pytest.MonkeyPatch) -> Any:
    # The app opens on the bookshelf page, whose sidebar reads the registry.
    at = streamlit_testing.AppTest.from_file(APP_PATH, default_timeout=10)
    monkeypatch.setenv("PALACE_REGISTRY_URL", "https://registry.example.com")
    respx.get("https://registry.example.com/libraries").respond(
        200, json={"catalogs": []}
    )
    at.run()
    at.radio[0].set_value("Feed check").run()
    assert not at.exception
    return at


def check(at: Any, url: str, pages: int = 5) -> None:
    [address] = [t for t in at.text_input if t.label == "Feed address"]
    address.input(url)
    at.number_input[0].set_value(pages)
    [submit] = [b for b in at.button if b.label == "Check feed"]
    submit.click().run()
    assert not at.exception


@respx.mock
def test_checks_every_page_and_groups_problems(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = sample_page()
    first["links"].append(
        {"rel": "next", "href": "?page=2", "type": "application/opds+json"}
    )
    # Page 2 first: a route without a query matches any query.
    respx.get(PAGE_2).respond(
        200, json=feed_page_json(publication("Late Date", "urn:late", published="x"))
    )
    respx.get(FEED_URL).respond(200, json=first)
    at = open_feed_page(monkeypatch)

    check(at, FEED_URL)

    assert [m.value for m in at.metric] == ["7", "5", "1", "0"]
    assert [e.title for e in at.error] == ["5 publications with errors"]
    assert "Checked every page of the feed (2)." in [c.value for c in at.caption]
    summary = at.code[-1].value
    assert "metadata.published isn't a valid date and time: 3 affected" in summary

    # Hiding a known problem takes it out of the counts and the report.
    hide = at.multiselect[0]
    hide.set_value(["metadata.published isn't a valid date and time"]).run()
    assert [m.value for m in at.metric] == ["7", "2", "1", "0"]
    assert "published" not in at.code[-1].value


@respx.mock
def test_stops_at_the_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    first = sample_page()
    first["links"].append(
        {"rel": "next", "href": "?page=2", "type": "application/opds+json"}
    )
    page_2 = respx.get(PAGE_2).respond(200, json=feed_page_json())
    respx.get(FEED_URL).respond(200, json=first)
    at = open_feed_page(monkeypatch)

    check(at, FEED_URL, pages=1)

    assert not page_2.called
    assert any(c.value.startswith("Checked the first 1 page of 3.") for c in at.caption)


@respx.mock
def test_a_feed_that_needs_a_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    respx.get(FEED_URL).respond(401)
    at = open_feed_page(monkeypatch)

    check(at, FEED_URL)

    assert any("needs a sign-in" in e.value for e in at.error)
    assert not at.metric
