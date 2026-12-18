from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from palace.tools.constants import OPDS_AUTH_DOC_REL, OPDS_AUTH_DOC_TYPE
from palace.tools.utils.http.async_client import HTTPXAsyncClient, validate_response


class LibraryRegistryService:
    def __init__(self, url: str, allow_hidden_libraries: bool = False):
        self.url = url.removesuffix("/")
        self.libraries_url = (
            f'{self.url}/libraries{"/qa" if allow_hidden_libraries else ""}'
        )

    async def libraries(
        self, *, http_client: HTTPXAsyncClient | None = None
    ) -> list[RegistryLibrary]:
        """Every library the registry lists, in the registry's order."""
        async with HTTPXAsyncClient.with_existing_client(
            existing_client=http_client
        ) as client:
            catalogs = (
                validate_response(await client.get(self.libraries_url))
                .json()
                .get("catalogs", [])
            )
        return [RegistryLibrary.from_catalog(catalog) for catalog in catalogs]

    async def library_auth_doc_url(
        self, library_name: str, *, http_client: HTTPXAsyncClient | None = None
    ) -> str | None:
        """Find the authentication document for a library in the registry."""
        libraries_by_name = {
            for_lookup(lib.name): lib
            for lib in await self.libraries(http_client=http_client)
        }
        library = libraries_by_name.get(for_lookup(library_name))
        if library is None:
            raise ValueError(f"Library '{library_name}' not found.")
        if library.auth_doc_url is None:
            raise ValueError(
                f"Library '{library_name}' has no authentication document link."
            )
        return library.auth_doc_url


@dataclass(frozen=True)
class RegistryLibrary:
    name: str
    auth_doc_url: str | None

    @classmethod
    def from_catalog(cls, catalog: dict[str, Any]) -> RegistryLibrary:
        links: list[dict[str, str]] = catalog.get("links", [])
        auth_doc_urls = [
            link.get("href")
            for link in links
            if link.get("rel") == OPDS_AUTH_DOC_REL
            or link.get("type") == OPDS_AUTH_DOC_TYPE
        ]
        return cls(
            name=catalog["metadata"]["title"],
            auth_doc_url=auth_doc_urls[0] if len(auth_doc_urls) == 1 else None,
        )


def for_lookup(value: str) -> str:
    return value.lower().strip()
