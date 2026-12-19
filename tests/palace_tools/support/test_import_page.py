"""Drive the library import page, against a fake registry and server."""

from __future__ import annotations

import json
from importlib.util import find_spec
from typing import Any
from unittest.mock import patch

import pytest
import requests
import respx

from palace.tools.constants import OPDS_AUTH_DOC_REL
from tests.palace_tools.support.test_library_import import csv_bytes, row

streamlit_testing = pytest.importorskip("streamlit.testing.v1")

_spec = find_spec("palace.tools.web.support_app")
assert _spec is not None and _spec.origin is not None
APP_PATH = _spec.origin
REGISTRY_URL = "https://registry.example.com"
SERVER = "https://cm.staging.example.org"


def registry_catalog() -> dict[str, Any]:
    return {
        "catalogs": [
            {
                "metadata": {"title": "Staging Library"},
                "links": [
                    {
                        "rel": OPDS_AUTH_DOC_REL,
                        "href": f"{SERVER}/staging/authentication_document",
                    }
                ],
            }
        ]
    }


def cm_reply(status: int, body: Any) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode()
    return response


def open_import_page(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("PALACE_REGISTRY_URL", REGISTRY_URL)
    respx.get(f"{REGISTRY_URL}/libraries").respond(200, json=registry_catalog())
    respx.get(f"{REGISTRY_URL}/libraries/qa").respond(200, json=registry_catalog())
    at = streamlit_testing.AppTest.from_file(APP_PATH, default_timeout=10)
    at.run()
    at.radio[0].set_value("Library import").run()
    assert not at.exception
    return at


def upload(at: Any, data: bytes) -> None:
    at.file_uploader[0].set_value(("libraries.csv", data, "text/csv")).run()
    assert not at.exception


def statuses(at: Any) -> list[str]:
    # The first table explains the columns; the second is the uploaded rows.
    return list(at.dataframe[1].value["Status"])


def button(at: Any, label: str) -> Any:
    [match] = [b for b in at.button if b.label == label]
    return match


@respx.mock
def test_a_bad_file_goes_no_further(monkeypatch: pytest.MonkeyPatch) -> None:
    at = open_import_page(monkeypatch)
    upload(at, csv_bytes(row(short_name="good"), row(featured_lane_size="lots")))

    assert [m.value for m in at.metric] == ["2", "1", "1"]
    assert [e.title for e in at.error] == ["1 row needs fixing"]
    assert statuses(at) == ["✅ Ready", "❌ Needs fixing"]
    # No server step until every row is ready.
    assert not at.selectbox


@respx.mock
def test_check_then_import(monkeypatch: pytest.MonkeyPatch) -> None:
    at = open_import_page(monkeypatch)
    upload(
        at,
        csv_bytes(
            row(short_name="examplepl"), row(name="New Library", short_name="newpl")
        ),
    )
    assert statuses(at) == ["✅ Ready", "✅ Ready"]

    [server_label] = [o for o in at.selectbox[0].options if "staging" in o]
    assert "(test," in server_label
    at.selectbox[0].set_value(server_label).run()
    # A test server gets no "may be live" warning.
    assert not at.warning

    [email] = [t for t in at.text_input if t.label == "Admin email"]
    [password] = [t for t in at.text_input if t.label == "Admin password"]
    email.input("admin@example.org")
    password.input("secret")
    respx.get(f"{SERVER}/examplepl/authentication_document").respond(200, json={})
    respx.get(f"{SERVER}/newpl/authentication_document").respond(404, json={})
    empty = cm_reply(200, {"created": [], "skipped": [], "errors": []})
    with patch.object(requests, "post", return_value=empty) as post:
        button(at, "Sign in and check (changes nothing)").click().run()

    assert not at.exception
    assert post.call_args.kwargs["json"] == {"libraries": []}
    assert statuses(at) == [
        "⏭️ Already exists: will be left as it is",
        "🆕 Will be created",
    ]
    import_button = button(at, "Import 1 library")
    assert import_button.disabled  # Until the server is confirmed.

    at.checkbox(key="import_confirmed").check().run()
    replies = [
        cm_reply(200, {"created": [], "skipped": [{}], "errors": []}),
        cm_reply(200, {"created": [{}], "skipped": [], "errors": []}),
    ]
    with patch.object(requests, "post", side_effect=replies) as post:
        button(at, "Import 1 library").click().run()

    assert not at.exception
    assert post.call_count == 2
    assert [m.value for m in at.metric][-4:] == ["1", "1", "0", "0"]
    assert any("1 library created" in s.value for s in at.success)
    results = at.dataframe[-1].value
    assert list(results["Short name"]) == ["examplepl", "newpl"]
    # The import is over, so the admin password is gone.
    assert "import_connection" not in at.session_state
