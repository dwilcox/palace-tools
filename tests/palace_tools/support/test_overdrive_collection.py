from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from palace.tools.cli import overdrive_feed_analyzer
from palace.tools.support.overdrive_collection import (
    MAIN_ACCOUNT_ID,
    AccountCopies,
    CollectionFileError,
    SharedStatus,
    TitleFilter,
    account_label,
    counted_copies,
    filter_titles,
    identifiers_text,
    load_collection,
    titles_csv,
)


def account(
    account_id: int, owned: int, available: int = 0, shared: bool = False
) -> dict[str, Any]:
    return {
        "id": account_id,
        "copiesOwned": owned,
        "copiesAvailable": available,
        "shared": shared,
    }


def product(
    product_id: str,
    title: str = "",
    *,
    accounts: list[dict[str, Any]] | None = None,
    formats: tuple[str, ...] = ("ebook-overdrive",),
    availability: bool = True,
    holds: int = 0,
    media_type: str = "eBook",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": product_id,
        "title": title or f"Title {product_id}",
        "mediaType": media_type,
        "primaryCreator": {"role": "Author", "name": f"Author {product_id}"},
        "formats": [{"id": f, "name": f} for f in formats],
    }
    if availability:
        accts = accounts if accounts is not None else [account(-1, 1, 1)]
        entry["availabilityV2"] = {
            "reserveId": product_id,
            "accounts": accts,
            "copiesOwned": sum(a["copiesOwned"] for a in accts),
            "copiesAvailable": sum(a["copiesAvailable"] for a in accts),
            "numberOfHolds": holds,
        }
    return entry


def sample_products() -> list[dict[str, Any]]:
    return [
        product("a", accounts=[account(-1, 2, 1)]),
        product(
            "b",
            accounts=[account(-1, 1, 0), account(101, 3, 2, shared=True)],
            formats=("ebook-kindle", "ebook-overdrive"),
        ),
        product("c", accounts=[account(101, 2, 2)], formats=("ebook-kindle",)),
        product(
            "d",
            accounts=[account(102, 1, 1, shared=True)],
            formats=("audiobook-overdrive", "audiobook-mp3"),
            media_type="Audiobook",
        ),
        product("e", accounts=[account(-1, 1, 0), account(102, 4, 4)]),
        product("f", availability=False, formats=("magazine-overdrive",)),
    ]


def as_bytes(products: list[dict[str, Any]]) -> bytes:
    return json.dumps(products).encode()


class TestCountedCopies:
    accounts = (
        AccountCopies(-1, 2, 1, False),
        AccountCopies(101, 3, 2, True),
        AccountCopies(102, 4, 4, False),
    )

    def test_main_collection_counts_its_own_and_shared_copies(self) -> None:
        assert counted_copies(self.accounts, MAIN_ACCOUNT_ID) == (5, 3)

    def test_advantage_collection_counts_only_its_unshared_copies(self) -> None:
        assert counted_copies(self.accounts, 102) == (4, 4)
        # 101's copies are shared, so they count in the main collection.
        assert counted_copies(self.accounts, 101) == (0, 0)

    def test_labels(self) -> None:
        assert account_label(-1) == "Main collection"
        assert account_label(101) == "Advantage account 101"
        assert account_label(101, {101: "Teens"}) == "Advantage account 101 (Teens)"


class TestLoadCollection:
    def test_reads_titles(self) -> None:
        collection = load_collection(as_bytes(sample_products()))

        assert [t.id for t in collection.titles] == ["a", "b", "c", "d", "e", "f"]
        b = collection.titles[1]
        assert b.title == "Title b"
        assert b.author == "Author b"
        assert b.formats == ("ebook-kindle", "ebook-overdrive")
        assert b.copies_owned == 4
        assert b.counted(MAIN_ACCOUNT_ID) == (4, 2)
        assert [t.id for t in collection.without_availability] == ["f"]
        assert collection.copies_owned == 2 + 4 + 2 + 1 + 5
        assert [t.id for t in collection.cannot_lend()] == ["c", "f"]

    def test_falls_back_to_the_metadata_document(self) -> None:
        bare = {
            "id": "x",
            "metadata": {
                "title": "From metadata",
                "creators": [{"role": "Author", "name": "Someone"}],
                "mediaType": "Audiobook",
                "formats": [{"id": "audiobook-overdrive"}],
            },
        }
        [title] = load_collection(as_bytes([bare])).titles
        assert (title.title, title.author, title.media_type, title.formats) == (
            "From metadata",
            "Someone",
            "Audiobook",
            ("audiobook-overdrive",),
        )
        assert not title.has_availability

    def test_a_title_listed_twice_counts_once(self) -> None:
        collection = load_collection(as_bytes([product("a"), product("A")]))
        assert len(collection.titles) == 1
        assert collection.entries == 2

    @pytest.mark.parametrize(
        "data, message",
        [
            (b"\xff\xfe\x00", "isn't text"),
            (b'[{"id": "a"}', "isn't complete JSON"),
            (b'{"products": []}', "should be a list of titles"),
            (b'[{"title": "No id"}]', "Entry 1 in that file"),
        ],
    )
    def test_explains_files_it_cant_read(self, data: bytes, message: str) -> None:
        with pytest.raises(CollectionFileError) as raised:
            load_collection(data)
        assert message in raised.value.plain

    def test_formats(self) -> None:
        formats = load_collection(as_bytes(sample_products())).formats()
        assert [(f.format, f.titles, f.palace_can_lend) for f in formats] == [
            ("ebook-overdrive", 3, True),
            ("ebook-kindle", 2, False),
            ("audiobook-mp3", 1, False),
            ("audiobook-overdrive", 1, True),
            ("magazine-overdrive", 1, False),
        ]


class TestMatchesTheAnalyzer:
    """The page's figures agree with overdrive_feed_analyzer's."""

    @pytest.fixture
    def feed_file(self, tmp_path: Path) -> Path:
        path = tmp_path / "collection.json"
        # The analyzer only reads titles that have availability.
        path.write_bytes(as_bytes(sample_products()[:-1]))
        return path

    def test_account_figures(self, feed_file: Path) -> None:
        result = CliRunner().invoke(
            overdrive_feed_analyzer.app, ["stats", str(feed_file)]
        )
        assert result.exit_code == 0, result.output
        stats = json.loads(result.output)

        collection = load_collection(feed_file.read_bytes())
        for summary in collection.accounts():
            theirs = stats["accounts"][str(summary.account_id)]
            assert summary.owned == theirs["copies owned"]
            assert summary.available == theirs["copies available"]
            assert summary.shared_copies == theirs["owned copies shared"]
            assert summary.unshared_copies == theirs["owned copies unshared"]
        assert collection.copies_owned == stats["feed-wide copies owned"]

    @pytest.mark.parametrize(
        "args, title_filter",
        [
            # The file has no titles without availability, which the analyzer
            # always leaves out and the page lists when nothing is chosen.
            ([], TitleFilter()),
            (["-a", "101"], TitleFilter(account=101)),
            (["-s", "shared"], TitleFilter(shared=SharedStatus.SHARED)),
            (["-s", "unshared"], TitleFilter(shared=SharedStatus.UNSHARED)),
            (["-U"], TitleFilter(only_this_account=True)),
            (["-a", "102", "-U"], TitleFilter(account=102, only_this_account=True)),
            (["-f", "ebook-kindle"], TitleFilter(formats=frozenset({"ebook-kindle"}))),
        ],
    )
    def test_title_lists(
        self,
        feed_file: Path,
        tmp_path: Path,
        args: list[str],
        title_filter: TitleFilter,
    ) -> None:
        out = tmp_path / "ids.txt"
        result = CliRunner().invoke(
            overdrive_feed_analyzer.app,
            ["list-identifiers", str(feed_file), str(out), *args],
        )
        assert result.exit_code == 0, result.output

        collection = load_collection(feed_file.read_bytes())
        ours = identifiers_text(filter_titles(collection.titles, title_filter))
        assert ours == out.read_text()


class TestFilters:
    titles = load_collection(as_bytes(sample_products())).titles

    def ids(self, title_filter: TitleFilter) -> list[str]:
        return [t.id for t in filter_titles(self.titles, title_filter)]

    def test_no_filter_lists_every_title(self) -> None:
        assert self.ids(TitleFilter()) == ["a", "b", "c", "d", "e", "f"]

    def test_one_account_entry_must_match_every_account_choice(self) -> None:
        # b has a shared 101 entry; c's 101 entry isn't shared.
        assert self.ids(TitleFilter(account=101, shared=SharedStatus.SHARED)) == ["b"]
        assert self.ids(TitleFilter(account=101, shared=SharedStatus.UNSHARED)) == ["c"]

    def test_only_this_account(self) -> None:
        assert self.ids(TitleFilter(only_this_account=True)) == ["a", "c", "d"]

    def test_text_search(self) -> None:
        assert self.ids(TitleFilter(text="AUTHOR d")) == ["d"]
        assert self.ids(TitleFilter(text="  ")) == ["a", "b", "c", "d", "e", "f"]


def test_exports() -> None:
    titles = load_collection(as_bytes(sample_products())).titles
    assert identifiers_text(titles[:2][::-1]) == "a\nb\n"

    data = titles_csv(titles[1:2])
    assert data.startswith("\ufeff".encode())
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    assert rows == [
        {
            "OverDrive ID": "b",
            "Title": "Title b",
            "Author": "Author b",
            "Media type": "eBook",
            "Formats": "ebook-kindle ebook-overdrive",
            "Palace can lend": "yes",
            "Copies owned": "4",
            "Copies available": "2",
            "Holds": "0",
            "Accounts": "Main collection: 1 owned, 0 available, not shared; "
            "Advantage account 101: 3 owned, 2 available, shared",
        }
    ]
