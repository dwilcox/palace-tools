from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from palace.tools.cli.summarize_rwpm_audio_manifest import text_with_time_delta
from palace.tools.models.internal.rwpm_audio.audiobook import Audiobook
from palace.tools.support.audiobook_check import (
    AudiobookReport,
    Severity,
    UnreadableManifest,
    check_manifest_json,
    validation_findings,
)
from tests.fixtures.file import FixtureFile


@pytest.fixture()
def manifest(file_fixture: FixtureFile) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(file_fixture("manifest.json").read_text())
    return data


def _report(manifest: dict[str, Any]) -> AudiobookReport:
    result = check_manifest_json(json.dumps(manifest))
    assert isinstance(result, AudiobookReport)
    return result


def test_healthy_manifest_has_no_findings(manifest: dict[str, Any]) -> None:
    report = _report(manifest)

    assert report.findings == []
    assert report.title == "Dungeon Crawler Carl"
    assert report.author == "Matt Dinniman"
    assert len(report.tracks) == len(manifest["readingOrder"])
    assert len(report.chapters) == len(manifest["toc"])
    assert report.total_track_duration == manifest["metadata"]["duration"]


def test_chapter_rows_place_chapters_in_the_book(manifest: dict[str, Any]) -> None:
    report = _report(manifest)
    first_track = manifest["readingOrder"][0]["duration"]

    opening, chapter_1 = report.chapters[0], report.chapters[1]
    assert (opening.track_number, opening.start_in_book) == (1, 0)
    # "Chapter 1" starts 1 second into the second track.
    assert chapter_1.track_number == 2
    assert chapter_1.start_in_track == 1
    assert chapter_1.start_in_book == first_track + 1
    assert sum(c.duration for c in report.chapters) == report.total_track_duration


def test_duplicate_track_is_a_problem(manifest: dict[str, Any]) -> None:
    manifest["readingOrder"].append(dict(manifest["readingOrder"][0]))

    report = _report(manifest)

    [finding] = [f for f in report.findings if "Duplicate ReadingOrder" in f.technical]
    assert finding.severity == Severity.PROBLEM
    assert "listed more than once" in finding.plain


def test_audio_before_first_chapter_is_reported_as_the_cli_words_it(
    manifest: dict[str, Any],
) -> None:
    manifest["toc"] = manifest["toc"][1:]  # Drop "Opening Credits".

    report = _report(manifest)

    [finding] = [f for f in report.findings if "Un-played" in f.technical]
    assert finding.severity == Severity.WARNING
    unplayed = manifest["readingOrder"][0]["duration"] + 1
    # Same wording validate-audiobook-manifests printed before the refactor.
    assert finding.technical == text_with_time_delta(
        "Un-played audio segments (before first ToC segment): 2",
        delta_secs=unplayed,
        delta_label="total duration",
    )


def test_chapter_past_end_of_its_track_is_a_problem(manifest: dict[str, Any]) -> None:
    track = manifest["readingOrder"][1]
    manifest["toc"][1]["href"] = f"{track['href']}#t={track['duration'] + 30}"

    report = _report(manifest)

    assert any(
        f.severity == Severity.PROBLEM and "starts after the end" in f.plain
        for f in report.findings
    )


def test_declared_length_mismatch_is_a_warning(manifest: dict[str, Any]) -> None:
    manifest["metadata"]["duration"] += 3600

    report = _report(manifest)

    [finding] = report.findings
    assert finding.severity == Severity.WARNING
    assert "length shown in the app may be wrong" in finding.plain


def test_chapter_pointing_at_missing_track_is_named(manifest: dict[str, Any]) -> None:
    manifest["toc"][2]["href"] = "missing.mp3#t=0"

    result = check_manifest_json(json.dumps(manifest))

    assert isinstance(result, UnreadableManifest)
    assert '"Part I"' in result.finding.plain


def test_badly_formed_manifest_is_unreadable() -> None:
    result = check_manifest_json(b'{"metadata": {}}')

    assert isinstance(result, UnreadableManifest)
    assert result.finding.severity == Severity.PROBLEM
    assert "readingOrder" in result.finding.technical


def test_validation_findings_use_real_file_lengths(
    manifest: dict[str, Any], tmp_path: Path
) -> None:
    manifest_file = tmp_path / "manifest.json"
    manifest_file.write_text(json.dumps(manifest))
    audiobook = Audiobook.from_manifest_file(manifest_file)
    audiobook.manifest.reading_order[0].actual_duration = 99.0

    [finding] = validation_findings(audiobook)

    assert finding.technical.startswith("Track 9798350430943_001.mp3 (")
    assert "does not match actual file duration (0:01:39)" in finding.technical
