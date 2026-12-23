"""Clicking the button must show something — including when it fails."""

import asyncio
import re
import threading

import httpx
import pytest

from pypl2mp3.services import check_new_songs as mod
from pypl2mp3.web.app import create_app

from tests.awaiting import finished
from tests.refusals import raised_by_pytubefix

PLAYLIST_ID = "PLP6XxNg42qDGMg1cR2PPPzwdoAOD1MQ97"
REMOTE_IDS = ["AAAAAAAAAAA", "BBBBBBBBBBB"]
HX = {"HX-Request": "true"}


class _FakePlaylist:
    def __init__(self, url, *args, **kwargs):
        self.title = "fake"
        self.owner = "owner"
        self.length = len(REMOTE_IDS)
        self.video_urls = [
            f"https://www.youtube.com/watch?v={vid}" for vid in REMOTE_IDS
        ]


class _FailingPlaylist:
    def __init__(self, url, *args, **kwargs):
        raise RuntimeError("network down")


def _make_local(repo, present):
    folder = repo / f"owner - fake [{PLAYLIST_ID}]"
    folder.mkdir(parents=True)
    for vid in present:
        (folder / f"ARTIST - Title [{vid}].mp3").touch()


def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def _settle(client, job_id):
    """Poll until the job leaves its running states, or fail loudly."""

    for _ in range(50):
        body = (await client.get(f"/jobs/{job_id}", headers=HX)).text
        if "hx-get" not in body:
            return body
        await asyncio.sleep(0.05)

    pytest.fail(f"job {job_id} never settled")


async def test_the_json_api_is_unchanged_without_the_htmx_header(
    tmp_path, monkeypatch
):
    """The task 6 contract must survive: no header, still JSON."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    async with _client(app) as client:
        response = await client.post(f"/playlists/{PLAYLIST_ID}/check")

        # The check this started runs in a thread, and that thread
        # belongs to this test: it does not end leaving one at work.
        await finished(app, f"check:{PLAYLIST_ID}")

    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["job_id"] == f"check:{PLAYLIST_ID}"


async def test_the_button_gets_a_fragment_that_polls_itself(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    async with _client(app) as client:
        body = (
            await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
        ).text
        await finished(app, f"check:{PLAYLIST_ID}")

    assert 'id="imports-body"' in body, body[:200]
    assert f'hx-get="/fragments/imports?playlist={PLAYLIST_ID}"' in body
    assert "hx-trigger" in body


async def test_the_started_fragment_and_its_polls_are_one_element(
    tmp_path, monkeypatch
):
    """The polling swap rests on one id equality — assert it directly.

    The fragment the POST returns and the fragment each poll returns
    must name the same element: the poll replaces itself by outerHTML,
    and the button that started it targets that id. If the two drift, the
    first poll detaches the pane from the document and the browser never
    learns the job finished.
    """

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    async with _client(app) as client:
        post_fragment = (
            await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
        ).text
        get_fragment = (
            await client.get(
                f"/fragments/imports?playlist={PLAYLIST_ID}", headers=HX
            )
        ).text
        await finished(app, f"check:{PLAYLIST_ID}")

    post_div = re.search(r'<div id="([^"]+)"', post_fragment)
    get_div = re.search(r'<div id="([^"]+)"', get_fragment)

    assert post_div and get_div, (
        f"expected <div id=...> in both fragments; got post={post_div}, "
        f"get={get_div}"
    )
    assert post_div.group(1) == get_div.group(1)

    # And it polls for the playlist it actually represents. Scoped,
    # because the pane is one element serving every playlist: an
    # unscoped poll would answer with whichever one the server guessed.
    polled = re.search(r'hx-get="/fragments/imports\?playlist=([^"]+)"',
                       post_fragment)
    assert polled, f"the started fragment does not poll: {post_fragment[:200]}"
    assert polled.group(1) == PLAYLIST_ID


async def test_polling_stops_once_the_job_is_done(tmp_path, monkeypatch):
    """Without this, the browser would poll a finished job forever."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, [])

    async with _client(create_app(tmp_path)) as client:
        await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
        settled = await _settle(client, f"check:{PLAYLIST_ID}")

    assert "hx-trigger" not in settled
    assert "hx-get" not in settled


async def test_a_completed_check_reports_what_it_found(tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    _make_local(tmp_path, ["AAAAAAAAAAA"])

    async with _client(create_app(tmp_path)) as client:
        await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
        settled = await _settle(client, f"check:{PLAYLIST_ID}")

    # The playlist id itself contains "1", so a bare "1" in settled would
    # pass no matter what the template rendered. Pin down both the wording
    # and the count it must report: one of REMOTE_IDS is present locally,
    # so exactly one is missing.
    assert "new song(s)" in settled
    assert "1 new song(s)" in settled


async def test_a_failed_check_shows_the_error_rather_than_nothing(
    tmp_path, monkeypatch
):
    """Silence after a failure is the worst outcome: it reads as success."""

    monkeypatch.setattr(mod, "Playlist", _FailingPlaylist)
    _make_local(tmp_path, [])

    async with _client(create_app(tmp_path)) as client:
        await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
        settled = await _settle(client, f"check:{PLAYLIST_ID}")

    # The template's own literal "Check failed:" would satisfy a check for
    # "failed" regardless of whether the actual error ever reached the
    # page, so the error text itself is the only assertion that proves it.
    assert "network down" in settled


async def test_a_second_click_says_so_instead_of_looking_inert(
    tmp_path, monkeypatch
):
    """HTMX does not swap on a 4xx, so a bare 409 would show nothing."""

    # Held open rather than asleep for a fixed time. The check runs in
    # asyncio.to_thread, and cancelling reaches the task, never the
    # thread it is waiting on — so a sleep outlived the test, woke
    # inside a later one and took the whole run down with it.
    holding = threading.Event()

    class _Slow(_FakePlaylist):
        def __init__(self, url, *args, **kwargs):
            holding.wait(10)
            super().__init__(url, *args, **kwargs)

    monkeypatch.setattr(mod, "Playlist", _Slow)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    try:
        async with _client(app) as client:
            await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
            await asyncio.sleep(0.1)
            second = await client.post(
                f"/playlists/{PLAYLIST_ID}/check", headers=HX
            )

            # HTMX never swaps on a 4xx, so a 409 here would leave the
            # screen exactly as it was — indistinguishable from a dead
            # button. The answer is the pane, in-band, showing the run that
            # is already going.
            assert second.status_code == 200
            assert 'id="imports-body"' in second.text
            assert "Looking for new songs" in second.text, (
                "the second click says nothing about the run already going"
            )

            # And it must still poll. Swapping in a fragment without
            # hx-get/hx-trigger would detach the live poller from the
            # document, and the browser would never learn the job finished —
            # the exact inert-button failure this exists to remove.
            assert "hx-get" in second.text
            assert "hx-trigger" in second.text
    finally:
        # Let the run finish instead of cancelling it. The thread is
        # what has to be released, and only the event it is waiting on
        # can do that; the task would be collected with the thread
        # still inside the check.
        holding.set()
        await finished(app, f"check:{PLAYLIST_ID}")


class _NamedVideo:
    def __init__(self, url, *args, **kwargs):
        self.author = "ARTIST"
        self.title = "Title"


async def _pane_after_a_check(tmp_path, monkeypatch, youtube):
    """Run one check to the end and hand back the pane it leaves."""

    monkeypatch.setattr(mod, "Playlist", _FakePlaylist)
    monkeypatch.setattr(mod, "YouTube", youtube)
    _make_local(tmp_path, [])
    app = create_app(tmp_path)

    async with _client(app) as client:
        await client.post(f"/playlists/{PLAYLIST_ID}/check", headers=HX)
        await finished(app, f"check:{PLAYLIST_ID}")

        return (
            await client.get(
                f"/fragments/imports?playlist={PLAYLIST_ID}", headers=HX
            )
        ).text


async def test_the_pane_says_so_when_youtube_named_nothing(
    tmp_path, monkeypatch
):
    """A column of "unnamed" is also what a playlist of untitled videos
    looks like, and the reader cannot tell the two apart from the rows.

    Only one of them is worth doing something about, and what to do is
    not guessable from the panel either — hence the name of the library
    in the sentence.
    """

    def refuse(url, *args, **kwargs):
        # The shape pytubefix really raises: the name over the KeyError
        # it explains. Every other reason YouTube gives is chained the
        # same way, and the pane must not advise on those.
        raise raised_by_pytubefix(
            "LOGIN_REQUIRED", "Sign in to confirm you\u2019re not a bot"
        )

    pane = await _pane_after_a_check(tmp_path, monkeypatch, refuse)

    assert "YouTube named none of these songs" in pane, pane[:400]
    assert "pytubefix" in pane, (
        "the pane says nothing can be named and not what to do about it"
    )
    assert "would stop an import started now" in pane, (
        "a reader told only that the names failed will go and start an "
        "import that fails the same way"
    )


async def test_a_playlist_of_untitled_videos_blames_no_library(
    tmp_path, monkeypatch
):
    """The names are missing either way. Sending the reader off to
    update something would be sending them after the wrong thing."""

    def unavailable(url, *args, **kwargs):
        raise raised_by_pytubefix("ERROR", "This video is private")

    pane = await _pane_after_a_check(tmp_path, monkeypatch, unavailable)

    assert "YouTube named none of these songs" in pane, pane[:400]
    assert "pytubefix" not in pane, (
        "a private video is not a client that has fallen behind"
    )


async def test_the_pane_keeps_quiet_when_the_names_arrive(
    tmp_path, monkeypatch
):
    """The note is for a failure, and most checks are not one."""

    pane = await _pane_after_a_check(tmp_path, monkeypatch, _NamedVideo)

    assert "YouTube named none" not in pane, pane[:400]
    assert "ARTIST - Title" in pane, (
        "the names arrived, so the rows must be showing them"
    )
