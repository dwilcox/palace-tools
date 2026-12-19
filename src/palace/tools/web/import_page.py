"""The library import wizard: a page of the Palace support app.

Four steps: fill in the template, upload it and check every row, sign in to the
server and see what would happen, then import. Nothing is sent to the server
until the last step, and the admin password is kept only until the import is
done.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass

import streamlit as st

from palace.tools.cli.import_libraries_from_csv import (
    AVAILABILITY_BY_NAME,
    REQUIRED_COLUMNS,
    VALID_AUDIENCES,
    UploadResult,
)
from palace.tools.constants import DEFAULT_ASYNC_TIMEOUT, DEFAULT_REGISTRY_URL
from palace.tools.services.registry import LibraryRegistryService, RegistryLibrary
from palace.tools.support.library_import import (
    TEMPLATE_COLUMNS,
    TEMPLATE_EXAMPLE,
    CirculationManager,
    CsvCheck,
    ImportStep,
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
from palace.tools.utils.http.async_client import HTTPXAsyncClient

OTHER_SERVER = "Another server…"

_COLUMN_NOTES: dict[str, str] = {
    "name": "The library's full name, as patrons see it.",
    "short_name": "A short code with no spaces. Must be new on the server.",
    "website_url": "The library's own website.",
    "patron_support_email": "Where patrons write for help.",
    "large_collection_languages": "Language codes, separated by commas.",
    "small_collection_languages": "Language codes, separated by commas.",
    "enabled_entry_points": "Any of All, Book, Audio, separated by commas.",
    "facets_default_order": "How lists are sorted at first, for example added.",
    "description": "Shown to people choosing a library.",
    "featured_lane_size": "A whole number above 0.",
    "facets_default_available": "One of: "
    + ", ".join(sorted(set(AVAILABILITY_BY_NAME))),
    "filtered_audiences": "Any of: " + ", ".join(VALID_AUDIENCES),
    "filtered_categories": "Genres to hide, separated by commas.",
}


@dataclass(frozen=True)
class Connection:
    """A server that accepted the admin sign-in, and what's already on it."""

    server: CirculationManager
    username: str
    password: str
    # Short name → already on the server? None when it couldn't be told.
    found: Mapping[str, bool | None]

    def exists(self, short_name: str) -> bool | None:
        return self.found.get(short_name)


@dataclass(frozen=True)
class ImportRun:
    server: CirculationManager
    steps: tuple[ImportStep, ...]
    total: int

    @property
    def stopped(self) -> bool:
        """The server couldn't be used, or the page was left part way."""
        return any(step.stopped for step in self.steps) or self.not_tried > 0

    @property
    def not_tried(self) -> int:
        return self.total - len(self.steps)


# ---------------------------------------------------------------- state


def _upload_key() -> str:
    # Changing the key is the only way to empty a file uploader.
    return f"import_csv_{st.session_state.setdefault('import_round', 0)}"


def _start_over() -> None:
    st.session_state["import_round"] = st.session_state.get("import_round", 0) + 1
    _forget_server()


def _forget_server() -> None:
    """A new file or a different server: start again from the sign-in."""
    st.session_state.pop("import_connection", None)
    st.session_state.pop("import_confirmed", None)
    st.session_state.pop("import_run", None)


def _connection(server: CirculationManager | None) -> Connection | None:
    connection: Connection | None = st.session_state.get("import_connection")
    if connection is None or server is None or connection.server != server:
        return None
    return connection


@st.cache_data(ttl=3600, show_spinner="Finding circulation managers in the registry…")
def load_servers(registry_url: str) -> list[CirculationManager]:
    async def fetch() -> list[RegistryLibrary]:
        libraries: dict[str, RegistryLibrary] = {}
        async with HTTPXAsyncClient(timeout=DEFAULT_ASYNC_TIMEOUT) as client:
            for hidden in (False, True):
                registry = LibraryRegistryService(
                    registry_url, allow_hidden_libraries=hidden
                )
                for library in await registry.libraries(http_client=client):
                    libraries[library.auth_doc_url or library.name] = library
        return list(libraries.values())

    return circulation_managers(asyncio.run(fetch()))


# ---------------------------------------------------------------- page


def import_page() -> None:
    st.header("Set up libraries from a spreadsheet")
    st.write(
        "Create many libraries on a circulation manager at once. Nothing is sent "
        "to the server until the last step."
    )

    step_template()
    check = step_upload()
    if check is None or not check.ready:
        return

    run: ImportRun | None = st.session_state.get("import_run")
    if run is not None:
        # Whether it finished or was cut short, the import is over, so the
        # password isn't needed any more.
        st.session_state.pop("import_connection", None)
        with st.container(border=True):
            st.subheader(f"4. Imported to {run.server.host}")
            show_run(run)
        return

    connection = step_server(check)
    if connection is None:
        return
    step_import(check, connection)


def step_template() -> None:
    with st.container(border=True):
        st.subheader("1. Fill in the template")
        st.write(
            "Download the template and fill in one row per library, in Excel or "
            "Google Sheets. Keep the heading row as it is. Save it as a CSV file."
        )
        st.download_button(
            "Download the template",
            template_csv(),
            file_name="library-import-template.csv",
            mime="text/csv",
            icon=":material/download:",
        )
        with st.expander("What goes in each column"):
            st.dataframe(
                [
                    {
                        "Column": column,
                        "Required": "Yes" if column in REQUIRED_COLUMNS else "",
                        "What to put in it": _COLUMN_NOTES.get(column, ""),
                        "Example": TEMPLATE_EXAMPLE.get(column, ""),
                    }
                    for column in TEMPLATE_COLUMNS
                ],
                hide_index=True,
                alt="The columns of the library import spreadsheet, which are "
                "required, and an example of each.",
            )
            st.caption(
                "A blank optional cell keeps the server's own default for that "
                "setting."
            )


def step_upload() -> CsvCheck | None:
    with st.container(border=True):
        st.subheader("2. Upload it and check every row")
        upload = st.file_uploader(
            "Library spreadsheet (CSV)",
            type=["csv"],
            key=_upload_key(),
            on_change=_forget_server,
        )
        if upload is None:
            st.caption("Every row is checked here before anything is sent.")
            return None

        check = check_csv(upload.getvalue())
        if check.file_problem:
            st.error(check.file_problem, title="This file can't be imported")
            return check

        bad = check.bad_rows
        c1, c2, c3 = st.columns(3)
        c1.metric("Libraries", len(check.rows))
        c2.metric("Ready", len(check.rows) - len(bad))
        c3.metric("Need fixing", len(bad))
        if bad:
            st.error(
                "Fix them in the spreadsheet, save it, and upload it again. Nothing "
                "is imported until every row is ready.",
                title=f"{_count(len(bad), 'row')} "
                f"{'needs' if len(bad) == 1 else 'need'} fixing",
            )
        else:
            st.success("Every row looks right.", icon=":material/check_circle:")

        connection: Connection | None = st.session_state.get("import_connection")
        st.dataframe(
            [
                {
                    "Line": row.line,
                    "Library": row.name,
                    "Short name": row.short_name,
                    "Status": _row_status(row.short_name, row.ok, connection),
                }
                for row in check.rows
            ],
            hide_index=True,
            alt="Each library in the spreadsheet and whether it's ready.",
        )
        if bad:
            st.markdown("**What to fix**")
            # A static table, so long explanations wrap instead of being cut off.
            st.table(
                [
                    {
                        "Line": row.line,
                        "Library": row.name or "(no name)",
                        "What to fix": " ".join(row.problems),
                    }
                    for row in bad
                ],
                hide_index=True,
                border="horizontal",
                alt="The rows that need fixing, by line in the spreadsheet, and "
                "what is wrong with each.",
            )
        return check


def _row_status(short_name: str, ok: bool, connection: Connection | None) -> str:
    if not ok:
        return "❌ Needs fixing"
    if connection is None:
        return "✅ Ready"
    exists = connection.exists(short_name)
    if exists is None:
        return "❔ Couldn't check: left as it is if it exists"
    if exists:
        return "⏭️ Already exists: will be left as it is"
    return "🆕 Will be created"


def step_server(check: CsvCheck) -> Connection | None:
    with st.container(border=True):
        st.subheader("3. Choose the server and sign in")
        server = _choose_server()
        if server is None:
            return None

        if not server.looks_like_test:
            st.warning(
                f"“{server.host}” doesn't look like a test server, going by its "
                "name. Libraries created there are real, and this page can't "
                "remove them.",
                title="This may be a live server",
            )

        connection = _connection(server)
        if connection is None:
            with st.form("import_sign_in", clear_on_submit=True, border=False):
                c1, c2 = st.columns(2)
                username = c1.text_input("Admin email", autocomplete="username")
                password = c2.text_input(
                    "Admin password", type="password", autocomplete="current-password"
                )
                submitted = st.form_submit_button(
                    "Sign in and check (changes nothing)", type="primary"
                )
            st.caption(
                "This checks the sign-in and looks up each library on the server, "
                "so you can see what would happen. Nothing is created."
            )
            if submitted:
                if not username.strip() or not password:
                    st.warning("Enter the admin email and password.")
                    return None
                with st.spinner(f"Signing in to {server.host}…"):
                    try:
                        check_admin_sign_in(server, username.strip(), password)
                    except ServerError as e:
                        _show_error(e.plain, e.technical)
                        return None
                with st.spinner("Looking up each library on the server…"):
                    found = asyncio.run(
                        find_existing(
                            server, (lib.short_name for lib in check.libraries)
                        )
                    )
                st.session_state["import_connection"] = Connection(
                    server, username.strip(), password, found
                )
                # Draw the table again, now with what would happen to each row.
                st.rerun()
            return None

        answers = [connection.exists(lib.short_name) for lib in check.libraries]
        new, there, unknown = (
            answers.count(False),
            answers.count(True),
            answers.count(None),
        )
        summary = (
            f"Signed in to {server.host} as {connection.username}. "
            f"{_count(new, 'library', 'libraries')} would be created, and "
            f"{there} already {'exists' if there == 1 else 'exist'} and would be "
            "left as they are."
        )
        if unknown:
            summary += (
                f" {_count(unknown, 'library', 'libraries')} couldn't be checked; "
                "the server leaves any that exist as they are."
            )
        st.success(
            summary + " The table above shows which.", icon=":material/check_circle:"
        )
        st.button("Sign out of this server", on_click=_forget_server)
        return connection


def _choose_server() -> CirculationManager | None:
    registry_url = os.environ.get("PALACE_REGISTRY_URL", DEFAULT_REGISTRY_URL)
    try:
        servers = load_servers(registry_url)
    except Exception as e:  # The list is a convenience; typing one in still works.
        st.warning(
            "Couldn't get the list of servers from the registry. Type the "
            "server's address instead."
        )
        with st.expander("Technical details"):
            st.code(repr(e), language=None, wrap_lines=True)
        servers = []

    by_label = {_server_label(s): s for s in servers}
    choice = st.selectbox(
        "Circulation manager",
        [*by_label, OTHER_SERVER],
        index=None,
        placeholder="Type to search…",
        help="Servers that have libraries in the registry. Test servers are "
        "listed first.",
        on_change=_forget_server,
    )
    if choice is None:
        return None
    if choice != OTHER_SERVER:
        return by_label[choice]

    typed = st.text_input(
        "Server address",
        placeholder="https://cm.example.org",
        on_change=_forget_server,
    )
    if not typed.strip():
        return None
    server = server_from_text(typed)
    if server is None:
        st.warning("That doesn't look like a web address.")
    return server


def _server_label(server: CirculationManager) -> str:
    kind = "test" if server.looks_like_test else "may be live"
    return (
        f"{server.host} ({kind}, "
        f"{_count(server.library_count, 'library', 'libraries')} in the registry)"
    )


def step_import(check: CsvCheck, connection: Connection) -> None:
    with st.container(border=True):
        st.subheader("4. Import")
        libraries = check.libraries
        # Anything not known to be there already might be created.
        new = [
            lib for lib in libraries if connection.exists(lib.short_name) is not True
        ]
        if not new:
            st.info(
                f"Every library in this file is already on {connection.server.host}. "
                "There's nothing to import."
            )
            return

        confirmed = st.checkbox(
            f"I've checked that {connection.server.host} is the right server for "
            f"these {_count(len(new), 'new library', 'new libraries')}.",
            key="import_confirmed",
        )
        st.caption(
            "Each library takes a few seconds while the server sets up its lanes. "
            "Keep this page open until the import finishes."
        )
        if not st.button(
            f"Import {_count(len(new), 'library', 'libraries')}",
            type="primary",
            icon=":material/upload:",
            disabled=not confirmed,
        ):
            return

        steps: list[ImportStep] = []
        progress = st.progress(0.0, text="Starting…")
        for n, library in enumerate(libraries):
            progress.progress(
                n / len(libraries), text=f"{n + 1} of {len(libraries)}: {library.name}"
            )
            step = import_library(
                connection.server, connection.username, connection.password, library
            )
            steps.append(step)
            # Saved as it goes, so a page that's interrupted still shows what
            # was done.
            st.session_state["import_run"] = ImportRun(
                connection.server, tuple(steps), len(libraries)
            )
            if step.stopped:
                break
        progress.empty()
        st.rerun()


def show_run(run: ImportRun) -> None:
    counts = {result: 0 for result in UploadResult}
    for step in run.steps:
        counts[step.result] += 1
    left = run.not_tried

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Created", counts[UploadResult.CREATED])
    c2.metric("Already there", counts[UploadResult.SKIPPED])
    c3.metric("Refused", counts[UploadResult.FAILED])
    c4.metric("Not tried", left)

    if run.stopped:
        why = (
            "“What the server said” below explains why."
            if any(step.stopped for step in run.steps)
            else "The page was closed or changed while it was running."
        )
        st.error(
            f"The import stopped part way, with {_count(left, 'library', 'libraries')} "
            "not tried. Libraries already created stay created, and importing the "
            f"same file again leaves them alone. {why}",
            title="The import didn't finish",
        )
    elif counts[UploadResult.FAILED]:
        st.warning(
            "The server refused some libraries. The table below says why. Fix those rows "
            "and import the file again: the libraries already created will be left "
            "alone.",
            title=f"{_count(counts[UploadResult.FAILED], 'library', 'libraries')} "
            "refused",
        )
    else:
        st.success(
            f"Done. {_count(counts[UploadResult.CREATED], 'library', 'libraries')} "
            f"created on {run.server.host}.",
            icon=":material/check_circle:",
        )

    icons = {
        UploadResult.CREATED: "✅ Created",
        UploadResult.SKIPPED: "⏭️ Already there, left as it is",
        UploadResult.FAILED: "❌ Refused",
    }
    st.dataframe(
        [
            {
                "Library": step.library.name,
                "Short name": step.library.short_name,
                "Result": "⛔ Stopped" if step.stopped else icons[step.result],
            }
            for step in run.steps
        ],
        hide_index=True,
        alt="What happened to each library in the import.",
    )
    trouble = [s for s in run.steps if s.stopped or s.result is UploadResult.FAILED]
    if trouble:
        st.markdown("**What the server said**")
        st.table(
            [
                {"Library": step.library.name, "Details": " ".join(step.messages)}
                for step in trouble
            ],
            hide_index=True,
            border="horizontal",
            alt="Why the server refused each library it didn't create.",
        )
    with st.container(horizontal=True):
        st.download_button(
            "Download the results",
            results_csv(run.steps),
            file_name=f"library-import-results-{run.server.host}.csv",
            mime="text/csv",
            icon=":material/download:",
        )
        st.button(
            "Start a new import", on_click=_start_over, icon=":material/restart_alt:"
        )


def _show_error(plain: str, technical: str) -> None:
    st.error(plain)
    if technical:
        with st.expander("Technical details"):
            st.code(technical, language=None, wrap_lines=True)


def _count(n: int, noun: str, plural: str | None = None) -> str:
    return f"{n} {noun if n == 1 else (plural or noun + 's')}"
