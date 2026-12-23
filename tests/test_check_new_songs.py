"""Comparing local against remote: the first genuinely long web job."""

from pathlib import Path

import pytest

from pypl2mp3.services import check_new_songs as mod
from pypl2mp3.services.check_new_songs import NewSongsReport, check_new_songs

from tests.awaiting import finished
from tests.doubles import FakeProgress

PLAYLIST_ID = "PLP6XxNg42qDGMg1cR2PPPzwdoAOD1MQ97"
REMOTE_IDS = ["AAAAAAAAAAA", "BBBBBBBBBBB", "CCCCCCCCCCC"]


class _FakePlaylist:
    def __init__(self, url, *args, **kwargs):
        self.title = "fake"
        self.owner = "owner"
        self.length = len(REMOTE_IDS)
        self.video_urls = [
            f"https://www.youtube.com/watch?v={vid}" for vid in REMOTE_IDS
        ]


def _make_local(repo: Path, present: list[str]) -> None:
    folder = repo / f"owner - fake [{PLAYLIST_ID}]"
    folder.mkdir(parents=True)
    for vid in present:
        (folder / f"ARTIST - Title [{vid}].mp3").touch()


def test_reports_only_the_missing_videos(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, ["AAAAAAAAAAA"])

    report = check_new_songs(tmp_path, PLAYLIST_ID, FakeProgress())

    assert isinstance(report, NewSongsReport)
    assert report.total_remote == 3
    assert report.already_local == 1
    assert sorted(report.missing) == ["BBBBBBBBBBB", "CCCCCCCCCCC"]


def test_reports_nothing_missing_when_local_is_complete(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, REMOTE_IDS)

    report = check_new_songs(tmp_path, PLAYLIST_ID, FakeProgress())

    assert report.missing == []


def test_it_reports_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])
    progress = FakeProgress()

    check_new_songs(tmp_path, PLAYLIST_ID, progress)

    kinds = [event[0] for event in progress.events]
    assert "stage_started" in kinds
    assert "stage_done" in kinds


def test_a_remote_failure_surfaces_rather_than_reporting_zero(
    tmp_path, monkeypatch
):
    """Reporting "nothing new" after a network failure would be a lie."""

    class _Failing:
        def __init__(self, url, *args, **kwargs):
            raise RuntimeError("network down")

    monkeypatch.setattr(mod, "Playlist", _Failing)
    _make_local(tmp_path, [])

    with pytest.raises(Exception):
        check_new_songs(tmp_path, PLAYLIST_ID, FakeProgress())


class _FailingOnAttributeAccess:
    """pytubefix fetches lazily: the constructor is silent, reads fail.

    A guard placed only around `Playlist(url)` protects nothing, because
    the constructor does no I/O. The real request fires on the first
    attribute read (`.video_urls`, `.owner`, `.title`), so that is where a
    real network failure actually surfaces.
    """

    def __init__(self, url, *args, **kwargs):
        pass

    @property
    def video_urls(self):
        raise RuntimeError("network down")

    @property
    def owner(self):
        raise RuntimeError("network down")

    @property
    def title(self):
        raise RuntimeError("network down")


def test_a_failure_on_attribute_access_surfaces_too(tmp_path, monkeypatch):
    """The constructor can succeed while every attribute read still fails.

    This is the failure mode a bare `try/except` around the constructor
    would miss entirely: nothing raises until `.video_urls` (or `.owner`,
    or `.title`) is read one line later. Silently catching that and
    returning an empty report would report "nothing new" after a real
    network failure — exactly the lie the other failure test guards
    against, but from the other entry point.
    """

    monkeypatch.setattr(mod, "Playlist", _FailingOnAttributeAccess)
    _make_local(tmp_path, [])

    with pytest.raises(Exception):
        check_new_songs(tmp_path, PLAYLIST_ID, FakeProgress())


async def test_the_route_starts_a_job_and_exposes_its_status(
    tmp_path, monkeypatch
):
    import httpx

    from pypl2mp3.web.app import create_app

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    # An ASYNC client, deliberately: the route schedules a background task on
    # the running loop. A sync httpx.Client drives the app through a
    # short-lived portal loop, so the task would be orphaned between the two
    # requests and the status read would be meaningless.
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        started = await client.post(f"/playlists/{PLAYLIST_ID}/check")
        assert started.status_code == 200
        job_id = started.json()["job_id"]
        assert job_id == f"check:{PLAYLIST_ID}"

        status = await client.get(f"/jobs/{job_id}")
        assert status.status_code == 200
        assert status.json()["state"] in {"pending", "running", "completed"}

        assert (await client.get("/jobs/nope")).status_code == 404

        # The check this started runs in a thread, and that thread
        # belongs to this test: it does not end leaving one at work.
        await finished(app, job_id)


async def test_the_route_carries_progress_events_through_to_the_job_status(
    tmp_path, monkeypatch
):
    """A progress event emitted by the service must be readable over HTTP.

    `WebProgress` is built with the job's own id, and the job is started
    with `f"check:{playlist_id}"`. If those two ever drifted apart,
    `JobRegistry.emit` would silently drop every event for an unknown job
    id, and a test that only checks the job's *state* would never notice —
    `events` would just stay empty forever. This test reads `events` back
    over HTTP to make sure that link actually holds.
    """

    import asyncio

    import httpx

    from pypl2mp3.web.app import create_app

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as client:
        started = await client.post(f"/playlists/{PLAYLIST_ID}/check")
        assert started.status_code == 200
        job_id = started.json()["job_id"]

        # The job runs through asyncio.to_thread, so it settles on its own
        # schedule. Poll with a bound instead of a fixed sleep, and fail
        # loudly rather than hang if it never settles.
        status = None
        for _ in range(50):
            status = (await client.get(f"/jobs/{job_id}")).json()
            if status["state"] not in {"pending", "running"}:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("job did not settle within the polling budget")

        assert status["state"] == "completed", status
        kinds = [event["kind"] for event in status["events"]]
        assert "stage_started" in kinds
        assert "stage_done" in kinds


async def test_a_second_check_on_the_same_playlist_is_refused(
    tmp_path, monkeypatch
):
    """Two checks on one playlist would duplicate the network work."""

    import asyncio
    import threading

    import httpx

    from pypl2mp3.web.app import create_app

    # A playlist that never finishes, so the first job is still running when
    # the second request arrives. Without this the race is unwinnable.
    #
    # Held open rather than asleep for a fixed time. The check runs in
    # asyncio.to_thread, and cancelling reaches the task, never the
    # thread it is waiting on — so a sleep outlived the test, woke
    # inside a later one and took the whole run down with it.
    holding = threading.Event()

    class _SlowPlaylist(_FakePlaylist):
        def __init__(self, url, *args, **kwargs):
            super().__init__(url, *args, **kwargs)
            holding.wait(10)

    monkeypatch.setattr(mod, "Playlist", _SlowPlaylist)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            assert (
                await client.post(f"/playlists/{PLAYLIST_ID}/check")
            ).status_code == 200

            # Let the job reach RUNNING before asking again.
            await asyncio.sleep(0.1)

            second = await client.post(f"/playlists/{PLAYLIST_ID}/check")
            assert second.status_code == 409
    finally:
        # Let the run finish instead of cancelling it. The thread is
        # what has to be released, and only the event it is waiting on
        # can do that; the task would be collected with the thread
        # still inside the check.
        holding.set()
        await finished(app, f"check:{PLAYLIST_ID}")


class _NamedVideo:
    def __init__(self, url, *args, **kwargs):
        self.video_id = url.rsplit("=", 1)[-1]
        self.author = "ARTIST"
        self.title = f"Song {self.video_id[0]}"


def test_names_are_not_fetched_unless_asked(tmp_path, monkeypatch):
    """One request per song. A caller that only wants the count would go
    from one round trip to thirty-one without noticing."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    asked = []
    monkeypatch.setattr(
        mod, "YouTube", lambda url, *a, **k: asked.append(url)
    )
    _make_local(tmp_path, [])
    progress = FakeProgress()

    check_new_songs(tmp_path, PLAYLIST_ID, progress)

    assert asked == [], f"{len(asked)} names fetched by a plain check"
    assert [e for e in progress.events if e[0] == "item_listed"] == []


def test_each_missing_song_is_announced_by_name(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    monkeypatch.setattr(mod, "YouTube", _NamedVideo)
    _make_local(tmp_path, [REMOTE_IDS[0]])
    progress = FakeProgress()

    check_new_songs(tmp_path, PLAYLIST_ID, progress, with_labels=True)

    listed = [(e[1], e[2]) for e in progress.events if e[0] == "item_listed"]
    assert listed == [
        ("BBBBBBBBBBB", "ARTIST - Song B"),
        ("CCCCCCCCCCC", "ARTIST - Song C"),
    ], listed


def test_a_song_youtube_will_not_name_still_gets_a_row(tmp_path, monkeypatch):
    """Bot detection, age restriction, a deleted video: refusals are
    common enough that treating one as fatal would break the panel on
    exactly the playlists that need it most. The song can still be
    imported — it is the name that is missing, not the song."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)

    def refuse(url, *args, **kwargs):
        raise RuntimeError("This request was detected as a bot")

    monkeypatch.setattr(mod, "YouTube", refuse)
    _make_local(tmp_path, [])
    progress = FakeProgress()

    report = check_new_songs(tmp_path, PLAYLIST_ID, progress, with_labels=True)

    listed = [(e[1], e[2]) for e in progress.events if e[0] == "item_listed"]
    assert [row[0] for row in listed] == REMOTE_IDS, listed
    assert all(row[1] == "" for row in listed), (
        f"a refused name should be empty, not the id: {listed}\n"
        "The panel shows the id on its own line either way, and a name "
        "that is secretly an id reads as a song called dQw4w9WgXcQ "
        "rather than as one nobody could name."
    )
    assert report.missing == REMOTE_IDS


def test_naming_reports_how_far_along_it_is(tmp_path, monkeypatch):
    """Thirty names is thirty round trips. A panel that says nothing for
    the whole minute is indistinguishable from a hung server."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    monkeypatch.setattr(mod, "YouTube", _NamedVideo)
    _make_local(tmp_path, [])
    progress = FakeProgress()

    check_new_songs(tmp_path, PLAYLIST_ID, progress, with_labels=True)

    percents = [e[2] for e in progress.events if e[0] == "stage_progress"]
    assert len(percents) > 1, (
        f"only {percents} reported, so the wait is a blank screen"
    )
    assert percents == sorted(percents), percents


class VideoPrivate(Exception):
    """Named for what pytubefix raises: the classifier reads the name.

    One of the dozen the library has for a video that is simply not
    available — nothing to do with the client doing the asking.
    """


def test_a_refusal_is_counted_apart_from_a_video_nobody_titled(
    tmp_path, monkeypatch
):
    """Both end as an empty name, and only one is worth acting on.

    YouTube turning down every request is a client that has fallen
    behind; a private video is a property of the video. The panel can
    only tell the reader which if the report counts them apart.
    """

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)

    def refuse(url, *args, **kwargs):
        # A refusal as it actually arrives here: YouTube answers without
        # a videoDetails block, and reading `author` lets the KeyError
        # out raw rather than as BotDetection.
        raise KeyError("videoDetails")

    monkeypatch.setattr(mod, "YouTube", refuse)
    _make_local(tmp_path, [])

    report = check_new_songs(
        tmp_path, PLAYLIST_ID, FakeProgress(), with_labels=True
    )

    assert report.unnamed == len(REMOTE_IDS), report
    assert report.refused == len(REMOTE_IDS), (
        "a refusal read through `author` must still count as one — that "
        "is the only shape it takes on this path"
    )


def test_a_video_that_is_off_limits_is_not_the_client_s_fault(
    tmp_path, monkeypatch
):
    """Counted as unnamed, never as refused: telling the reader to go
    and update a library would send them after the wrong thing."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)

    def unavailable(url, *args, **kwargs):
        raise VideoPrivate("this video is private")

    monkeypatch.setattr(mod, "YouTube", unavailable)
    _make_local(tmp_path, [])

    report = check_new_songs(
        tmp_path, PLAYLIST_ID, FakeProgress(), with_labels=True
    )

    assert report.unnamed == len(REMOTE_IDS), report
    assert report.refused == 0, report


def test_names_that_arrive_leave_nothing_to_report(tmp_path, monkeypatch):
    """The counts are what the panel reads to decide whether to say
    anything at all, so a working check must leave them at zero."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    monkeypatch.setattr(mod, "YouTube", _NamedVideo)
    _make_local(tmp_path, [])

    named = check_new_songs(
        tmp_path, PLAYLIST_ID, FakeProgress(), with_labels=True
    )
    assert (named.unnamed, named.refused) == (0, 0), named

    # And a check that never asked for a name has not failed to get one.
    counted = check_new_songs(tmp_path, PLAYLIST_ID, FakeProgress())
    assert (counted.unnamed, counted.refused) == (0, 0), counted
