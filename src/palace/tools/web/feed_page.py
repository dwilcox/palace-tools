"""The feed health check: a page of the Palace support app.

Paste a distributor's OPDS 2 or OPDS 2 + ODL feed address, and see its problems
grouped by kind, with how many publications each affects and which, and a
report to send to the distributor.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import streamlit as st

from palace.tools.feeds.opds import AuthType
from palace.tools.support.feed_check import (
    FeedError,
    FeedReport,
    IssueGroup,
    Severity,
    Subject,
    build_auth,
    check_page,
    feed_client,
    fetch_license_documents,
    fetch_page,
    issues_csv,
    next_page_url,
    page_count,
    summary_text,
)

DEFAULT_PAGES = 5

_SIGN_IN_TYPES = {
    "No sign-in": AuthType.NONE,
    "Username and password (basic)": AuthType.BASIC,
    "OAuth client credentials": AuthType.OAUTH,
}


def feed_page() -> None:
    st.header("Is this distributor's feed healthy?")
    st.write(
        "Check an OPDS 2 or OPDS 2 + ODL feed the way the Palace Manager reads it, "
        "and get a report to send to the distributor."
    )

    with st.form("feed_check", clear_on_submit=True, border=True):
        url = st.text_input(
            "Feed address",
            value=st.session_state.get("feed_url", ""),
            placeholder="https://distributor.example.com/opds2/feed",
        )
        c1, c2 = st.columns(2, vertical_alignment="bottom")
        pages = c1.number_input(
            "Pages to check",
            min_value=1,
            value=DEFAULT_PAGES,
            help="Feeds can run to thousands of pages. Start with a few; check "
            "every page to be sure.",
        )
        every_page = c2.checkbox("Check every page (can take a long time)")
        licenses = st.checkbox(
            "Also check license documents (OPDS 2 + ODL feeds)",
            value=True,
            help="The Palace Manager reads each license's document to lend the "
            "book. This fetches one per license, so it's slower.",
        )
        with st.expander("This feed needs a sign-in"):
            sign_in = st.selectbox("Sign-in type", list(_SIGN_IN_TYPES))
            s1, s2 = st.columns(2)
            username = s1.text_input("Username or client ID")
            password = s2.text_input("Password or client secret", type="password")
        submitted = st.form_submit_button(
            "Check feed", type="primary", icon=":material/fact_check:"
        )
    st.caption("The sign-in is used for this check only and isn't kept afterwards.")

    if submitted:
        url = url.strip()
        if not url:
            st.warning("Enter the feed's address.")
        else:
            st.session_state["feed_url"] = url
            st.session_state.pop("feed_report", None)
            run_check(
                url,
                max_pages=None if every_page else int(pages),
                licenses=licenses,
                auth_type=_SIGN_IN_TYPES[sign_in],
                username=username.strip(),
                password=password,
            )

    report: FeedReport | None = st.session_state.get("feed_report")
    if report is not None:
        show_report(report)


def run_check(
    url: str,
    *,
    max_pages: int | None,
    licenses: bool,
    auth_type: AuthType,
    username: str,
    password: str,
) -> None:
    """Read the feed page by page, checking each as it arrives."""
    try:
        auth = build_auth(url, auth_type, username, password)
    except FeedError as e:
        _show_error(e.plain, e.technical)
        return

    report = FeedReport(url=url)
    progress = st.progress(0.0, text="Reading the first page…")
    next_url: str | None = url
    with feed_client(auth) as client:
        while next_url is not None:
            if max_pages is not None and len(report.pages) >= max_pages:
                break
            try:
                page = fetch_page(client, next_url)
            except FeedError as e:
                progress.empty()
                if not report.pages:
                    _show_error(e.plain, e.technical)
                    return
                report.stopped_by = e.plain
                break

            if not report.pages:
                report.total_pages = page_count(page)
            publications = [
                p for p in page.get("publications") or [] if isinstance(p, dict)
            ]
            if licenses:
                progress.progress(
                    _fraction(report, max_pages),
                    text=f"Page {len(report.pages) + 1}: fetching license documents…",
                )
                report.issues.extend(
                    asyncio.run(
                        fetch_license_documents(
                            publications, page_url=next_url, auth=auth
                        )
                    )
                )

            count, license_count, issues = check_page(next_url, page)
            report.pages.append(next_url)
            report.publications += count
            report.licenses_checked += license_count
            report.issues.extend(issues)
            # Saved as it goes, so a check that's interrupted still shows
            # what it found.
            st.session_state["feed_report"] = report

            next_url = next_page_url(page, next_url)
            progress.progress(
                _fraction(report, max_pages),
                text=f"Checked {len(report.pages)} "
                f"page{'s' if len(report.pages) != 1 else ''}, "
                f"{report.publications:,} publications…",
            )
    report.complete = next_url is None and report.stopped_by is None
    st.session_state["feed_report"] = report
    progress.empty()


def _fraction(report: FeedReport, max_pages: int | None) -> float:
    total = max_pages or report.total_pages
    if not total:
        return 0.0
    return min(1.0, len(report.pages) / total)


def show_report(report: FeedReport) -> None:
    st.subheader("Results")
    groups = report.groups()
    # The verdict and counts go above the filter but depend on it, so they're
    # drawn into this space once the filter has been read.
    summary_area = st.container()
    hidden = set(
        st.multiselect(
            "Hide these kinds of problems",
            [g.kind for g in groups],
            help="For problems that are already known and don't need reporting "
            "again. Hidden problems are left out of the counts and the downloads.",
        )
    )
    shown = [g for g in groups if g.kind not in hidden]
    filtered = replace(
        report, issues=[i for i in report.issues if i.kind not in hidden]
    )

    with summary_area:
        show_verdict(report, filtered)

    for group in shown:
        show_group(group)

    st.markdown("#### Send it on")
    st.caption("A summary to paste into an email or a ticket:")
    st.code(summary_text(filtered), language=None, wrap_lines=True)
    st.download_button(
        "Download every problem (CSV)",
        issues_csv(filtered),
        file_name="feed-problems.csv",
        mime="text/csv",
        icon=":material/download:",
        disabled=not filtered.issues,
    )


def show_verdict(report: FeedReport, filtered: FeedReport) -> None:
    with_errors = filtered.publications_with(Severity.ERROR)
    with_warnings = filtered.publications_with(Severity.WARNING)
    bad_pages = filtered.pages_with_errors()
    if with_errors or bad_pages:
        titles = []
        if bad_pages:
            titles.append(f"{_count(bad_pages, 'feed page')} can't be read")
        if with_errors:
            titles.append(f"{_count(with_errors, 'publication')} with errors")
        st.error(
            "Errors stop the Palace Manager importing a publication, or a whole "
            "page of them, as it stands. Send the report below to the distributor.",
            title="; ".join(titles),
        )
    elif with_warnings:
        st.warning(
            "These publications can be imported, but part of their data is "
            "dropped or guessed.",
            title=f"{_count(with_warnings, 'publication')} with warnings",
        )
    else:
        st.success("No problems found.", icon=":material/check_circle:")

    st.caption(_scope(report))
    if report.stopped_by:
        st.warning(
            f"{report.stopped_by} The results cover the pages read before that.",
            title="The check stopped part way",
        )

    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Publications checked", f"{report.publications:,}")
    c2.metric("With errors", f"{with_errors:,}")
    c3.metric("With warnings", f"{with_warnings:,}")
    c4.metric("License documents", f"{report.licenses_checked:,}")


def show_group(group: IssueGroup) -> None:
    color, word = (
        ("red", "Error") if group.severity is Severity.ERROR else ("orange", "Warning")
    )
    with st.container(border=True):
        st.markdown(
            f":{color}-badge[{word}] :gray-badge[{group.subject.value}] "
            f"**{_count(group.items_affected, _noun(group))}**"
        )
        st.markdown(f"`{group.kind}`")
        with st.expander("Which ones, and what the parser said"):
            st.dataframe(
                [
                    {
                        "Title": issue.title,
                        "Identifier": issue.identifier,
                        "Feed page": issue.page_url,
                        "License document": issue.license_url,
                    }
                    for issue in group.issues
                ],
                hide_index=True,
                column_config={
                    "Feed page": st.column_config.LinkColumn(),
                    "License document": st.column_config.LinkColumn(),
                },
                alt=f"The items affected by: {group.kind}.",
            )
            st.caption("The parser's message for the first of them:")
            st.code(group.issues[0].detail, language=None, wrap_lines=True)


def _noun(group: IssueGroup) -> str:
    return "feed page" if group.subject is Subject.FEED_PAGE else "publication"


def _scope(report: FeedReport) -> str:
    pages = len(report.pages)
    if report.complete:
        return f"Checked every page of the feed ({pages:,})."
    of = f" of {report.total_pages:,}" if report.total_pages else ""
    return (
        f"Checked the first {_count(pages, 'page')}{of}. Problems further into the "
        "feed won't show up here; check every page to be sure."
    )


def _show_error(plain: str, technical: str) -> None:
    st.error(plain)
    if technical:
        with st.expander("Technical details"):
            st.code(technical, language=None, wrap_lines=True)


def _count(n: int, noun: str) -> str:
    return f"{n:,} {noun if n == 1 else noun + 's'}"
