"""The OverDrive collection explorer: a page of the Palace support app.

Two ways in. Look one title up live, to answer "why can't this library see
this title?" in seconds. Or explore a whole collection someone downloaded with
``download-feed overdrive``: copies per account, shared and not, formats, and
lists of titles to export.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from palace.tools.support.overdrive_collection import (
    MAIN_ACCOUNT_ID,
    PALACE_FORMATS,
    AccountCopies,
    Collection,
    CollectionFileError,
    SharedStatus,
    Title,
    TitleFilter,
    account_label,
    filter_titles,
    identifiers_text,
    load_collection,
    titles_csv,
)
from palace.tools.support.overdrive_lookup import (
    CollectionAnswer,
    Credentials,
    Level,
    OverdriveLookupError,
    TitleLookup,
    Verdict,
    collection_verdict,
    format_verdict,
    library_id_from_text,
    lookup_title,
    overdrive_id_from_text,
)

LOOKUP = "Look up one title"
EXPLORE = "Explore a downloaded collection"

# A large collection, downloaded with availability, runs to hundreds of MB.
MAX_FILE_MB = 2048

DOWNLOAD_COMMAND = (
    "download-feed overdrive -a -k CLIENT_KEY -s CLIENT_SECRET -l LIBRARY_ID "
    "collection.json"
)

_SHARED_CHOICES = {
    "All": SharedStatus.ALL,
    "Shared": SharedStatus.SHARED,
    "Not shared": SharedStatus.UNSHARED,
}

_ALERTS = {
    Level.SUCCESS: st.success,
    Level.INFO: st.info,
    Level.WARNING: st.warning,
    Level.ERROR: st.error,
}


def overdrive_page() -> None:
    st.header("What's in this OverDrive collection?")
    st.write(
        "Find out why a library can or can't see an OverDrive title, or explore a "
        "whole collection downloaded with `download-feed`."
    )
    mode = st.segmented_control(
        "What do you want to do?",
        (LOOKUP, EXPLORE),
        default=LOOKUP,
        required=True,
        key="overdrive_mode",
    )
    if mode == EXPLORE:
        explore_section()
    else:
        lookup_section()


# ---------------------------------------------------------------- lookup


def _credentials() -> Credentials | None:
    found = st.session_state.get("overdrive_credentials")
    return found if isinstance(found, Credentials) else None


def _forget_credentials() -> None:
    st.session_state.pop("overdrive_credentials", None)
    st.session_state.pop("overdrive_lookup", None)


def lookup_section() -> None:
    credentials = _credentials()
    if credentials:
        c1, c2 = st.columns([3, 1], vertical_alignment="center")
        servers = "test servers" if credentials.use_test_servers else "live servers"
        c1.caption(
            f"Using OverDrive client key {credentials.key_hint} ({servers}). "
            "It's kept in memory until you forget it or close this tab."
        )
        c2.button(
            "Forget the key",
            icon=":material/key_off:",
            on_click=_forget_credentials,
            width="stretch",
        )

    with st.form("overdrive_lookup_form", clear_on_submit=True, border=True):
        key = secret = ""
        use_test_servers = False
        if not credentials:
            st.markdown("**OverDrive API sign-in**")
            c1, c2 = st.columns(2)
            key = c1.text_input(
                "Client key",
                help="From the library's OverDrive collection in the Palace Manager.",
            )
            secret = c2.text_input("Client secret", type="password")
            use_test_servers = st.checkbox(
                "Use OverDrive's test (integration) servers",
                help="For collections set up against OverDrive's QA environment.",
            )
            st.divider()
        c1, c2 = st.columns(2)
        library_text = c1.text_input(
            "OverDrive library ID",
            value=st.session_state.get("overdrive_library_id", ""),
            placeholder="A number, like 4425",
            help="The main library (website) ID from the Palace Manager's "
            "OverDrive collection settings.",
        )
        advantage_text = c2.text_input(
            "Advantage account ID (optional)",
            value=st.session_state.get("overdrive_advantage_id", ""),
            help="Also look in one Advantage account's own collection.",
        )
        title_text = st.text_input(
            "Title's OverDrive ID",
            value=st.session_state.get("overdrive_title_text", ""),
            placeholder="Paste the ID or a link containing it",
            help="Paste the ID, or a link with the ID in it, such as the book's "
            "page in the Palace Manager.",
        )
        submitted = st.form_submit_button(
            "Look it up", icon=":material/search:", type="primary"
        )

    if submitted:
        st.session_state["overdrive_library_id"] = library_text.strip()
        st.session_state["overdrive_advantage_id"] = advantage_text.strip()
        st.session_state["overdrive_title_text"] = title_text.strip()
        if not credentials:
            if not key.strip() or not secret.strip():
                st.error("Enter the OverDrive client key and secret.")
                return
            credentials = Credentials(key.strip(), secret.strip(), use_test_servers)
        run_lookup(credentials, library_text, advantage_text, title_text)

    lookup = st.session_state.get("overdrive_lookup")
    if isinstance(lookup, TitleLookup):
        show_lookup(lookup)


def run_lookup(
    credentials: Credentials, library_text: str, advantage_text: str, title_text: str
) -> None:
    library_id = library_id_from_text(library_text)
    if library_id is None:
        st.error("The OverDrive library ID is a number, like 4425.")
        return
    advantage_id: int | None = None
    if advantage_text.strip():
        advantage_id = library_id_from_text(advantage_text)
        if advantage_id is None:
            st.error("The Advantage account ID is a number. Leave it blank if unsure.")
            return
    overdrive_id = overdrive_id_from_text(title_text)
    if overdrive_id is None:
        st.error(
            "That doesn't contain an OverDrive ID. They look like "
            "76c1b7d0-17f4-4c05-8397-c66c17411584."
        )
        return

    st.session_state.pop("overdrive_lookup", None)
    try:
        with st.spinner("Asking OverDrive…"):
            lookup = lookup_title(credentials, library_id, overdrive_id, advantage_id)
    except OverdriveLookupError as e:
        _show_error(e.plain, e.technical)
        if "client key and secret" in e.plain:
            _forget_credentials()
        return
    # The key worked, so keep it for the next lookup.
    st.session_state["overdrive_credentials"] = credentials
    st.session_state["overdrive_lookup"] = lookup
    # Draw the page again, now showing the kept key instead of asking for it.
    st.rerun()


def show_lookup(lookup: TitleLookup) -> None:
    st.subheader(lookup.title or "Untitled")
    facts = [lookup.author, lookup.media_type, f"OverDrive ID {lookup.overdrive_id}"]
    facts.append(f"library {lookup.library_id}")
    st.caption(" · ".join(f for f in facts if f))

    if verdict := format_verdict(lookup):
        _show_verdict(verdict)
    for answer in lookup.answers:
        _show_verdict(collection_verdict(lookup, answer))

    for answer in lookup.answers:
        if answer.accounts:
            _show_accounts(lookup, answer)

    with st.expander("Technical details"):
        st.caption(
            "What OverDrive said. Send this to engineering if the answer above "
            "doesn't match what patrons see."
        )
        for answer in lookup.answers:
            st.markdown(f"**Availability, {lookup.label(answer.account_id).lower()}**")
            st.json(answer.document or {}, expanded=False)
        st.markdown("**Metadata**")
        st.json(lookup.metadata or {}, expanded=False)


def _show_verdict(verdict: Verdict) -> None:
    _ALERTS[verdict.level](verdict.body, title=verdict.title)


def _show_accounts(lookup: TitleLookup, answer: CollectionAnswer) -> None:
    where = lookup.label(answer.account_id)
    st.markdown(f"#### Who owns copies, as the {where.lower()} sees it")
    st.dataframe(
        [_account_row(a, lookup.account_names) for a in answer.accounts],
        hide_index=True,
        alt=f"Copies of this title by OverDrive account, from the {where.lower()}.",
    )
    notes = [_count(answer.holds, "hold")]
    if answer.availability_type:
        notes.append(f"OverDrive availability type: {answer.availability_type}")
    st.caption("; ".join(notes) + ".")


def _account_row(account: AccountCopies, names: dict[int, str]) -> dict[str, Any]:
    if account.account_id == MAIN_ACCOUNT_ID or account.shared:
        counts_in = "Main collection"
    else:
        counts_in = account_label(account.account_id, names) + "'s own collection"
    return {
        "Account": account_label(account.account_id, names),
        "Copies owned": account.owned,
        "Available": account.available,
        "Shared": "Yes" if account.shared else "No",
        "Palace counts them in": counts_in,
    }


# ---------------------------------------------------------------- explore


def explore_section() -> None:
    with st.expander("How to download a collection", expanded=False):
        st.write(
            "Run this in a terminal. `-a` adds the copy counts this page needs. "
            "For an Advantage collection, add `-p` with the main library's ID. "
            "A large collection can take hours."
        )
        st.code(DOWNLOAD_COMMAND, language="bash", wrap_lines=True)

    uploaded = st.file_uploader(
        "OverDrive collection file",
        type=["json"],
        key="overdrive_file",
        max_upload_size=MAX_FILE_MB,
        help="The .json file download-feed overdrive wrote.",
    )
    if uploaded is None:
        st.session_state.pop("overdrive_collection", None)
        return

    held = st.session_state.get("overdrive_collection")
    if held is not None and held[0] == uploaded.file_id:
        collection: Collection = held[1]
    else:
        try:
            with st.spinner("Reading the collection…"):
                collection = load_collection(uploaded.getvalue())
        except CollectionFileError as e:
            _show_error(e.plain, e.technical)
            return
        st.session_state["overdrive_collection"] = (uploaded.file_id, collection)

    show_collection(collection)


def show_collection(collection: Collection) -> None:
    if not collection.titles:
        st.warning("That file has no titles in it.")
        return

    missing = len(collection.without_availability)
    cols = st.columns(4)
    cols[0].metric("Titles", f"{len(collection.titles):,}")
    cols[1].metric("Copies owned", f"{collection.copies_owned:,}")
    cols[2].metric("Copies available", f"{collection.copies_available:,}")
    cols[3].metric("Without copy counts", f"{missing:,}")

    if missing == len(collection.titles):
        st.warning(
            "This file has no copy counts, so most of this page is empty. "
            "Download the collection again with `-a`.",
            title="Downloaded without availability",
        )
    elif missing:
        st.info(
            f"{_count(missing, 'title')} came without copy counts, usually because "
            "OverDrive didn't answer for them during the download. They're left out "
            "of the account figures.",
        )
    if (repeats := collection.entries - len(collection.titles)) > 0:
        st.caption(
            f"The file lists {_count(repeats, 'title')} more than once; "
            "each is counted once."
        )
    if cannot := collection.cannot_lend():
        st.info(
            f"{_count(len(cannot), 'title')} only come in formats Palace can't "
            "lend, such as Kindle books or magazines. Patrons won't see them.",
        )

    st.markdown("#### Accounts")
    st.caption(
        "In Palace, the main collection counts its own copies plus every Advantage "
        "account's shared copies. An Advantage account's unshared copies count only "
        "in its own Advantage collection."
    )
    st.dataframe(
        [
            {
                "Account": account_label(a.account_id),
                "Titles": a.titles,
                "Copies owned": a.owned,
                "Available": a.available,
                "Shared copies": a.shared_copies,
                "Not shared": a.unshared_copies,
                "Titles only this account has": a.titles_only_here,
            }
            for a in collection.accounts()
        ],
        hide_index=True,
        alt="Titles and copies for each OverDrive account in the collection.",
    )

    st.markdown("#### Formats")
    st.dataframe(
        [
            {
                "Format": f.format,
                "Titles": f.titles,
                "Palace can lend": "Yes" if f.palace_can_lend else "No",
            }
            for f in collection.formats()
        ],
        hide_index=True,
        alt="How many titles come in each OverDrive format, and which Palace lends.",
    )

    find_titles(collection)


def find_titles(collection: Collection) -> None:
    st.markdown("#### Find titles")
    account_ids = collection.account_ids()
    formats = [f.format for f in collection.formats()]
    with st.container(border=True):
        c1, c2 = st.columns(2, vertical_alignment="bottom")
        account = c1.selectbox(
            "Account",
            [None, *account_ids],
            format_func=lambda i: "Any account" if i is None else account_label(i),
            key="overdrive_filter_account",
        )
        shared = c2.segmented_control(
            "Copies",
            list(_SHARED_CHOICES),
            default="All",
            required=True,
            key="overdrive_filter_shared",
        )
        c1, c2 = st.columns(2, vertical_alignment="bottom")
        chosen_formats = c1.multiselect(
            "Formats",
            formats,
            placeholder="Any format",
            key="overdrive_filter_formats",
        )
        text = c2.text_input(
            "Title, author or OverDrive ID",
            key="overdrive_filter_text",
            placeholder="Search…",
        )
        only_this_account = st.checkbox(
            "Only titles a single account owns",
            key="overdrive_filter_only",
            help="Titles no other account has copies of. With an account chosen, "
            "titles only that account has.",
        )

    title_filter = TitleFilter(
        account=account,
        shared=_SHARED_CHOICES[shared or "All"],
        only_this_account=only_this_account,
        formats=frozenset(chosen_formats),
        text=text,
    )
    found = filter_titles(collection.titles, title_filter)
    st.caption(
        f"{_count(len(found), 'title')} of {len(collection.titles):,}. "
        "Choose a row to see its copies."
    )

    c1, c2 = st.columns(2)
    c1.download_button(
        "Download their OverDrive IDs (.txt)",
        identifiers_text(found),
        file_name="overdrive-ids.txt",
        mime="text/plain",
        icon=":material/download:",
        disabled=not found,
        width="stretch",
    )
    c2.download_button(
        "Download the table (CSV)",
        titles_csv(found),
        file_name="overdrive-titles.csv",
        mime="text/csv",
        icon=":material/download:",
        disabled=not found,
        width="stretch",
    )

    event = st.dataframe(
        [_title_row(t) for t in found],
        hide_index=True,
        on_select="rerun",
        selection_mode="single-row",
        key="overdrive_titles",
        alt="Titles matching the filters above.",
    )
    rows = event.selection.rows if event else []
    if rows and rows[0] < len(found):
        show_title(found[rows[0]])


def _title_row(title: Title) -> dict[str, Any]:
    return {
        "Title": title.title,
        "Author": title.author,
        "Media type": title.media_type,
        "Copies owned": title.copies_owned,
        "Available": title.copies_available,
        "Palace can lend": "Yes" if title.palace_can_lend else "No",
        "OverDrive ID": title.id,
    }


def show_title(title: Title) -> None:
    with st.container(border=True):
        st.markdown(f"**{title.title or 'Untitled'}**")
        st.caption(
            " · ".join(f for f in (title.author, title.media_type, title.id) if f)
        )
        if not title.has_availability:
            st.info("This title came without copy counts.")
            return
        if title.formats and not title.palace_can_lend:
            st.error(
                f"Its formats are {', '.join(title.formats)}. The Palace Manager "
                f"only offers {', '.join(PALACE_FORMATS)}.",
                title="Palace can't lend this title",
            )

        collections = [MAIN_ACCOUNT_ID] + [
            a.account_id
            for a in title.accounts
            if a.account_id != MAIN_ACCOUNT_ID and not a.shared
        ]
        counted = []
        for account_id in dict.fromkeys(collections):
            owned, available = title.counted(account_id)
            counted.append(
                {
                    "Collection in Palace": account_label(account_id),
                    "Copies Palace counts": owned,
                    "Available": available,
                }
            )
        st.dataframe(
            counted,
            hide_index=True,
            alt="Copies of this title the Palace Manager counts in each collection.",
        )
        st.dataframe(
            [_account_row(a, {}) for a in title.accounts],
            hide_index=True,
            alt="Copies of this title by OverDrive account.",
        )
        st.caption(f"{_count(title.holds, 'hold')}.")


# ---------------------------------------------------------------- shared


def _show_error(plain: str, technical: str) -> None:
    st.error(plain)
    if technical:
        with st.expander("Technical details"):
            st.code(technical, language=None, wrap_lines=True)


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"
