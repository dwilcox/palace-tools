"""Get an audiobook's manifest from a loan, as the patron's app would.

For LCP audiobooks the manifest lives inside the (often very large) audiobook
zip. Rather than download the whole book, we read only the zip's directory
and the manifest entry, using HTTP range requests, and fall back to a full
download only when the server doesn't support ranges.
"""

from __future__ import annotations

import asyncio
import io
import tempfile
import zipfile
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from palace.opds.lcp.license import LicenseDocument

from palace.tools.constants import (
    DEFAULT_ASYNC_TIMEOUT,
    DEFAULT_USER_AGENT,
    LCP_AUDIOBOOK_TYPE,
    LCP_LICENSE_PUBLICATION_REL,
)
from palace.tools.support.bookshelf import AUDIOBOOK_MANIFEST_TYPE, LCP_LICENSE_TYPE
from palace.tools.utils.http.async_client import HTTPXAsyncClient

MANIFEST_MEMBER_NAME = "manifest.json"
# zipfile reads in small pieces; fetching at least this much per request keeps
# the number of round trips to a handful.
RANGE_BLOCK_SIZE = 256 * 1024


class FulfillmentError(Exception):
    """The manifest couldn't be fetched. The message is meant for people."""

    def __init__(self, plain: str, technical: str = "") -> None:
        super().__init__(plain)
        self.plain = plain
        self.technical = technical


@dataclass(frozen=True)
class FetchedManifest:
    content: bytes
    source: str  # How we got it, in words.
    bytes_downloaded: int  # Of the audiobook file itself, if any.
    audiobook_size: int | None


def clean_fulfillment_url(text: str) -> str | None:
    """The URL at the start of some pasted text, or None if there isn't one.

    People paste from wherever the URL was shown, which can bring along a
    label or the next line (for example the media types under it). A URL
    can't contain whitespace, so the URL is everything before the first space.
    """
    words = text.split()
    if not words:
        return None
    candidate = words[0].strip("<>\"'")
    try:
        url = httpx.URL(candidate)
    except httpx.InvalidURL:
        return None
    if url.scheme not in ("http", "https") or not url.host:
        return None
    return candidate


async def fetch_manifest_for_loan(
    fulfillment_url: str,
    auth_headers: Mapping[str, str],
    *,
    http_client: HTTPXAsyncClient | None = None,
) -> FetchedManifest:
    async with HTTPXAsyncClient.with_existing_client(
        existing_client=http_client, timeout=DEFAULT_ASYNC_TIMEOUT
    ) as client:
        try:
            response = await client.get(
                fulfillment_url, headers=dict(auth_headers), follow_redirects=True
            )
        except httpx.HTTPError as e:
            raise FulfillmentError(
                "Couldn't reach the server for this loan.", technical=repr(e)
            ) from e

    if response.status_code in (401, 403):
        raise FulfillmentError(
            "The library refused to open this loan for the patron. The loan may "
            "have expired, or the patron's sign-in may have timed out (look up "
            "the bookshelf again).",
            technical=_describe(response),
        )
    if response.is_error:
        raise FulfillmentError(
            "The library's server returned an error when opening this loan.",
            technical=_describe(response),
        )

    content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
    if content_type == AUDIOBOOK_MANIFEST_TYPE or _looks_like_manifest(response):
        return FetchedManifest(
            content=response.content,
            source="The library sent the audiobook manifest directly.",
            bytes_downloaded=0,
            audiobook_size=None,
        )
    if content_type == LCP_LICENSE_TYPE or _looks_like_lcp_license(response):
        return await _manifest_from_lcp_license(response)

    raise FulfillmentError(
        "This loan isn't an audiobook type the checker can read yet.",
        technical=f"Fulfillment returned Content-Type {content_type or 'none'!r}",
    )


async def _manifest_from_lcp_license(response: httpx.Response) -> FetchedManifest:
    try:
        license_document = LicenseDocument.model_validate(response.json())
    except ValueError as e:
        raise FulfillmentError(
            "The library sent an LCP license that couldn't be read.",
            technical=str(e),
        ) from e
    links = license_document.links.get_collection(
        rel=LCP_LICENSE_PUBLICATION_REL, type=LCP_AUDIOBOOK_TYPE
    )
    if not links:
        raise FulfillmentError(
            "The LCP license doesn't link to an audiobook file.",
            technical=f"No {LCP_LICENSE_PUBLICATION_REL!r} link of type {LCP_AUDIOBOOK_TYPE}",
        )
    return await asyncio.to_thread(read_manifest_from_remote_zip, str(links[0].href))


def read_manifest_from_remote_zip(
    url: str, member: str = MANIFEST_MEMBER_NAME
) -> FetchedManifest:
    """Read one member of a zip on a web server, downloading as little as possible."""
    with httpx.Client(
        headers={"User-Agent": DEFAULT_USER_AGENT},
        timeout=DEFAULT_ASYNC_TIMEOUT,
        follow_redirects=True,
    ) as client:
        try:
            remote = RemoteFile.open(client, url)
            if remote is not None:
                with zipfile.ZipFile(
                    io.BufferedReader(remote, buffer_size=RANGE_BLOCK_SIZE)
                ) as zf:
                    content = _read_member(zf, member)
                return FetchedManifest(
                    content=content,
                    source=(
                        "Read the manifest from inside the LCP audiobook file without "
                        "downloading the whole book."
                    ),
                    bytes_downloaded=remote.bytes_downloaded,
                    audiobook_size=remote.size,
                )
            return _read_member_after_full_download(client, url, member)
        except httpx.HTTPError as e:
            raise FulfillmentError(
                "Couldn't download the audiobook file.", technical=repr(e)
            ) from e
        except zipfile.BadZipFile as e:
            raise FulfillmentError(
                "The audiobook file is damaged or isn't a zip file.",
                technical=str(e),
            ) from e


def _read_member_after_full_download(
    client: httpx.Client, url: str, member: str
) -> FetchedManifest:
    with tempfile.TemporaryFile() as tmp:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                tmp.write(chunk)
            size = response.num_bytes_downloaded
        tmp.seek(0)
        with zipfile.ZipFile(tmp) as zf:
            content = _read_member(zf, member)
    return FetchedManifest(
        content=content,
        source="Downloaded the whole LCP audiobook file to read its manifest.",
        bytes_downloaded=size,
        audiobook_size=size,
    )


def _read_member(zf: zipfile.ZipFile, member: str) -> bytes:
    try:
        return zf.read(member)
    except KeyError as e:
        raise FulfillmentError(
            f"The audiobook file has no {member} inside it.",
            technical=f"Members: {', '.join(zf.namelist()[:20])}",
        ) from e


class RemoteFile(io.RawIOBase):
    """A read-only, seekable file whose bytes come from HTTP range requests."""

    def __init__(self, client: httpx.Client, url: str, size: int) -> None:
        self._client = client
        self._url = url
        self.size = size
        self._position = 0
        self.bytes_downloaded = 0

    @classmethod
    def open(cls, client: httpx.Client, url: str) -> RemoteFile | None:
        """Return a RemoteFile, or None if the server ignores range requests."""
        with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as response:
            response.raise_for_status()
            content_range = response.headers.get("Content-Range", "")
            if response.status_code != 206 or "/" not in content_range:
                # Don't read the body: it is the whole file.
                return None
            total = content_range.rsplit("/", 1)[1]
            if not total.isdigit():
                return None
        return cls(client, url, int(total))

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            self._position = offset
        elif whence == io.SEEK_CUR:
            self._position += offset
        elif whence == io.SEEK_END:
            self._position = self.size + offset
        else:
            raise ValueError(f"Invalid whence: {whence}")
        self._position = max(0, self._position)
        return self._position

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        if self._position >= self.size or len(buffer) == 0:
            return 0
        end = min(self._position + len(buffer), self.size) - 1
        response = self._client.get(
            self._url, headers={"Range": f"bytes={self._position}-{end}"}
        )
        response.raise_for_status()
        if response.status_code != 206:
            raise httpx.HTTPError("Server stopped honoring range requests.")
        data = response.content
        buffer[: len(data)] = data
        self._position += len(data)
        self.bytes_downloaded += len(data)
        return len(data)


def _looks_like_manifest(response: httpx.Response) -> bool:
    data = _json_or_none(response)
    return isinstance(data, dict) and "readingOrder" in data


def _looks_like_lcp_license(response: httpx.Response) -> bool:
    data = _json_or_none(response)
    return isinstance(data, dict) and "encryption" in data and "links" in data


def _json_or_none(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def _describe(response: httpx.Response) -> str:
    body = response.text[:500] if response.content else ""
    return f"HTTP {response.status_code} from {response.request.url}\n{body}"


__all__ = [
    "FetchedManifest",
    "FulfillmentError",
    "RemoteFile",
    "clean_fulfillment_url",
    "fetch_manifest_for_loan",
    "read_manifest_from_remote_zip",
]
