"""Check a distributor's OPDS 2 or OPDS 2 + ODL feed, page by page.

``validate-feed`` prints one block of text per problem. This returns every
problem as data, sorted into kinds ("metadata.published isn't a valid date"),
so a page can show how many publications each kind affects and which.
"""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urljoin

import httpx
from pydantic import TypeAdapter, ValidationError

from palace.opds.odl.info import LicenseInfo
from palace.opds.odl.odl import Opds2OrOpds2WithOdlPublication
from palace.opds.opds2 import PublicationFeedNoValidation

from palace.tools.constants import DEFAULT_USER_AGENT
from palace.tools.feeds.odl import LICENSE_DOCUMENT_KEY, iter_license_info_links
from palace.tools.feeds.opds import AuthType, OAuthAuth
from palace.tools.utils.logging import LogCapture
from palace.tools.validation.opds import OPDS_LOGGER_NAME

FEED_ACCEPT = "application/opds+json, application/json;q=0.9, */*;q=0.1"
ATTEMPTS = 3
LICENSE_CONNECTIONS = 10

# The parser picks OPDS 2 or ODL for each publication and names its choice
# first in every error's location. That's noise to a reader, so it's dropped.
_UNION_TAGS = frozenset({"OdlPublication", "Opds2Publication"})

_PLAIN: dict[str, str] = {
    "missing": "is missing",
    "too_short": "is empty",
    "string_type": "should be text",
    "int_parsing": "should be a whole number",
    "int_type": "should be a whole number",
    "float_parsing": "should be a number",
    "bool_parsing": "should be true or false",
    "url_parsing": "isn't a valid web address",
    "url_type": "isn't a valid web address",
    "url_scheme": "isn't a valid web address",
    "date_parsing": "isn't a valid date",
    "date_from_datetime_parsing": "isn't a valid date",
    "datetime_parsing": "isn't a valid date and time",
    "datetime_from_date_parsing": "isn't a valid date and time",
    "datetime_type": "isn't a valid date and time",
    "extra_forbidden": "isn't allowed here",
    "model_type": "has the wrong shape",
    "dict_type": "has the wrong shape",
    "list_type": "should be a list",
}


class Severity(StrEnum):
    ERROR = "error"  # The Palace Manager can't import the item as it stands.
    WARNING = "warning"  # Imported, but something in it was dropped or guessed.


class Subject(StrEnum):
    FEED_PAGE = "feed page"
    PUBLICATION = "publication"
    LICENSE = "license document"


@dataclass(frozen=True)
class Issue:
    severity: Severity
    subject: Subject
    kind: str  # What the problem is, worded the same for every case of it.
    detail: str  # The parser's own words, for the distributor's developers.
    title: str = ""
    identifier: str = ""
    page_url: str = ""
    license_url: str = ""


@dataclass(frozen=True)
class IssueGroup:
    kind: str
    severity: Severity
    subject: Subject
    issues: tuple[Issue, ...]

    @property
    def items_affected(self) -> int:
        return len({(i.page_url, i.identifier, i.title) for i in self.issues})


@dataclass
class FeedReport:
    url: str
    pages: list[str] = field(default_factory=list)
    total_pages: int | None = None  # As the feed's first page says, if it does.
    complete: bool = False  # Every page was read.
    stopped_by: str | None = None  # Why reading stopped early, if it did.
    publications: int = 0
    licenses_checked: int = 0
    issues: list[Issue] = field(default_factory=list)

    def groups(self) -> list[IssueGroup]:
        by_kind: dict[tuple[Severity, Subject, str], list[Issue]] = {}
        for issue in self.issues:
            by_kind.setdefault((issue.severity, issue.subject, issue.kind), []).append(
                issue
            )
        groups = [
            IssueGroup(kind, severity, subject, tuple(issues))
            for (severity, subject, kind), issues in by_kind.items()
        ]
        return sorted(
            groups,
            key=lambda g: (g.severity is not Severity.ERROR, -len(g.issues), g.kind),
        )

    def pages_with_errors(self) -> int:
        return len({i.page_url for i in self.issues if i.subject is Subject.FEED_PAGE})

    def publications_with(self, severity: Severity) -> int:
        return len(
            {
                (i.page_url, i.identifier, i.title)
                for i in self.issues
                if i.severity is severity and i.subject is not Subject.FEED_PAGE
            }
        )


# ---------------------------------------------------------------- fetching


class FeedError(Exception):
    """The feed couldn't be read. ``plain`` is meant for operations staff."""

    def __init__(self, plain: str, technical: str = "") -> None:
        super().__init__(plain)
        self.plain = plain
        self.technical = technical


def build_auth(
    url: str, auth_type: AuthType, username: str, password: str
) -> httpx.Auth | None:
    if auth_type is AuthType.NONE:
        return None
    if not username or not password:
        raise FeedError("Enter the feed's username and password, or choose no sign-in.")
    if auth_type is AuthType.BASIC:
        return httpx.BasicAuth(username, password)
    return OAuthAuth(username, password, feed_url=url)


def feed_client(auth: httpx.Auth | None) -> httpx.Client:
    return httpx.Client(
        auth=auth,
        headers={"Accept": FEED_ACCEPT, "User-Agent": DEFAULT_USER_AGENT},
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
    )


def fetch_page(client: httpx.Client, url: str) -> dict[str, Any]:
    """Read one page of the feed, trying again if the network hiccups."""
    last: Exception | None = None
    for _ in range(ATTEMPTS):
        try:
            response = client.get(url)
        except httpx.HTTPError as e:
            last = e
            continue
        except SystemExit as e:
            # The OAuth helper exits the program when sign-in fails, which
            # suits the command line but would stop this page dead.
            raise FeedError(
                "The feed didn't accept that username and password, or doesn't "
                "offer the sign-in chosen.",
                technical=f"OAuth sign-in failed for {url} (exit {e.code})",
            ) from None
        if response.status_code >= 500:
            last = httpx.HTTPStatusError(
                f"HTTP {response.status_code}",
                request=response.request,
                response=response,
            )
            continue
        return _page_from(response)

    raise FeedError(
        "Couldn't read the feed: the distributor's server didn't answer properly "
        f"after {ATTEMPTS} tries. It may be down; try again later.",
        technical=f"{url}\n{last!r}",
    )


def _page_from(response: httpx.Response) -> dict[str, Any]:
    url = str(response.request.url)
    technical = f"HTTP {response.status_code} from {url}\n{response.text[:500]}"
    if response.status_code in (401, 403):
        raise FeedError(
            "The feed needs a sign-in, or didn't accept the one given. Check the "
            "username, password and sign-in type under “This feed needs a sign-in”.",
            technical=technical,
        )
    if response.status_code == 404:
        raise FeedError("There's no feed at that address.", technical=technical)
    if response.status_code != 200:
        raise FeedError(
            f"The distributor's server answered with an error ({response.status_code}).",
            technical=technical,
        )
    try:
        data = response.json()
    except ValueError:
        raise FeedError(
            "That address doesn't return an OPDS 2 feed: it isn't JSON. It may be "
            "an OPDS 1 (XML) feed or a web page.",
            technical=technical,
        ) from None
    if not isinstance(data, dict):
        raise FeedError(
            "That address doesn't return an OPDS 2 feed.", technical=technical
        )
    return data


def next_page_url(page: dict[str, Any], current_url: str) -> str | None:
    for link in page.get("links") or []:
        if isinstance(link, dict) and link.get("rel") == "next" and link.get("href"):
            return urljoin(current_url, str(link["href"]))
    return None


def page_count(first_page: dict[str, Any]) -> int | None:
    metadata = first_page.get("metadata") or {}
    items, per_page = metadata.get("numberOfItems"), metadata.get("itemsPerPage")
    if isinstance(items, int) and isinstance(per_page, int) and per_page > 0:
        return max(1, math.ceil(items / per_page))
    return None


async def fetch_license_documents(
    publications: list[dict[str, Any]],
    *,
    page_url: str,
    auth: httpx.Auth | None,
    connections: int = LICENSE_CONNECTIONS,
) -> list[Issue]:
    """Fetch each license's info document and embed it, as validate-feed does.

    A document that can't be fetched is a problem in its own right (the
    Palace Manager needs it to lend the book), so it's reported, not raised.
    """
    targets = list(iter_license_info_links(publications))
    if not targets:
        return []
    limit = asyncio.Semaphore(connections)
    failures: list[Issue] = []

    async def fetch(
        client: httpx.AsyncClient,
        publication: dict[str, Any],
        license_: dict[str, Any],
        href: str,
    ) -> None:
        url = urljoin(page_url, href)
        async with limit:
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    license_[LICENSE_DOCUMENT_KEY] = response.json()
                    return
                why = f"HTTP {response.status_code}"
            except (httpx.HTTPError, ValueError) as e:
                why = repr(e)
        failures.append(
            _issue(
                Severity.ERROR,
                Subject.LICENSE,
                "License document couldn't be fetched",
                f"{url}: {why}",
                publication,
                page_url=page_url,
                license_url=url,
            )
        )

    async with httpx.AsyncClient(
        auth=auth,
        headers={
            "Accept": f"{LicenseInfo.content_type()}, application/json;q=0.9",
            "User-Agent": DEFAULT_USER_AGENT,
        },
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
    ) as client:
        await asyncio.gather(*(fetch(client, p, lic, href) for p, lic, href in targets))
    return failures


# ---------------------------------------------------------------- checking

_publication_adapter: TypeAdapter[Any] = TypeAdapter(Opds2OrOpds2WithOdlPublication)
_license_adapter: TypeAdapter[LicenseInfo] = TypeAdapter(LicenseInfo)


def check_page(url: str, page: dict[str, Any]) -> tuple[int, int, list[Issue]]:
    """Check one feed page: (publications, license documents, issues)."""
    try:
        feed = PublicationFeedNoValidation.model_validate(page)
    except ValidationError as e:
        return (
            0,
            0,
            [
                Issue(
                    Severity.ERROR,
                    Subject.FEED_PAGE,
                    kind=f"Feed page: {_describe(d)}",
                    detail=str(e),
                    page_url=url,
                )
                for d in e.errors()
            ],
        )

    issues: list[Issue] = []
    licenses = 0
    with _capturing_warnings() as captured:
        for publication in feed.publications:
            captured.clear()
            try:
                _publication_adapter.validate_python(publication)
            except ValidationError as e:
                issues.extend(
                    _issue(
                        Severity.ERROR,
                        Subject.PUBLICATION,
                        _describe(d),
                        str(e),
                        publication,
                        page_url=url,
                    )
                    for d in _unique(e.errors())
                )
            issues.extend(
                _warnings(captured, Subject.PUBLICATION, publication, page_url=url)
            )

            for license_ in publication.get("licenses") or []:
                document = license_.get(LICENSE_DOCUMENT_KEY)
                if document is None:
                    continue
                licenses += 1
                license_url = _license_url(license_)
                captured.clear()
                try:
                    _license_adapter.validate_python(document)
                except ValidationError as e:
                    issues.extend(
                        _issue(
                            Severity.ERROR,
                            Subject.LICENSE,
                            f"License document: {_describe(d)}",
                            str(e),
                            publication,
                            page_url=url,
                            license_url=license_url,
                        )
                        for d in _unique(e.errors())
                    )
                issues.extend(
                    _warnings(
                        captured,
                        Subject.LICENSE,
                        publication,
                        page_url=url,
                        license_url=license_url,
                    )
                )
    return len(feed.publications), licenses, issues


def _describe(detail: Any) -> str:
    """'metadata.published isn't a valid date', from one pydantic error."""
    parts = [p for p in detail.get("loc", ()) if not _is_type_label(p)]
    path = ""
    for part in parts:
        path += "[]" if isinstance(part, int) else (f".{part}" if path else str(part))
    plain = _PLAIN.get(detail.get("type", ""))
    if plain is not None:
        return f"{path} {plain}" if path else plain

    message = str(detail.get("msg", "is invalid")).removeprefix("Value error, ")
    if detail.get("type") in ("literal_error", "enum"):
        message = f"isn't one of the allowed values ({message})"
    else:
        # Custom checks name the bad value, such as a language code. Blank
        # short values out so that every case groups together; long ones,
        # like a link relation, are part of the rule and stay.
        message = _QUOTED_VALUE.sub(_blank_if_short, message)
    return f"{path}: {message}" if path else message


# When a field can take several types, pydantic names the one it tried in the
# location, as in metadata.language.str. Those are dropped.
_TYPE_LABEL = re.compile(r"^(str|string|int|float|bool|list|dict|none)$|[\[(]")
_QUOTED_VALUE = re.compile(r"'[^']*'")


def _blank_if_short(match: re.Match[str]) -> str:
    return "'…'" if len(match.group()) <= 22 else match.group()


def _is_type_label(part: object) -> bool:
    if isinstance(part, int):
        return False
    return str(part) in _UNION_TAGS or bool(_TYPE_LABEL.search(str(part)))


def _unique(details: Iterable[Any]) -> Iterator[Any]:
    # A list of twenty bad authors is one problem with the publication, not
    # twenty, as far as counting publications goes.
    seen: set[str] = set()
    for detail in details:
        key = _describe(detail)
        if key not in seen:
            seen.add(key)
            yield detail


_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")


def _warnings(
    captured: LogCapture,
    subject: Subject,
    publication: dict[str, Any],
    **where: str,
) -> Iterator[Issue]:
    for message in dict.fromkeys(captured.get_messages()):
        # Warnings name the odd value; blank it out so that they group.
        kind = _QUOTED.sub("'…'", message.strip())
        if subject is Subject.LICENSE:
            kind = f"License document: {kind}"
        yield _issue(Severity.WARNING, subject, kind, message, publication, **where)


def _issue(
    severity: Severity,
    subject: Subject,
    kind: str,
    detail: str,
    publication: dict[str, Any],
    **where: str,
) -> Issue:
    metadata = publication.get("metadata") if isinstance(publication, dict) else None
    metadata = metadata if isinstance(metadata, dict) else {}
    return Issue(
        severity,
        subject,
        kind,
        detail,
        title=str(metadata.get("title") or ""),
        identifier=str(metadata.get("identifier") or ""),
        **where,
    )


def _license_url(license_: dict[str, Any]) -> str:
    content_type = LicenseInfo.content_type()
    for link in license_.get("links") or []:
        if link.get("rel") == "self" and link.get("type") == content_type:
            return str(link.get("href") or "")
    return ""


@contextmanager
def _capturing_warnings() -> Iterator[LogCapture]:
    """Collect the parser's warnings, and put its logger back afterwards."""
    logger = logging.getLogger(OPDS_LOGGER_NAME)
    capture = LogCapture(logging.WARNING)
    capture.setFormatter(logging.Formatter("%(message)s"))
    handlers, level, propagate = logger.handlers[:], logger.level, logger.propagate
    logger.handlers = [capture]
    logger.setLevel(logging.WARNING)
    logger.propagate = False
    try:
        yield capture
    finally:
        logger.handlers = handlers
        logger.setLevel(level)
        logger.propagate = propagate


# ---------------------------------------------------------------- reports


def issues_csv(report: FeedReport) -> bytes:
    """Every problem, one per row, to send to the distributor."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(
        [
            "severity",
            "problem",
            "title",
            "identifier",
            "feed_page",
            "license_document",
            "details",
        ]
    )
    for issue in report.issues:
        writer.writerow(
            [
                issue.severity.value,
                issue.kind,
                issue.title,
                issue.identifier,
                issue.page_url,
                issue.license_url,
                issue.detail,
            ]
        )
    return out.getvalue().encode("utf-8-sig")


def summary_text(report: FeedReport) -> str:
    """A short summary to paste into an email or a ticket."""
    pages = len(report.pages)
    scope = (
        "the whole feed"
        if report.complete
        else f"the first {pages} page{'s' if pages != 1 else ''}"
        + (f" of {report.total_pages}" if report.total_pages else "")
    )
    lines = [
        f"Feed: {report.url}",
        f"Checked {scope}: {report.publications} publications"
        + (
            f" and {report.licenses_checked} license documents."
            if report.licenses_checked
            else "."
        ),
        f"Publications with errors: {report.publications_with(Severity.ERROR)}",
        f"Publications with warnings: {report.publications_with(Severity.WARNING)}",
    ]
    groups = report.groups()
    if groups:
        lines += ["", "Problems found:"]
        for group in groups:
            lines.append(
                f"- [{group.severity.value}] {group.kind}: "
                f"{group.items_affected} affected"
            )
            example = group.issues[0]
            if example.title or example.identifier:
                lines.append(
                    f"  e.g. {example.title or '(no title)'} ({example.identifier})"
                )
    else:
        lines += ["", "No problems found."]
    return "\n".join(lines)
