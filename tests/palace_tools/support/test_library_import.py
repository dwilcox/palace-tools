from __future__ import annotations

import csv
import io
import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import requests
import respx

from palace.tools.cli.import_libraries_from_csv import LibraryImportInfo, UploadResult
from palace.tools.services.registry import RegistryLibrary
from palace.tools.support.library_import import (
    TEMPLATE_COLUMNS,
    TEMPLATE_EXAMPLE,
    CirculationManager,
    ServerError,
    check_admin_sign_in,
    check_csv,
    circulation_managers,
    find_existing,
    import_library,
    results_csv,
    server_from_text,
    template_csv,
)

SERVER = CirculationManager("https://cm.staging.example.org")


def csv_bytes(
    *rows: dict[str, str], columns: tuple[str, ...] = TEMPLATE_COLUMNS
) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return out.getvalue().encode()


def row(**overrides: str) -> dict[str, str]:
    return TEMPLATE_EXAMPLE | overrides


def response(
    status: int, body: Any = None, text: str | None = None
) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = (text if text is not None else json.dumps(body)).encode()
    return r


def library(short_name: str = "examplepl") -> LibraryImportInfo:
    return check_csv(csv_bytes(row(short_name=short_name))).libraries[0]


class TestCheckCsv:
    def test_the_template_is_ready_to_import(self) -> None:
        check = check_csv(template_csv())

        assert check.ready
        [only] = check.libraries
        assert only.name == "Example Public Library"
        assert only.facets_default_available == "now"

    def test_every_bad_row_is_reported_in_plain_words(self) -> None:
        check = check_csv(
            csv_bytes(
                row(short_name="good"),
                row(short_name="lanes", featured_lane_size="3_5"),
                row(short_name="audience", filtered_audiences="Teens"),
                row(short_name="noname", name=" ", website_url=""),
            )
        )

        assert not check.ready
        assert [r.line for r in check.bad_rows] == [3, 4, 5]
        lanes, audience, noname = (r.problems for r in check.bad_rows)
        assert lanes == ("'featured_lane_size' must be a whole number, not '3_5'.",)
        assert "Teens" in audience[0]
        assert noname == (
            "“name” is blank. It's required.",
            "“website_url” is blank. It's required.",
        )
        # The good row is still checked and ready.
        assert check.rows[0].ok

    def test_repeated_short_names_are_flagged(self) -> None:
        check = check_csv(
            csv_bytes(row(short_name="same"), row(name="Other", short_name="SAME"))
        )

        assert not check.ready
        [repeat] = check.bad_rows
        assert repeat.line == 3
        assert repeat.problems == (
            "Short name “SAME” is also used on line 2. Each library needs its own.",
        )

    @pytest.mark.parametrize(
        "data, expected",
        [
            (b"", "The file is empty"),
            (csv_bytes(), "no libraries under it"),
            ("name\n€".encode("cp1252"), "isn't saved as UTF-8"),
            (
                csv_bytes(row(), columns=TEMPLATE_COLUMNS[1:]),
                "required columns are missing: name",
            ),
        ],
    )
    def test_file_problems(self, data: bytes, expected: str) -> None:
        check = check_csv(data)

        assert check.file_problem is not None
        assert expected in check.file_problem
        assert not check.ready


class TestServers:
    def test_servers_come_from_the_registry_test_servers_first(self) -> None:
        libraries = [
            RegistryLibrary("A", "https://cm.example.org/a/authentication_document"),
            RegistryLibrary("B", "https://cm.example.org/b/authentication_document"),
            RegistryLibrary("C", "https://cm.staging.example.org/c/auth"),
            RegistryLibrary("No link", None),
        ]

        servers = circulation_managers(libraries)

        assert [(s.host, s.library_count, s.looks_like_test) for s in servers] == [
            ("cm.staging.example.org", 1, True),
            ("cm.example.org", 2, False),
        ]

    @pytest.mark.parametrize(
        "text, expected",
        [
            ("cm.example.org", "https://cm.example.org"),
            (" https://cm.example.org/admin/web ", "https://cm.example.org"),
            ("http://localhost:6500/", "http://localhost:6500"),
            ("not a url", None),
            ("ftp://cm.example.org", None),
        ],
    )
    def test_typed_server_addresses(self, text: str, expected: str | None) -> None:
        server = server_from_text(text)
        assert (server.base_url if server else None) == expected

    def test_sign_in_check_sends_an_empty_import(self) -> None:
        empty = response(
            200, {"result": "success", "created": [], "skipped": [], "errors": []}
        )
        with patch.object(requests, "post", return_value=empty) as post:
            check_admin_sign_in(SERVER, "admin@example.org", "secret")

        assert post.call_args.args == (
            "https://cm.staging.example.org/admin/libraries/import",
        )
        # No libraries, so nothing can be created.
        assert post.call_args.kwargs["json"] == {"libraries": []}
        assert post.call_args.kwargs["auth"] == ("admin@example.org", "secret")

    @pytest.mark.parametrize(
        "result, expected",
        [
            (response(401, text="no"), "didn't accept that admin email and password"),
            (response(403, text="no"), "isn't a system admin"),
            (response(404, text="<html>"), "doesn't have the library import feature"),
            (response(200, text="<html>"), "didn't expect"),
            (response(500, text="boom"), "didn't expect"),
            (requests.ConnectionError("down"), "Couldn't reach cm.staging"),
        ],
    )
    def test_sign_in_problems_are_explained(self, result: Any, expected: str) -> None:
        mock: dict[str, Any] = (
            {"side_effect": result}
            if isinstance(result, Exception)
            else {"return_value": result}
        )
        with patch.object(requests, "post", **mock):
            with pytest.raises(ServerError) as error:
                check_admin_sign_in(SERVER, "a", "b")

        assert expected in error.value.plain

    @respx.mock
    async def test_find_existing_reads_public_pages(self) -> None:
        base = "https://cm.staging.example.org"
        respx.get(f"{base}/there/authentication_document").respond(200, json={})
        respx.get(f"{base}/new/authentication_document").respond(404, json={})
        respx.get(f"{base}/There/authentication_document").respond(404, json={})
        respx.get(f"{base}/flaky/authentication_document").respond(502)
        respx.get(f"{base}/down/authentication_document").mock(
            side_effect=httpx.ConnectError("nope")
        )
        respx.get(f"{base}/a%2Fb/authentication_document").respond(404, json={})

        found = await find_existing(
            SERVER, ["there", "new", "There", "flaky", "down", "a/b", "there"]
        )

        assert found == {
            "there": True,
            "new": False,
            # Short names are matched exactly, as the import matches them.
            "There": False,
            "flaky": None,
            "down": None,
            "a/b": False,
        }
        # Each name is looked up once, and no request carries a sign-in.
        assert len(respx.calls) == 6
        assert not any("Authorization" in c.request.headers for c in respx.calls)


class TestImport:
    def test_created_and_skipped(self) -> None:
        created = response(200, {"created": [{}], "skipped": [], "errors": []})
        skipped = response(200, {"created": [], "skipped": [{}], "errors": []})
        with patch.object(requests, "post", side_effect=[created, skipped]) as post:
            first = import_library(SERVER, "a", "b", library("one"))
            second = import_library(SERVER, "a", "b", library("two"))

        assert (first.result, first.stopped) == (UploadResult.CREATED, False)
        assert first.messages == ("Created library Example Public Library.",)
        assert second.result is UploadResult.SKIPPED
        assert post.call_args.kwargs["url"] == (
            "https://cm.staging.example.org/admin/libraries/import"
        )

    def test_a_server_failure_stops_the_run(self) -> None:
        with patch.object(requests, "post", return_value=response(502, text="bad")):
            step = import_library(SERVER, "a", "b", library())

        assert step.stopped
        assert step.result is UploadResult.FAILED
        assert "may or may not have been created" in step.messages[-1]

    def test_results_csv(self) -> None:
        refused = response(
            207, {"created": [], "skipped": [], "errors": [{"error": "Bad genre"}]}
        )
        with patch.object(requests, "post", return_value=refused):
            step = import_library(SERVER, "a", "b", library())

        rows = list(csv.reader(io.StringIO(results_csv([step]).decode("utf-8-sig"))))

        assert rows == [
            ["name", "short_name", "result", "details"],
            [
                "Example Public Library",
                "examplepl",
                "failed",
                "Example Public Library: Bad genre",
            ],
        ]
