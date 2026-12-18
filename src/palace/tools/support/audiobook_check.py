"""Check an audiobook manifest and describe what is wrong with it.

Each problem is a :class:`Finding` with two descriptions: ``technical``,
the wording ``validate-audiobook-manifests`` has always printed, and
``plain``, a sentence a support person can act on or pass along.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import ValidationError

from palace.tools.models.api.rwpm_audiobook import Manifest
from palace.tools.models.internal.rwpm_audio.audiobook import Audiobook
from palace.tools.support.formatting import clock
from palace.tools.utils.datetime import seconds_to_hms

# Track durations within this many seconds of the real file length are fine.
TRACK_DURATION_TOLERANCE_SECS = 1


class Severity(StrEnum):
    """How much a finding is likely to matter to a listener."""

    PROBLEM = "problem"  # Playback is likely broken or confusing.
    WARNING = "warning"  # Worth knowing about, but playback probably works.


@dataclass(frozen=True)
class Finding:
    severity: Severity
    plain: str
    technical: str


@dataclass(frozen=True)
class ChapterRow:
    """One table-of-contents entry, in playback order."""

    number: int
    title: str
    depth: int
    track_number: int  # 1-based position of the track the chapter starts in.
    start_in_track: int  # Seconds into that track.
    start_in_book: int  # Seconds from the start of the book.
    duration: int
    track_count: int


@dataclass(frozen=True)
class TrackRow:
    number: int  # 1-based.
    title: str | None
    href: str
    start_in_book: int
    duration: int


@dataclass(frozen=True)
class AudiobookReport:
    title: str
    author: str | None
    identifier: str
    publisher: str
    manifest_duration: int
    chapters: Sequence[ChapterRow]
    tracks: Sequence[TrackRow]
    findings: Sequence[Finding] = field(default_factory=list)

    @property
    def problems(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == Severity.PROBLEM]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == Severity.WARNING]

    @property
    def total_track_duration(self) -> int:
        return sum(t.duration for t in self.tracks)


@dataclass(frozen=True)
class UnreadableManifest:
    """The manifest could not be turned into an audiobook at all."""

    finding: Finding


def validation_findings(audiobook: Audiobook) -> list[Finding]:
    """The checks ``validate-audiobook-manifests`` runs, in the order it runs them."""
    findings: list[Finding] = []
    manifest = audiobook.manifest

    for track in manifest.reading_order:
        if (
            track.actual_duration
            and abs(track.duration - track.actual_duration)
            > TRACK_DURATION_TOLERANCE_SECS
        ):
            findings.append(
                Finding(
                    Severity.WARNING,
                    plain=(
                        f'Track "{track.title or track.href}" says it is '
                        f"{clock(track.duration)} long, but the audio file is "
                        f"{clock(track.actual_duration)}."
                    ),
                    technical=(
                        f"Track {track.title} ({track.href}) duration ({seconds_to_hms(track.duration)}) does not match "
                        f"actual file duration ({seconds_to_hms(track.actual_duration)})"
                    ),
                )
            )

    manifest_duration = manifest.metadata.duration
    toc_total_duration = audiobook.toc_total_duration
    track_total_duration = sum(track.duration for track in manifest.reading_order)
    track_actual_total_duration = sum(
        track.actual_duration for track in manifest.reading_order
    )
    segments_total_duration = sum(
        sum(seg.duration for seg in toc.audio_segments)
        for toc in audiobook.enhanced_toc_in_playback_order
    )

    if (
        toc_total_duration != track_total_duration
        or toc_total_duration != segments_total_duration
    ):
        technical = (
            f"Manifest duration ({seconds_to_hms(manifest_duration)}) does not match "
            f"ToC duration ({seconds_to_hms(toc_total_duration)}) does not match "
            f"track duration ({seconds_to_hms(track_total_duration)}) or "
            f"audio segments duration ({seconds_to_hms(segments_total_duration)})"
        )
        if track_actual_total_duration:
            technical += f" or actual track duration ({seconds_to_hms(round(track_actual_total_duration))})"
        findings.append(
            Finding(
                Severity.PROBLEM,
                plain=(
                    f"The chapters add up to {clock(toc_total_duration)}, but the "
                    f"audio files add up to {clock(track_total_duration)}. "
                    "Some audio may be skipped or chapters may jump to the wrong place."
                ),
                technical=technical,
            )
        )

    if segments := audiobook.pre_toc_unplayed_audio_segments:
        unplayed = sum(s.duration for s in segments)
        findings.append(
            Finding(
                Severity.WARNING,
                plain=(
                    f"The first {clock(unplayed)} of audio comes before the first "
                    "chapter, so listeners using the chapter list may never hear it."
                ),
                technical=(
                    "Un-played audio segments (before first ToC segment): "
                    f"{len(segments)} - total duration: {_format_delta(unplayed)}"
                ),
            )
        )

    reading_order_hrefs = set()
    for track in manifest.reading_order:
        if track.href in reading_order_hrefs:
            findings.append(
                Finding(
                    Severity.PROBLEM,
                    plain=(
                        f"The same audio file ({track.href}) is listed more than once, "
                        "so part of the book will repeat."
                    ),
                    technical=f"Duplicate ReadingOrder `href` found: {track.href}",
                )
            )
        reading_order_hrefs.add(track.href)

    if manifest.toc:
        toc_hrefs = set()
        for toc_entry in manifest.toc:
            href_without_fragment = toc_entry.href.rsplit("#", maxsplit=1)[0]
            if toc_entry.href in toc_hrefs:
                findings.append(
                    Finding(
                        Severity.WARNING,
                        plain=f'Chapter "{toc_entry.title}" is listed twice at the same spot.',
                        technical=f"Duplicate ToC `href` found: {toc_entry.href}",
                    )
                )
            if href_without_fragment not in reading_order_hrefs:
                findings.append(
                    Finding(
                        Severity.PROBLEM,
                        plain=(
                            f'Chapter "{toc_entry.title}" points to an audio file that '
                            "isn't in the book, so tapping it won't play anything."
                        ),
                        technical=f"ToC `href` not found in readingOrder: {href_without_fragment}",
                    )
                )
            toc_hrefs.add(toc_entry.href)

        for toc_entry in manifest.toc:
            if toc_entry.children:
                findings.append(
                    Finding(
                        Severity.WARNING,
                        plain=(
                            f'Chapter "{toc_entry.title}" has sub-chapters. Some apps '
                            "only show the top level of the chapter list."
                        ),
                        technical=f"ToC entry has children: {toc_entry.href}",
                    )
                )

    return findings


def extra_findings(
    audiobook: Audiobook, chapters: Sequence[ChapterRow]
) -> list[Finding]:
    """Checks the support app adds on top of the validator's."""
    findings: list[Finding] = []
    tracks = audiobook.manifest.reading_order

    for track in tracks:
        if track.duration <= 0:
            findings.append(
                Finding(
                    Severity.PROBLEM,
                    plain=f'Track "{track.title or track.href}" has no length, so it will be skipped.',
                    technical=f"Track duration is {track.duration}: {track.href}",
                )
            )

    for chapter in chapters:
        track = tracks[chapter.track_number - 1]
        if chapter.start_in_track > track.duration:
            findings.append(
                Finding(
                    Severity.PROBLEM,
                    plain=(
                        f'Chapter "{chapter.title}" (number {chapter.number} in the list) '
                        "starts after the end of its audio file, so it can't be played."
                    ),
                    technical=(
                        f"ToC offset {chapter.start_in_track}s is past the end of track "
                        f"#{chapter.track_number} ({track.duration}s)"
                    ),
                )
            )
        elif chapter.duration <= 0:
            findings.append(
                Finding(
                    Severity.WARNING,
                    plain=(
                        f'Chapter "{chapter.title}" (number {chapter.number} in the list) '
                        "has no length. Tapping it will jump straight to the next chapter."
                    ),
                    technical=f"ToC entry duration is {chapter.duration}s",
                )
            )

    declared = audiobook.manifest.metadata.duration
    track_total = sum(t.duration for t in tracks)
    if abs(declared - track_total) > max(60, track_total // 100):
        findings.append(
            Finding(
                Severity.WARNING,
                plain=(
                    f"The book says it is {clock(declared)} long, but its audio "
                    f"files add up to {clock(track_total)}. The length shown in "
                    "the app may be wrong."
                ),
                technical=(
                    f"metadata.duration ({declared}s) differs from the readingOrder total "
                    f"({track_total}s)"
                ),
            )
        )
    return findings


def check_audiobook(audiobook: Audiobook) -> AudiobookReport:
    """Summarize an audiobook and list everything wrong with it."""
    manifest = audiobook.manifest
    track_index = {t.href: i for i, t in enumerate(manifest.reading_order)}

    track_rows: list[TrackRow] = []
    elapsed = 0
    for i, track in enumerate(manifest.reading_order):
        track_rows.append(
            TrackRow(
                number=i + 1,
                title=track.title,
                href=track.href,
                start_in_book=elapsed,
                duration=track.duration,
            )
        )
        elapsed += track.duration

    chapter_rows: list[ChapterRow] = []
    for n, entry in enumerate(audiobook.enhanced_toc_in_playback_order, start=1):
        i = track_index[entry.track_href]
        chapter_rows.append(
            ChapterRow(
                number=n,
                title=entry.title,
                depth=entry.depth,
                track_number=i + 1,
                start_in_track=entry.track_offset,
                start_in_book=track_rows[i].start_in_book + entry.track_offset,
                duration=entry.duration,
                track_count=len(entry.audio_segments),
            )
        )

    author = manifest.metadata.author
    return AudiobookReport(
        title=manifest.metadata.title,
        author=", ".join(author) if isinstance(author, list) else author,
        identifier=manifest.metadata.identifier,
        publisher=manifest.metadata.publisher,
        manifest_duration=manifest.metadata.duration,
        chapters=chapter_rows,
        tracks=track_rows,
        findings=validation_findings(audiobook)
        + extra_findings(audiobook, chapter_rows),
    )


def check_manifest_json(data: bytes | str) -> AudiobookReport | UnreadableManifest:
    """Read a manifest and check it, explaining in plain words if it can't be read."""
    try:
        manifest = Manifest.model_validate_json(data)
    except ValidationError as e:
        return UnreadableManifest(
            Finding(
                Severity.PROBLEM,
                plain=(
                    "This manifest is missing required information or is badly formed, "
                    "so the app can't read it. Send the technical details to engineering."
                ),
                technical=str(e),
            )
        )
    if not manifest.reading_order:
        return UnreadableManifest(
            Finding(
                Severity.PROBLEM,
                plain="This manifest doesn't list any audio files.",
                technical="readingOrder is empty",
            )
        )
    try:
        return check_audiobook(Audiobook(manifest=manifest))
    except (KeyError, IndexError, ValueError) as e:
        # A chapter that points at a missing track breaks the chapter-to-track
        # mapping before any individual check can run.
        hrefs = {t.href for t in manifest.reading_order}
        missing = [
            entry.title
            for entry in manifest.toc_in_playback_order
            if entry.track_href not in hrefs
        ]
        named = (
            " Chapters pointing to missing audio: "
            + ", ".join(f'"{title}"' for title in missing)
            + "."
            if missing
            else ""
        )
        return UnreadableManifest(
            Finding(
                Severity.PROBLEM,
                plain=(
                    "The chapter list doesn't line up with the audio files, so the "
                    f"chapters can't be worked out.{named} Send the technical details "
                    "to engineering."
                ),
                technical=f"{type(e).__name__}: {e}",
            )
        )


def _format_delta(seconds: int | float) -> str:
    seconds_str = f"{seconds:.3f}".rstrip("0").rstrip(".")
    return f"{seconds_str}s / {seconds_to_hms(seconds)}"
