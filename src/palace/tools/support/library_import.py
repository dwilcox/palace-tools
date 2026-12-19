"""Check a library import CSV and send it to a circulation manager, step by step.

The rules for the CSV live in ``import-libraries-from-csv``. This module reuses
them, but returns every finding as data, so a page can show all of them at once
and in plain words, instead of printing them and stopping.
"""

from __future__ import annotations

import asyncio
import csv
import io
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx
import requests
from pydantic import ValidationError

from palace.tools.cli.import_libraries_from_csv import (
    CONNECT_TIMEOUT_SECONDS,
    DEFAULT_READ_TIMEOUT_SECONDS,
    OPTIONAL_COLUMNS,
    REQUIRED_COLUMNS,
    CsvFileError,
    CsvRowError,
    LibraryImportInfo,
    UploadError,
    UploadResult,
    _check_columns,
    _row_to_library,
    upload_library_to_palace,
    upload_outcome,
)
from palace.tools.constants import DEFAULT_ASYNC_TIMEOUT
from palace.tools.services.registry import RegistryLibrary

TEMPLATE_COLUMNS: tuple[str, ...] = REQUIRED_COLUMNS + OPTIONAL_COLUMNS

# One filled-in row, so the template shows what each cell looks like. It matches
# the first row of samples/sample_library_import.csv.
TEMPLATE_EXAMPLE: dict[str, str] = {
    "name": "Example Public Library",
    "short_name": "examplepl",
    "website_url": "https://www.example.org",
    "patron_support_email": "help@example.org",
    "large_collection_languages": "en",
    "small_collection_languages": "es",
    "enabled_entry_points": "All,Book,Audio",
    "facets_default_order": "added",
    "description": "Free ebooks and audiobooks for Example County",
    "featured_lane_size": "35",
    "facets_default_available": "Available now",
    "filtered_audiences": "Research",
    "filtered_categories": "Erotica,Horror",
}

# Words in a server's name that mean it isn't the live service. Only a guess
# from the name: the page says so, and asks before importing either way.
_TEST_SERVER_WORDS = frozenset(
    {"dev", "development", "local", "localhost", "qa", "sandbox", "staging", "test"}
)


def template_csv() -> bytes:
    """A CSV with every column the importer reads and one example row."""
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=TEMPLATE_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerow(TEMPLATE_EXAMPLE)
    # With a byte order mark, so Excel opens it as UTF-8.
    return out.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------- checking


@dataclass(frozen=True)
class RowCheck:
    line: int  # The line in the file, counting the heading row as line 1.
    name: str
    short_name: str
    library: LibraryImportInfo | None
    problems: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.library is not None and not self.problems


@dataclass(frozen=True)
class CsvCheck:
    rows: tuple[RowCheck, ...] = ()
    file_problem: str | None = None

    @property
    def bad_rows(self) -> list[RowCheck]:
        return [row for row in self.rows if not row.ok]

    @property
    def libraries(self) -> list[LibraryImportInfo]:
        return [row.library for row in self.rows if row.library is not None]

    @property
    def ready(self) -> bool:
        """True when every row can be sent. Like the command, it's all or none."""
        return self.file_problem is None and bool(self.rows) and not self.bad_rows


def check_csv(data: bytes) -> CsvCheck:
    """Check the whole file and report every problem, not just the first."""
    try:
        # utf-8-sig: Excel and Google Sheets both write a byte order mark.
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return CsvCheck(
            file_problem="This file isn't saved as UTF-8 text. In Excel, save it as "
            "“CSV UTF-8”. In Google Sheets, use File → Download → CSV."
        )

    reader = csv.DictReader(io.StringIO(text, newline=""))
    if reader.fieldnames is None:
        return CsvCheck(file_problem="The file is empty: it has no heading row.")
    reader.fieldnames = [name.strip() for name in reader.fieldnames]
    try:
        _check_columns(list(reader.fieldnames))
    except CsvFileError as e:
        return CsvCheck(file_problem=str(e))

    rows: list[RowCheck] = []
    for row in reader:
        name = (row.get("name") or "").strip()
        short_name = (row.get("short_name") or "").strip()
        try:
            library: LibraryImportInfo | None = _row_to_library(row)
            problems: tuple[str, ...] = ()
        except CsvRowError as e:
            library, problems = None, _plain_problems(e)
        rows.append(
            RowCheck(reader.line_num, name, short_name, library, problems=problems)
        )

    if not rows:
        return CsvCheck(
            file_problem="The file has a heading row but no libraries under it."
        )
    return CsvCheck(rows=tuple(_flag_repeated_short_names(rows)))


def _plain_problems(error: CsvRowError) -> tuple[str, ...]:
    # The command wraps pydantic's error in its own; unwrap it to say which
    # cells are wrong, one problem each, instead of pydantic's report.
    validation = error.__context__
    if not isinstance(validation, ValidationError):
        return (str(error),)
    problems = []
    for detail in validation.errors():
        column = ".".join(str(part) for part in detail["loc"][:1])
        if detail["type"] == "missing" or detail.get("input") is None:
            problems.append(f"“{column}” is blank. It's required.")
        else:
            problems.append(f"“{column}”: {detail['msg']}.")
    return tuple(problems)


def _flag_repeated_short_names(rows: Sequence[RowCheck]) -> Iterable[RowCheck]:
    # The circulation manager would quietly skip the second one, so a repeated
    # short name is almost always a copy-and-paste slip.
    first_line: dict[str, int] = {}
    for row in rows:
        key = row.short_name.lower()
        if key and key in first_line:
            yield RowCheck(
                row.line,
                row.name,
                row.short_name,
                row.library,
                problems=row.problems
                + (
                    f"Short name “{row.short_name}” is also used on line "
                    f"{first_line[key]}. Each library needs its own.",
                ),
            )
            continue
        if key:
            first_line[key] = row.line
        yield row


# ---------------------------------------------------------------- servers


@dataclass(frozen=True)
class CirculationManager:
    base_url: str
    library_count: int = 0

    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or self.base_url

    @property
    def looks_like_test(self) -> bool:
        words = self.host.replace("-", ".").split(".")
        return any(word in _TEST_SERVER_WORDS for word in words)


def circulation_managers(
    libraries: Iterable[RegistryLibrary],
) -> list[CirculationManager]:
    """The servers that registry libraries live on, test servers first."""
    counts: dict[str, int] = {}
    for library in libraries:
        if base := _base_url(library.auth_doc_url):
            counts[base] = counts.get(base, 0) + 1
    servers = [CirculationManager(url, n) for url, n in counts.items()]
    return sorted(servers, key=lambda s: (not s.looks_like_test, s.host))


def _base_url(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if any(c.isspace() for c in parts.netloc):
        return None
    return f"{parts.scheme}://{parts.netloc}"


def server_from_text(text: str) -> CirculationManager | None:
    """A server someone typed in, or None if it isn't a web address."""
    text = text.strip()
    if "://" not in text:
        text = "https://" + text
    base = _base_url(text)
    return CirculationManager(base) if base else None


class ServerError(Exception):
    """The server couldn't be used. ``plain`` is meant for operations staff."""

    def __init__(self, plain: str, technical: str = "") -> None:
        super().__init__(plain)
        self.plain = plain
        self.technical = technical


def check_admin_sign_in(
    server: CirculationManager, username: str, password: str
) -> None:
    """Prove the address and the admin sign-in work, without changing anything.

    The import endpoint is the only admin API that takes an email and password
    directly; the rest need a browser session. So this sends it an empty list
    of libraries: the server signs the admin in, checks they're a system admin,
    and answers that it created nothing.
    """
    url = f"{server.base_url}/admin/libraries/import"
    try:
        response = requests.post(
            url,
            json={"libraries": []},
            auth=(username, password),
            timeout=(CONNECT_TIMEOUT_SECONDS, 60),
        )
    except requests.RequestException as e:
        raise ServerError(
            f"Couldn't reach {server.host}. Check the address, and that you're "
            "on a network that can see it.",
            technical=repr(e),
        ) from e

    technical = f"HTTP {response.status_code} from {url}\n{response.text[:500]}"
    if response.status_code == 401:
        raise ServerError(
            f"{server.host} didn't accept that admin email and password.",
            technical=technical,
        )
    if response.status_code == 403:
        raise ServerError(
            f"That account signed in, but it isn't a system admin on {server.host}. "
            "Only system admins can import libraries.",
            technical=technical,
        )
    if response.status_code in (404, 405):
        raise ServerError(
            f"{server.host} doesn't have the library import feature. It may be "
            "running an older version of the circulation manager.",
            technical=technical,
        )
    try:
        body = response.json()
        ok = response.status_code == 200 and not body.get("created")
    except (ValueError, AttributeError):
        ok = False
    if not ok:
        raise ServerError(
            f"{server.host} gave an answer this tool didn't expect. Is it a Palace "
            "circulation manager?",
            technical=technical,
        )


# The public pages are read for every row, so a few at a time keeps a long
# file quick without leaning on the server.
_LOOKUPS_AT_ONCE = 8


async def find_existing(
    server: CirculationManager,
    short_names: Iterable[str],
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, bool | None]:
    """Whether a library with each short name is already on the server.

    Reads each library's public authentication document, which needs no
    sign-in. The import matches short names exactly, and so does this.
    ``None`` means it couldn't tell.
    """
    names = list(dict.fromkeys(short_names))
    limit = asyncio.Semaphore(_LOOKUPS_AT_ONCE)

    async def exists(client: httpx.AsyncClient, short_name: str) -> bool | None:
        url = f"{server.base_url}/{quote(short_name, safe='')}/authentication_document"
        async with limit:
            try:
                response = await client.get(url)
            except httpx.HTTPError:
                return None
        if response.status_code == 200:
            return True
        if response.status_code == 404:
            return False
        return None

    async def check_all(client: httpx.AsyncClient) -> dict[str, bool | None]:
        found = await asyncio.gather(*(exists(client, name) for name in names))
        return dict(zip(names, found))

    if http_client is not None:
        return await check_all(http_client)
    async with httpx.AsyncClient(
        timeout=DEFAULT_ASYNC_TIMEOUT, follow_redirects=True
    ) as client:
        return await check_all(client)


# ---------------------------------------------------------------- importing


@dataclass(frozen=True)
class ImportStep:
    library: LibraryImportInfo
    result: UploadResult
    messages: tuple[str, ...]
    # True when the server couldn't be used at all, so the run should stop.
    stopped: bool = False


def import_library(
    server: CirculationManager,
    username: str,
    password: str,
    library: LibraryImportInfo,
    read_timeout: float = DEFAULT_READ_TIMEOUT_SECONDS,
) -> ImportStep:
    """Send one library, and say what happened to it."""
    try:
        response = upload_library_to_palace(
            server.base_url, username, password, library, read_timeout=read_timeout
        )
        outcome = upload_outcome(library, response)
    except UploadError as e:
        return ImportStep(
            library,
            UploadResult.FAILED,
            (
                str(e),
                "The import stopped here. This library may or may not have been "
                "created: check the admin interface before trying it again.",
            ),
            stopped=True,
        )
    return ImportStep(library, outcome.result, outcome.messages)


def results_csv(steps: Iterable[ImportStep]) -> bytes:
    """What happened to each library, to attach to a ticket or send on."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(["name", "short_name", "result", "details"])
    for step in steps:
        writer.writerow(
            [
                step.library.name,
                step.library.short_name,
                step.result.value,
                " ".join(step.messages),
            ]
        )
    return out.getvalue().encode("utf-8-sig")
