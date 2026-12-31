"""Movie, TV or home video, decided from file names by the real guessit."""

from __future__ import annotations

import json
import signal
import sys
from pathlib import Path
from typing import Any

import pytest

from keepone import metadata_video
from keepone.metadata_video import (
    VideoFields,
    VideoLibraryError,
    classify_video,
    video_problem,
)

HOME = VideoFields()


@pytest.fixture
def guessit() -> Any:
    return pytest.importorskip("guessit")


def classify(*paths: str) -> VideoFields:
    return classify_video(paths, max_year=2027)


def movie(title: str, year: int) -> VideoFields:
    return VideoFields("movie", title=title, release_year=year)


def tv(show: str, season: int, episode: int | None) -> VideoFields:
    return VideoFields("tv", show=show, season=season, episode=episode)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Casablanca (1942).mkv", movie("Casablanca", 1942)),
        ("The Godfather (1972).mkv", movie("The Godfather", 1972)),
        ("The Godfather [1972].mkv", movie("The Godfather", 1972)),
        ("The.Godfather.1972.1080p.BluRay.x264.mkv", movie("The Godfather", 1972)),
        # One marker of each kind is enough.
        ("2012.2009.720p.mkv", movie("2012", 2009)),
        ("Blade.Runner.2049.2017.WEB-DL.mkv", movie("Blade Runner 2049", 2017)),
        ("1917.2019.DVDRip.avi", movie("1917", 2019)),
        ("The.Godfather.1972.x265.mkv", movie("The Godfather", 1972)),
        ("The.Godfather.1972.HEVC.mkv", movie("The Godfather", 1972)),
        ("The Godfather (1972) {imdb-tt0068646}.mkv", movie("The Godfather", 1972)),
        ("10000 BC (2008) [tmdbid-7840].mkv", movie("10000 BC", 2008)),
        # Names with many large numbers.
        ("The Godfather (1972) {tmdb-9999} 3840x2160.mkv", movie("The Godfather", 1972)),
        ("The Godfather (1972) [1080p][9999F12A].mkv", movie("The Godfather", 1972)),
        # GX is a camera prefix only before a digit.
        ("GXTitle (1995).mkv", movie("GXTitle", 1995)),
        # Accepted limit: written like a movie, so taken for one.
        ("Birthday (2015).mp4", movie("Birthday", 2015)),
    ],
)
def test_movie_names(guessit: Any, name: str, expected: VideoFields) -> None:
    assert classify(name) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("severance 1x03.mkv", tv("severance", 1, 3)),
        ("24.S01E01.mkv", tv("24", 1, 1)),
        ("Friends.S10E17E18.mkv", tv("Friends", 10, 17)),
        ("Show.S00E01.mkv", tv("Show", 0, 1)),
        ("Show.S01.mkv", tv("Show", 1, None)),
        ("Show.S2015E03.mkv", tv("Show", 2015, 3)),
        # An episode number that SQLite could not store.
        ("Show.S01E99999999999999999999.mkv", tv("Show", 1, None)),
        ("Show.S01E02.tvdb-121361.mkv", tv("Show", 1, 2)),
        ("Show.2022.S38E8903.1080p.mkv", tv("Show", 38, 8903)),
        ("Show 20200102 S25E40.mkv", tv("Show", 25, 40)),
        ("Show - S01E02 [A1E23456].mkv", tv("Show", 1, 2)),
        ("Show Name - Season 2 Episode 5.mkv", tv("Show Name", 2, 5)),
        ("The.Daily.Show.2020-01-02.S01E02.mkv", tv("The Daily Show", 1, 2)),
        # Not a date, so not a camera name.
        ("20191399 Show.S01E02.mkv", tv("Show", 1, 2)),
        # Bytes that were not UTF-8 in the file system.
        ("x\udcff.S01E01.mkv", tv("x", 1, 1)),
    ],
)
def test_tv_names(guessit: Any, name: str, expected: VideoFields) -> None:
    assert classify(name) == expected


@pytest.mark.parametrize(
    "name",
    [
        # Each would be a TV episode without its camera prefix or leading date.
        "IMG_Show.S01E02.mkv",
        "VID_Show.S01E02.mkv",
        "MOV_Show.S01E02.mkv",
        "MVI_Show.S01E02.mkv",
        "DSC_Show.S01E02.mkv",
        "PXL_Show.S01E02.mkv",
        "GOPRShow.S01E02.mkv",
        "GX01 Show.S01E02.mkv",
        "DJI_Show.S01E02.mkv",
        "WP_Show.S01E02.mkv",
        "img_Show.S01E02.mkv",
        "2019-07-04 Show.S01E02.mkv",
        "20190704_Show.S01E02.mkv",
        # Numbered files are not season and episode.
        "SAM_1234.MP4",
        "100_0123.MP4",
        "clip_0102.avi",
        # A full date is not a release year.
        "WhatsApp Video 2020-01-02 at 11.11.11.mp4",
        "signal-2021-03-04-101112.mp4",
        "Screen Recording 2021-03-04 at 10.00.mov",
        "Party 20200102 (2001).mkv",
        "Screen Recording (2021) 1080p.mp4",
        "Diwali.avi",
        "The Jazz Singer (1899).mkv",
        "Metropolis (2099).mkv",
        # A title and a year alone are how people name their own videos.
        "Birthday 2015.mp4",
        "Beach trip 2019.mov",
        "The.Godfather.1972.mkv",
        "The.Godfather.1972-GRP.mkv",
        "Trip (2015-06).mp4",
        # guessit takes these for release markers, but home videos carry them too.
        "Birthday 2015 1920x1080.mp4",
        "Birthday 2015 1170x2532.mp4",
        "Birthday 2015 1080p60.mp4",
        "Birthday 2015 1080i.mts",
        "Birthday 2015 4K.mp4",
        "Birthday 2015 AVC.mts",
        "Birthday 2015 DivX.avi",
        "Birthday 2015 web.mp4",
        "Beach cam 2015.mp4",
        "Holiday 2012 TS.mp4",
        "Wedding DVD 2008.mp4",
        "Christmas 1994 VHSRip.avi",
        # A season that SQLite could not store.
        "99999999999999999999x01 Show.mkv",
        "Show.S99999999999999999999E01.mkv",
        # Several seasons in one file.
        "Show.S01-S03.mkv",
    ],
)
def test_home_names(guessit: Any, name: str) -> None:
    assert classify(name) == HOME


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="needs a processor-time timer")
@pytest.mark.parametrize(
    "name",
    [
        # guessit lists every number in between: hours of work and all the memory.
        "Show.S01-S9999999.mkv",
        "Show.1x01-1x9999999.mkv",
        "S01-S9999." * 24 + "mkv",
    ],
)
def test_a_name_that_keeps_guessit_busy_is_given_up(
    guessit: Any, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(metadata_video, "_MAX_SECONDS", 0.3)
    before = signal.getsignal(signal.SIGPROF)
    assert classify(name) == HOME
    assert classify(name, "Heat (1995).mkv") == movie("Heat", 1995)
    assert signal.getsignal(signal.SIGPROF) is before
    assert signal.getitimer(signal.ITIMER_PROF)[0] == 0


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        # Folder names say nothing.
        (["Home Videos/2008/Diwali.avi"], HOME),
        (["Show.S01E02/clip.mkv"], HOME),
        (["The Godfather (1972).mkv", "old/IMG_0001.mkv"], HOME),
        (["The Godfather (1972).mkv", "old/Show.S01E02.mkv"], tv("Show", 1, 2)),
        (["a/holiday.mkv", "b/Heat (1995).mkv", "c/Alien (1979).mkv"], movie("Heat", 1995)),
        (["Show.S01E02.mkv", "Other.S03E04.mkv"], tv("Show", 1, 2)),
        ([], HOME),
    ],
)
def test_several_paths(guessit: Any, paths: list[str], expected: VideoFields) -> None:
    assert classify(*paths) == expected


def test_guessit_settings_in_home_are_ignored(
    guessit: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for folder in (tmp_path / ".guessit", tmp_path / ".config" / "guessit"):
        folder.mkdir(parents=True)
        (folder / "options.json").write_text(json.dumps({"excludes": ["season"]}))
    monkeypatch.setenv("HOME", str(tmp_path))
    guessit.api.reset()  # it caches the settings it loaded
    try:
        assert classify("Show.S01E02.mkv") == tv("Show", 1, 2)
    finally:
        guessit.api.reset()


def test_a_name_guessit_fails_on_is_skipped(guessit: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    real = guessit.guessit

    def fail_on_one(name: str, options: dict[str, Any]) -> Any:
        if name.startswith("Bad"):
            raise guessit.api.GuessitException(name, options)
        return real(name, options)

    monkeypatch.setattr(guessit, "guessit", fail_on_one)
    assert classify("Bad.S01E01.mkv", "Heat (1995).mkv") == movie("Heat", 1995)


def test_missing_guessit_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "guessit", None)
    assert video_problem() == "not installed"
    with pytest.raises(VideoLibraryError):
        classify("Show.S01E02.mkv")
