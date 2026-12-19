from __future__ import annotations

import csv
import io
import logging
from typing import Any

import httpx
import pytest
import respx

from palace.tools.support.feed_check import (
    ATTEMPTS,
    FeedError,
    FeedReport,
    Severity,
    Subject,
    check_page,
    feed_client,
    fetch_license_documents,
    fetch_page,
    issues_csv,
    next_page_url,
    page_count,
    summary_text,
)
from palace.tools.validation.opds import OPDS_LOGGER_NAME

FEED_URL = "https://feed.example.com/opds2"
LICENSE_URL = "https://feed.example.com/licenses/L1"
ODL_INFO = "application/vnd.odl.info+json"


def publication(title: str, identifier: str, **metadata: Any) -> dict[str, Any]:
    return {
        "metadata": {
            "@type": "http://schema.org/Book",
            "title": title,
            "identifier": identifier,
            **metadata,
        },
        "links": [
            {
                "rel": "http://opds-spec.org/acquisition",
                "href": f"https://feed.example.com/books/{identifier}.epub",
                "type": "application/epub+zip",
            }
        ],
        "images": [
            {"href": "https://feed.example.com/cover.jpg", "type": "image/jpeg"}
        ],
    }


def odl_publication(title: str, identifier: str) -> dict[str, Any]:
    pub = publication(title, identifier)
    pub["links"] = [
        {
            "rel": "self",
            "href": f"https://feed.example.com/books/{identifier}",
            "type": "application/opds-publication+json",
        }
    ]
    pub["licenses"] = [
        {
            "metadata": {
                "identifier": "L1",
                "format": "application/epub+zip",
                "created": "2020-01-01T00:00:00Z",
                "terms": {},
                "protection": {},
            },
            "links": [{"rel": "self", "href": LICENSE_URL, "type": ODL_INFO}],
        }
    ]
    return pub


def feed_page_json(
    *publications: dict[str, Any], next_href: str | None = None
) -> dict[str, Any]:
    links = [{"rel": "self", "href": FEED_URL, "type": "application/opds+json"}]
    if next_href:
        links.append(
            {"rel": "next", "href": next_href, "type": "application/opds+json"}
        )
    return {
        "metadata": {"title": "Feed", "numberOfItems": 25, "itemsPerPage": 10},
        "links": links,
        "publications": list(publications),
    }


def sample_page() -> dict[str, Any]:
    return feed_page_json(
        publication("Good Book", "urn:good", language="en"),
        publication("Bad Date", "urn:date", published="someday"),
        publication("Bad Date Too", "urn:date2", published="soon"),
        publication("Odd Language", "urn:lang1", language="xx-nonsense"),
        publication("Odder Language", "urn:lang2", language="zz-nonsense"),
        publication("Odd Type", "urn:type", **{"@type": "http://schema.org/Bogus"}),
    )


class TestCheckPage:
    def test_problems_are_grouped_by_kind(self) -> None:
        count, licenses, issues = check_page(FEED_URL, sample_page())
        report = FeedReport(url=FEED_URL, publications=count, issues=issues)

        assert (count, licenses) == (6, 0)
        groups = {g.kind: g for g in report.groups()}
        assert set(groups) == {
            "metadata.published isn't a valid date and time",
            "metadata.language: Invalid language code '…'",
            "@type '…' is not a valid PublicationType.",
        }
        dates = groups["metadata.published isn't a valid date and time"]
        assert dates.severity is Severity.ERROR
        assert [i.title for i in dates.issues] == ["Bad Date", "Bad Date Too"]
        assert dates.items_affected == 2
        assert (
            groups["metadata.language: Invalid language code '…'"].items_affected == 2
        )
        warning = groups["@type '…' is not a valid PublicationType."]
        assert warning.severity is Severity.WARNING
        # The detail keeps the parser's own words, value and all.
        assert "http://schema.org/Bogus" in warning.issues[0].detail
        # Errors come before warnings.
        assert report.groups()[-1].severity is Severity.WARNING
        assert report.publications_with(Severity.ERROR) == 4
        assert report.publications_with(Severity.WARNING) == 1

    def test_the_parser_logger_is_put_back(self) -> None:
        logger = logging.getLogger(OPDS_LOGGER_NAME)
        before = (list(logger.handlers), logger.level, logger.propagate)

        check_page(FEED_URL, sample_page())

        assert (list(logger.handlers), logger.level, logger.propagate) == before

    def test_an_unreadable_page_is_one_problem(self) -> None:
        count, _, issues = check_page(FEED_URL, {"metadata": {}, "publications": 7})

        assert count == 0
        assert issues
        assert all(i.subject is Subject.FEED_PAGE for i in issues)
        assert FeedReport(url=FEED_URL, issues=issues).pages_with_errors() == 1

    def test_license_documents_are_checked(self) -> None:
        page = feed_page_json(odl_publication("ODL Book", "urn:odl"))
        page["publications"][0]["licenses"][0]["license_document"] = {
            "identifier": "L1",
            "status": "available",
            "checkouts": {},
        }

        _, licenses, issues = check_page(FEED_URL, page)

        assert licenses == 1
        # The rule's own long values stay; nothing between them is blanked.
        [links] = [i.kind for i in issues if i.kind.startswith("licenses[]")]
        assert links == (
            "licenses[].links: No links found with "
            "rel='http://opds-spec.org/acquisition/borrow' and "
            "type='application/vnd.readium.license.status.v1.0+json'"
        )
        license_issues = [i for i in issues if i.subject is Subject.LICENSE]
        assert [i.kind for i in license_issues] == [
            "License document: checkouts.available is missing"
        ]
        assert license_issues[0].license_url == LICENSE_URL


class TestFetching:
    @respx.mock
    def test_reads_a_page(self) -> None:
        respx.get(FEED_URL).respond(200, json=sample_page())
        with feed_client(None) as client:
            page = fetch_page(client, FEED_URL)
        assert len(page["publications"]) == 6

    @respx.mock
    def test_retries_server_errors_then_gives_up(self) -> None:
        route = respx.get(FEED_URL).respond(503)
        with feed_client(None) as client, pytest.raises(FeedError) as error:
            fetch_page(client, FEED_URL)
        assert route.call_count == ATTEMPTS
        assert "didn't answer properly" in error.value.plain

    @respx.mock
    def test_a_network_blip_is_retried(self) -> None:
        respx.get(FEED_URL).mock(
            side_effect=[httpx.ConnectError("blip"), httpx.Response(200, json={})]
        )
        with feed_client(None) as client:
            assert fetch_page(client, FEED_URL) == {}

    @pytest.mark.parametrize(
        "response, expected",
        [
            (httpx.Response(401), "needs a sign-in"),
            (httpx.Response(404), "no feed at that address"),
            (httpx.Response(200, text="<feed/>"), "isn't JSON"),
            (httpx.Response(200, json=[1, 2]), "doesn't return an OPDS 2 feed"),
        ],
    )
    @respx.mock
    def test_problems_are_explained(
        self, response: httpx.Response, expected: str
    ) -> None:
        respx.get(FEED_URL).mock(return_value=response)
        with feed_client(None) as client, pytest.raises(FeedError) as error:
            fetch_page(client, FEED_URL)
        assert expected in error.value.plain

    def test_paging(self) -> None:
        page = feed_page_json(next_href="?page=2")
        assert next_page_url(page, FEED_URL) == FEED_URL + "?page=2"
        assert next_page_url(feed_page_json(), FEED_URL) is None
        assert page_count(page) == 3
        assert page_count({"metadata": {}}) is None

    @respx.mock
    async def test_license_documents_are_embedded_or_reported(self) -> None:
        missing = "https://feed.example.com/licenses/L2"
        good, bad = odl_publication("Good", "urn:1"), odl_publication("Gone", "urn:2")
        bad["licenses"][0]["links"][0]["href"] = missing
        respx.get(LICENSE_URL).respond(200, json={"identifier": "L1"})
        respx.get(missing).respond(404)

        failures = await fetch_license_documents(
            [good, bad], page_url=FEED_URL, auth=None
        )

        assert good["licenses"][0]["license_document"] == {"identifier": "L1"}
        assert "license_document" not in bad["licenses"][0]
        [failure] = failures
        assert failure.kind == "License document couldn't be fetched"
        assert failure.title == "Gone"
        assert failure.page_url == FEED_URL  # So it counts with its publication.
        assert "HTTP 404" in failure.detail


def test_reports() -> None:
    count, _, issues = check_page(FEED_URL, sample_page())
    report = FeedReport(
        url=FEED_URL, pages=[FEED_URL], total_pages=3, publications=count, issues=issues
    )

    rows = list(csv.DictReader(io.StringIO(issues_csv(report).decode("utf-8-sig"))))
    assert len(rows) == len(issues)
    assert rows[0]["feed_page"] == FEED_URL

    summary = summary_text(report)
    assert "Checked the first 1 page of 3: 6 publications." in summary
    assert "Publications with errors: 4" in summary
    assert (
        "- [error] metadata.published isn't a valid date and time: 2 affected"
        in summary
    )
