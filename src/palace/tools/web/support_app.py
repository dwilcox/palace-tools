"""Palace support app: patrons, audiobooks, library imports, feeds and OverDrive.

Start it with ``palace-support``. It runs on this computer only. Sign-ins are
kept in memory while they're in use, and nothing is kept once the browser tab
is closed.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

import altair as alt
import streamlit as st

from palace.tools.constants import DEFAULT_ASYNC_TIMEOUT, DEFAULT_REGISTRY_URL
from palace.tools.services.registry import LibraryRegistryService, RegistryLibrary
from palace.tools.support.audiobook_check import (
    AudiobookReport,
    Finding,
    Severity,
    UnreadableManifest,
    check_manifest_json,
)
from palace.tools.support.bookshelf import ShelfItem, ShelfStatus, summarize_bookshelf
from palace.tools.support.formatting import (
    clock,
    human_bytes,
    human_duration,
    mask_barcode,
    status_detail,
)
from palace.tools.support.fulfillment import (
    FetchedManifest,
    FulfillmentError,
    clean_fulfillment_url,
    fetch_manifest_for_loan,
)
from palace.tools.support.patron import (
    PatronBookshelf,
    PatronLookupError,
    lookup_bookshelf,
    refresh_bookshelf,
)
from palace.tools.utils.http.async_client import HTTPXAsyncClient
from palace.tools.web.feed_page import feed_page
from palace.tools.web.import_page import import_page
from palace.tools.web.overdrive_page import overdrive_page

BOOKSHELF_PAGE = "Patron bookshelf"
CHECK_PAGE = "Audiobook check"
IMPORT_PAGE = "Library import"
FEED_PAGE = "Feed check"
OVERDRIVE_PAGE = "OverDrive collection"
# Pages for operations work, which don't need a patron's library.
OPERATIONS_PAGES = (IMPORT_PAGE, FEED_PAGE, OVERDRIVE_PAGE)


@dataclass(frozen=True)
class SignedInPatron:
    masked_barcode: str
    bookshelf: PatronBookshelf
    loaded_at: datetime


@dataclass(frozen=True)
class CheckResult:
    label: str  # What was checked, e.g. the book title or file name.
    result: AudiobookReport | UnreadableManifest | None
    manifest_json: bytes | None
    fetched: FetchedManifest | None = None
    fetch_error: FulfillmentError | None = None


# ---------------------------------------------------------------- state


def _patron() -> SignedInPatron | None:
    patron: SignedInPatron | None = st.session_state.get("patron")
    return patron


def _clear_patron() -> None:
    st.session_state.pop("patron", None)
    st.session_state.pop("check", None)


def _request_check(item: ShelfItem) -> None:
    """Button callback: move to the check page and check this loan there."""
    st.session_state["check_request"] = item
    st.session_state["page"] = CHECK_PAGE


# ---------------------------------------------------------------- data


@st.cache_data(ttl=3600, show_spinner="Loading libraries from the registry…")
def load_libraries(registry_url: str, include_hidden: bool) -> list[RegistryLibrary]:
    async def fetch() -> list[RegistryLibrary]:
        async with HTTPXAsyncClient(timeout=DEFAULT_ASYNC_TIMEOUT) as client:
            registry = LibraryRegistryService(
                registry_url, allow_hidden_libraries=include_hidden
            )
            return await registry.libraries(http_client=client)

    libraries = asyncio.run(fetch())
    return sorted(
        (lib for lib in libraries if lib.auth_doc_url),
        key=lambda lib: lib.name.lower(),
    )


def check_loan(item: ShelfItem, patron: SignedInPatron) -> CheckResult:
    option = item.checkable_fulfillment
    if option is None:
        return CheckResult(
            label=item.title,
            result=None,
            manifest_json=None,
            fetch_error=FulfillmentError(
                "This loan isn't an audiobook type the checker can read yet."
            ),
        )
    try:
        fetched = asyncio.run(
            fetch_manifest_for_loan(option.href, patron.bookshelf.auth_headers)
        )
    except FulfillmentError as e:
        return CheckResult(
            label=item.title, result=None, manifest_json=None, fetch_error=e
        )
    return CheckResult(
        label=item.title,
        result=check_manifest_json(fetched.content),
        manifest_json=fetched.content,
        fetched=fetched,
    )


# ---------------------------------------------------------------- sidebar


def sidebar() -> str | None:
    """Draw the sidebar and return the chosen library's authentication document URL."""
    with st.sidebar:
        st.title("Palace support")
        page = st.radio(
            "Tool",
            (BOOKSHELF_PAGE, CHECK_PAGE, IMPORT_PAGE, FEED_PAGE, OVERDRIVE_PAGE),
            key="page",
            label_visibility="hidden",
            captions=(
                "Support: what the patron sees",
                "Support: why a book won't play",
                "Operations: set up new libraries",
                "Operations: is a distributor's feed healthy?",
                "Operations: why can't a library see a title?",
            ),
        )
        if page in OPERATIONS_PAGES:
            # These pages pick their own server or feed; a patron's library is
            # beside the point there.
            _privacy_note()
            return None
        st.divider()

        st.subheader("Library")
        with st.expander("Registry and test libraries"):
            registry_url = st.text_input(
                "Library registry",
                value=os.environ.get("PALACE_REGISTRY_URL", DEFAULT_REGISTRY_URL),
            )
            include_hidden = st.checkbox(
                "Include test and hidden libraries",
                help="Shows libraries the registry hides from the public app.",
            )
            custom_auth_doc = st.text_input(
                "Or an authentication document URL",
                placeholder="https://…/authentication_document",
                help="For a library that isn't in the registry. Overrides the list below.",
            ).strip()

        auth_doc_url: str | None = custom_auth_doc or None
        if not custom_auth_doc:
            try:
                libraries = load_libraries(registry_url, include_hidden)
            except Exception as e:  # The sidebar should never take the app down.
                st.error("Couldn't load the library list from the registry.")
                with st.expander("Technical details"):
                    st.code(repr(e), language=None, wrap_lines=True)
                libraries = []
            by_name = {lib.name: lib for lib in libraries}
            name = st.selectbox(
                "Library",
                options=list(by_name),
                index=None,
                placeholder="Type to search…",
                label_visibility="collapsed",
            )
            if name:
                auth_doc_url = by_name[name].auth_doc_url

        if patron := _patron():
            st.divider()
            st.caption("Signed in as patron")
            st.markdown(
                f"**{patron.masked_barcode}** at {patron.bookshelf.library_title}"
            )
            st.button("Sign patron out", on_click=_clear_patron)

        _privacy_note()

    return auth_doc_url


def _privacy_note() -> None:
    st.divider()
    st.caption(
        "Runs on this computer only. PINs, passwords and OverDrive keys are kept "
        "in memory only while they're needed: until you sign out, finish an "
        "import, forget the key or close this tab. Nothing is saved to disk."
    )


# ---------------------------------------------------------------- bookshelf page


def bookshelf_page(auth_doc_url: str | None) -> None:
    st.header("What does the patron see?")
    st.write(
        "Sign in as the patron to see their loans and holds the way the Palace "
        "app does."
    )

    with st.form("lookup", clear_on_submit=True, border=True):
        col1, col2 = st.columns(2)
        barcode = col1.text_input("Barcode or username")
        pin = col2.text_input("PIN or password", type="password")
        submitted = st.form_submit_button("Look up bookshelf", type="primary")

    if submitted:
        if not auth_doc_url:
            st.warning("Choose the patron's library in the sidebar first.")
        elif not barcode.strip():
            st.warning("Enter the patron's barcode or username.")
        else:
            with st.spinner("Signing in and reading the bookshelf…"):
                try:
                    bookshelf = asyncio.run(
                        lookup_bookshelf(
                            auth_doc_url=auth_doc_url,
                            username=barcode.strip(),
                            password=pin or None,
                        )
                    )
                except PatronLookupError as e:
                    _clear_patron()
                    show_error(e.plain, e.technical)
                else:
                    st.session_state["patron"] = SignedInPatron(
                        masked_barcode=mask_barcode(barcode),
                        bookshelf=bookshelf,
                        loaded_at=datetime.now(),
                    )
                    st.session_state.pop("check", None)

    if patron := _patron():
        show_bookshelf(patron)


def show_bookshelf(patron: SignedInPatron) -> None:
    heading, refresh = st.columns([5, 1], vertical_alignment="bottom")
    heading.subheader(f"{patron.masked_barcode} at {patron.bookshelf.library_title}")
    if refresh.button(
        "Refresh",
        icon=":material/refresh:",
        help="Read the bookshelf again, without the PIN, to see changes since "
        "it was loaded.",
        width="stretch",
    ):
        with st.spinner("Reading the bookshelf again…"):
            try:
                bookshelf = asyncio.run(refresh_bookshelf(patron.bookshelf))
            except PatronLookupError as e:
                show_error(e.plain, e.technical)
            else:
                patron = replace(patron, bookshelf=bookshelf, loaded_at=datetime.now())
                st.session_state["patron"] = patron
    st.caption(f"Bookshelf as of {_time_of_day(patron.loaded_at)}")

    items = summarize_bookshelf(patron.bookshelf.feed)

    loans = [i for i in items if i.status == ShelfStatus.LOAN]
    ready = [i for i in items if i.status == ShelfStatus.HOLD_READY]
    waiting = [i for i in items if i.status == ShelfStatus.HOLD]
    c1, c2, c3 = st.columns(3)
    c1.metric("Loans", len(loans))
    c2.metric("Holds ready", len(ready))
    c3.metric("Holds waiting", len(waiting))

    if not items:
        st.info("The patron's bookshelf is empty: no loans and no holds.")
        return

    for n, item in enumerate(items):
        show_shelf_item(n, item)


_STATUS_COLORS = {
    ShelfStatus.LOAN: "green",
    ShelfStatus.HOLD_READY: "blue",
    ShelfStatus.HOLD: "gray",
}


def show_shelf_item(n: int, item: ShelfItem) -> None:
    with st.container(border=True):
        cover, body, actions = st.columns([1, 6, 2], vertical_alignment="center")
        if item.cover_url:
            cover.image(item.cover_url, width=72)
        body.markdown(f"**{item.title}**  \n{item.authors or 'Unknown author'}")
        body.markdown(
            f":{_STATUS_COLORS[item.status]}-badge[{item.status.value}] "
            f":gray-badge[{item.medium}] {status_detail(item)}"
        )
        if item.checkable_fulfillment:
            actions.button(
                "Check this audiobook",
                key=f"check-{n}",
                on_click=_request_check,
                args=(item,),
                width="stretch",
            )
        with body.expander("Technical details"):
            if item.identifier:
                st.markdown(f"Identifier: `{item.identifier}`")
            if not item.fulfillment:
                st.caption("No fulfillment links (the patron can't open this yet).")
            for option in item.fulfillment:
                st.markdown(f"**{option.label}**")
                # The URL gets a block of its own, so its copy button copies
                # just the URL, ready to paste into the audiobook check.
                st.caption("Fulfillment URL")
                st.code(option.href, language=None, wrap_lines=True)
                st.caption("Formats: " + " → ".join(option.type_chain))


# ---------------------------------------------------------------- check page


def check_page() -> None:
    st.header("Why won't this audiobook play?")

    if request := st.session_state.pop("check_request", None):
        patron = _patron()
        if patron is None:
            st.warning("Look up the patron's bookshelf first.")
        else:
            with st.spinner(f"Fetching the manifest for “{request.title}”…"):
                st.session_state["check"] = check_loan(request, patron)

    with st.expander(
        "Check a different audiobook", expanded="check" not in st.session_state
    ):
        source = st.radio(
            "Where's the manifest?",
            ("Upload a manifest file", "A loan's fulfillment URL"),
            horizontal=True,
        )
        if source == "Upload a manifest file":
            upload = st.file_uploader(
                "Audiobook manifest (manifest.json)",
                type=["json"],
                help="For example, one engineering sent you, or one saved with "
                "`fetch-lcp audiobook-manifest`.",
            )
            if upload is not None and st.button("Check this manifest", type="primary"):
                data = upload.getvalue()
                st.session_state["check"] = CheckResult(
                    label=upload.name,
                    result=check_manifest_json(data),
                    manifest_json=data,
                )
        else:
            patron = _patron()
            if patron is None:
                st.info(
                    "Opening a loan needs the patron's sign-in. Look up their "
                    f"bookshelf on the “{BOOKSHELF_PAGE}” page first, then use "
                    "“Check this audiobook” there."
                )
            else:
                pasted = st.text_input(
                    "Fulfillment URL",
                    help="Copy it from “Technical details” under the loan on the "
                    "bookshelf page. Or just use the “Check this audiobook” button there.",
                )
                url = clean_fulfillment_url(pasted)
                if pasted.strip() and url is None:
                    st.warning(
                        "That doesn't look like a web address. It should start with "
                        "https://."
                    )
                elif url and url != pasted.strip():
                    st.caption(f"Using just the URL: {url}")
                if url and st.button("Fetch and check", type="primary"):
                    with st.spinner("Fetching the manifest…"):
                        try:
                            fetched = asyncio.run(
                                fetch_manifest_for_loan(
                                    url, patron.bookshelf.auth_headers
                                )
                            )
                        except FulfillmentError as e:
                            st.session_state["check"] = CheckResult(
                                label=url,
                                result=None,
                                manifest_json=None,
                                fetch_error=e,
                            )
                        else:
                            st.session_state["check"] = CheckResult(
                                label=url,
                                result=check_manifest_json(fetched.content),
                                manifest_json=fetched.content,
                                fetched=fetched,
                            )

    check: CheckResult | None = st.session_state.get("check")
    if check is not None:
        show_check(check)


def show_check(check: CheckResult) -> None:
    if check.fetch_error is not None:
        st.subheader(check.label)
        show_error(check.fetch_error.plain, check.fetch_error.technical)
        return

    if check.fetched is not None:
        caption = check.fetched.source
        if check.fetched.audiobook_size:
            caption += (
                f" Downloaded {human_bytes(check.fetched.bytes_downloaded)} of a "
                f"{human_bytes(check.fetched.audiobook_size)} audiobook."
            )
        st.caption(caption)

    result = check.result
    if isinstance(result, UnreadableManifest):
        st.subheader(check.label)
        show_error(result.finding.plain, result.finding.technical)
    elif isinstance(result, AudiobookReport):
        show_report(result)

    if check.manifest_json is not None:
        st.download_button(
            "Download the manifest",
            data=check.manifest_json,
            file_name="manifest.json",
            mime="application/json",
            help="To attach to a ticket for engineering.",
        )


def show_report(report: AudiobookReport) -> None:
    st.subheader(report.title)
    st.caption(
        " · ".join(
            part
            for part in (report.author, report.publisher, report.identifier)
            if part
        )
    )

    problems, warnings = report.problems, report.warnings
    if problems:
        st.error(
            f"**Found {_count(len(problems), 'problem')} that will likely affect "
            "playback.** Send this to engineering with the ticket text below."
        )
    elif warnings:
        st.warning(
            f"**No serious problems, but {_count(len(warnings), 'thing')} worth "
            "knowing.** Playback should work."
        )
    else:
        st.success(
            "**No problems found in this audiobook's manifest.** If the patron still "
            "can't play it, the cause is more likely their device, app version or "
            "network than the book itself."
        )

    c1, c2, c3 = st.columns(3)
    c1.metric("Length", human_duration(report.total_track_duration))
    c2.metric("Chapters", len(report.chapters))
    c3.metric("Audio files", len(report.tracks))

    for finding in problems + warnings:
        show_finding(finding)

    st.markdown("#### Chapters and audio files")
    st.altair_chart(timeline_chart(report), width="stretch")

    chapters_tab, tracks_tab, ticket_tab = st.tabs(
        ["Chapters", "Audio files", "Text for a ticket"]
    )
    with chapters_tab:
        st.dataframe(
            [
                {
                    "#": c.number,
                    "Chapter": "    " * c.depth + c.title,
                    "Starts at": clock(c.start_in_book),
                    "Length": human_duration(c.duration),
                    "Audio file #": c.track_number,
                    "Starts in file at": clock(c.start_in_track),
                }
                for c in report.chapters
            ],
            hide_index=True,
            width="stretch",
        )
    with tracks_tab:
        st.dataframe(
            [
                {
                    "#": t.number,
                    "Title": t.title or "",
                    "Starts at": clock(t.start_in_book),
                    "Length": human_duration(t.duration),
                    "File": t.href,
                }
                for t in report.tracks
            ],
            hide_index=True,
            width="stretch",
        )
    with ticket_tab:
        st.caption("Copy this into a Jira ticket for engineering.")
        st.code(ticket_text(report), language=None, wrap_lines=True)


def show_finding(finding: Finding) -> None:
    icon = "🔴" if finding.severity == Severity.PROBLEM else "🟡"
    with st.container(border=True):
        st.markdown(f"{icon} {finding.plain}")
        with st.expander("Technical details"):
            st.code(finding.technical, language=None, wrap_lines=True)


def timeline_chart(report: AudiobookReport) -> alt.LayerChart:
    rows: list[dict[str, Any]] = []
    for t in report.tracks:
        rows.append(
            {
                "lane": "Audio files",
                "label": t.title or f"File {t.number}",
                "start": t.start_in_book / 3600,
                "end": (t.start_in_book + t.duration) / 3600,
                "shade": "even" if t.number % 2 else "odd",
                "length": human_duration(t.duration),
                "at": clock(t.start_in_book),
            }
        )
    for c in report.chapters:
        broken = c.duration <= 0
        rows.append(
            {
                "lane": "Chapters",
                "label": f"{c.number}. {c.title}",
                "start": c.start_in_book / 3600,
                "end": (c.start_in_book + max(c.duration, 0)) / 3600,
                "shade": "problem" if broken else ("even" if c.number % 2 else "odd"),
                "length": human_duration(c.duration),
                "at": clock(c.start_in_book),
            }
        )

    base = alt.Chart({"values": rows}, height=alt.Step(36)).encode(
        y=alt.Y(
            "lane:N",
            title=None,
            sort=["Chapters", "Audio files"],
            scale=alt.Scale(paddingInner=0.25),
        ),
        tooltip=[
            alt.Tooltip("label:N", title="Name"),
            alt.Tooltip("at:N", title="Starts at"),
            alt.Tooltip("length:N", title="Length"),
        ],
        color=alt.Color(
            "shade:N",
            scale=alt.Scale(
                domain=["even", "odd", "problem"],
                # Palace blue and light blue, alternating; red for problems.
                # Palace blue is too dark to see on the dark theme.
                range=[
                    "#6E72F2" if st.context.theme.type == "dark" else "#2225AE",
                    "#3EB9E7",
                    "#d62728",
                ],
            ),
            legend=None,
        ),
    )
    bars = base.mark_bar().encode(
        x=alt.X("start:Q", title="Hours from the start of the book"),
        x2="end:Q",
    )
    # Zero-length chapters have no bar to see, so mark where they sit.
    ticks = (
        base.transform_filter(alt.datum.shade == "problem")
        .mark_tick(thickness=3, size=26)
        .encode(x="start:Q")
    )
    return alt.LayerChart(layer=[bars, ticks])


def ticket_text(report: AudiobookReport) -> str:
    lines = [
        f"Audiobook: {report.title}",
        f"Identifier: {report.identifier}",
        f"Publisher: {report.publisher}",
        f"Chapters: {len(report.chapters)}, audio files: {len(report.tracks)}, "
        f"length: {clock(report.total_track_duration)} "
        f"(manifest says {clock(report.manifest_duration)})",
        "",
    ]
    if not report.findings:
        lines.append("No problems found in the manifest.")
    for f in report.findings:
        lines.append(f"[{f.severity.value}] {f.plain}")
        lines.append(f"    {f.technical}")
    return "\n".join(lines)


# ---------------------------------------------------------------- shared


def show_error(plain: str, technical: str) -> None:
    st.error(plain)
    if technical:
        with st.expander("Technical details"):
            st.code(technical, language=None, wrap_lines=True)


def _time_of_day(moment: datetime) -> str:
    """'2:41:07 PM': seconds included, so a refresh visibly changes it."""
    return moment.strftime("%I:%M:%S %p").lstrip("0")


def _count(n: int, noun: str) -> str:
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


# The Palace Project logo, from thepalaceproject.org. The sidebar copy has the
# wordmark recoloured white so it reads on the deep blue sidebar; the mark alone
# is the tab icon and stands in for the logo when the sidebar is closed.
IMAGES = Path(__file__).parent / "images"
LOGO = IMAGES / "palace-logo-sidebar.png"
MARK = IMAGES / "palace-mark.png"


def main() -> None:
    st.set_page_config(page_title="Palace support", page_icon=str(MARK), layout="wide")
    st.logo(str(LOGO), icon_image=str(MARK), size="large")
    st.session_state.setdefault("page", BOOKSHELF_PAGE)
    auth_doc_url = sidebar()
    if st.session_state["page"] == CHECK_PAGE:
        check_page()
    elif st.session_state["page"] == IMPORT_PAGE:
        import_page()
    elif st.session_state["page"] == FEED_PAGE:
        feed_page()
    elif st.session_state["page"] == OVERDRIVE_PAGE:
        overdrive_page()
    else:
        bookshelf_page(auth_doc_url)


main()
