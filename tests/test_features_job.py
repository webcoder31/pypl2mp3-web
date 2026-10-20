"""Filling the library with vectors: at import, in bulk, and one at a time."""

import asyncio
import pathlib
import re
import threading
from pathlib import Path

import httpx
from mutagen.id3 import ID3, TXXX

from pypl2mp3.libs.features import (
    FEATURE_COUNT,
    FeatureError,
    store_features,
)
from pypl2mp3.services.find_song import song_key_in_folder
from pypl2mp3.web.app import create_app

PLAYLIST = "Owner - Alpha [PL0000000000000000000000000000001]"
_MP3_FRAME = b"\xff\xfb\x90\xc0" + b"\x00" * 413


def _song(repo: Path, vid: str) -> Path:
    folder = repo / PLAYLIST
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"ARTIST - Title [{vid}].mp3"
    path.write_bytes(_MP3_FRAME * 8)
    frames = ID3()
    frames.add(TXXX(encoding=3, desc="YouTube ID", text=vid))
    frames.save(path)
    return path


async def _settled(client, job_id="features"):
    """Poll a job until it stops running, as the pane does."""

    for _ in range(200):
        state = (await client.get(f"/jobs/{job_id}")).json()
        if state["state"] in ("completed", "failed", "cancelled"):
            return state
        await asyncio.sleep(0.02)

    raise AssertionError(f"job never settled: {state}")


async def test_the_bulk_job_writes_a_vector_into_every_song(
    tmp_path, monkeypatch
):
    from pypl2mp3.web import app as web

    for vid in ("aaaaaaaaaaa", "bbbbbbbbbbb"):
        _song(tmp_path, vid)

    # The extractor has its own tests; this one is about the job.
    seen = []
    monkeypatch.setattr(
        web, "features_for",
        lambda path: (seen.append(path), [1.0] * FEATURE_COUNT)[1],
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(tmp_path)),
        base_url="http://test",
    ) as client:
        started = await client.post("/features/analyse")
        assert started.status_code == 200, started.text

        state = await _settled(client)

    assert state["state"] == "completed", state
    assert state["result"] == {"analysed": 2, "failed": 0, "total": 2}
    assert len(seen) == 2


async def test_a_song_that_cannot_be_analysed_does_not_fail_the_run(
    tmp_path, monkeypatch
):
    """One unreadable file out of 944 must not cost the other 943."""

    from pypl2mp3.libs.features import FeatureError
    from pypl2mp3.web import app as web

    _song(tmp_path, "aaaaaaaaaaa")
    _song(tmp_path, "bbbbbbbbbbb")

    def refuse(path):
        if "bbbbbbbbbbb" in path.name:
            raise FeatureError("nope")
        return [1.0] * FEATURE_COUNT

    monkeypatch.setattr(web, "features_for", refuse)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(tmp_path)),
        base_url="http://test",
    ) as client:
        await client.post("/features/analyse")
        state = await _settled(client)

    assert state["state"] == "completed", state
    assert state["result"] == {"analysed": 1, "failed": 1, "total": 2}


async def test_asking_twice_joins_the_run_rather_than_starting_a_second(
    tmp_path, monkeypatch
):
    """Two passes over the same 944 files, each rewriting the same tags,
    is how a library gets a half-written MP3 in it."""

    from pypl2mp3.web import app as web

    _song(tmp_path, "aaaaaaaaaaa")
    monkeypatch.setattr(web, "features_for",
                        lambda path: [1.0] * FEATURE_COUNT)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(tmp_path)),
        base_url="http://test",
    ) as client:
        first = await client.post("/features/analyse")
        second = await client.post("/features/analyse")

        assert second.status_code == 200, second.text
        assert second.json()["job_id"] == first.json()["job_id"]

        await _settled(client)


async def test_two_songs_are_analysed_at_the_same_time(tmp_path, monkeypatch):
    """The whole loop used to sit inside one `asyncio.to_thread`, so 944
    songs were decoded one after another: measured on the real library,
    3.49s each on one thread against 1.34s on four — forty minutes
    against fifteen. The pass is meant to be re-run, too: the frame's
    owner carries a version precisely so that changing how a feature is
    computed makes every existing frame invisible.

    A barrier rather than a sleep and a hopeful assertion. Two songs
    must be in flight at once for either to get past it, which a
    sequential loop cannot do at any speed.
    """

    from pypl2mp3.web import app as web

    for vid in ("aaaaaaaaaaa", "bbbbbbbbbbb"):
        _song(tmp_path, vid)

    # Short enough that a sequential loop breaks the barrier and lets
    # the job settle, so the failure read here is the one below and not
    # `_settled` giving up with nothing to say.
    together = threading.Barrier(2, timeout=2)
    threads = set()

    def wait_for_the_other(path):
        threads.add(threading.current_thread().ident)
        together.wait()
        return [1.0] * FEATURE_COUNT

    monkeypatch.setattr(web, "features_for", wait_for_the_other)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(tmp_path)),
        base_url="http://test",
    ) as client:
        await client.post("/features/analyse")
        state = await _settled(client)

    assert state["result"] == {"analysed": 2, "failed": 0, "total": 2}, (
        "neither song got through the barrier, so they never overlapped"
    )
    assert len(threads) == 2, threads


async def test_the_pool_does_not_grow_with_the_library(tmp_path, monkeypatch):
    """A thread per song is 944 threads, 944 ffmpeg processes and a
    machine that stops answering. The cap is fixed and small: past four
    the gain is measured in hundredths and the console it shares the
    processor with is what pays for them."""

    from pypl2mp3.web.app import ANALYSIS_THREADS
    from pypl2mp3.web import app as web

    for at in range(24):
        _song(tmp_path, f"song{at:07d}")

    threads = set()
    busy = threading.Event()

    def note(path):
        threads.add(threading.current_thread().ident)
        # Long enough that the pool has every reason to open another
        # thread if it is allowed to.
        busy.wait(0.02)
        return [1.0] * FEATURE_COUNT

    monkeypatch.setattr(web, "features_for", note)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(tmp_path)),
        base_url="http://test",
    ) as client:
        await client.post("/features/analyse")
        state = await _settled(client)

    assert state["result"]["analysed"] == 24
    assert len(threads) <= ANALYSIS_THREADS, threads


def test_the_import_asks_for_a_vector_without_depending_on_one():
    """Best effort, exactly like the waveform beside it: a vector that
    cannot be computed is not a failed import."""

    source = Path("src/pypl2mp3/services/import_playlist.py").read_text()

    # Called, and not merely defined: a helper nobody reaches leaves
    # every imported song without a vector until the bulk job is run by
    # hand, which is a thing nobody would think to do.
    assert "_store_features, song.path" in source, (
        "the import never analyses anything"
    )
    assert "_store_waveform, song.path" in source, (
        "the waveform call this one stands beside has moved"
    )

    block = source[source.index("def _store_features"):]
    block = block[:block.index("\n\n\n")]
    assert "features_for" in block, block
    assert "except Exception" in block, block


# ----------------------------------------------------------------------
# One song at a time. A song dropped into a playlist by hand never went
# through an import, so it carries no vector and the panel could only
# say so — the one cure on offer being a pass over the whole library.
# ----------------------------------------------------------------------


def _key(vid: str) -> str:
    return song_key_in_folder(PLAYLIST, vid)


async def _panel(client, vid: str, query: str = "") -> str:
    return (await client.get(f"/fragments/inspector/{_key(vid)}{query}")).text


async def _console(repo):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(repo)),
        base_url="http://test",
    )


async def test_analysing_one_song_gives_it_the_vector_it_lacked(
    tmp_path, monkeypatch
):
    """The panel stops saying the song has none, which is the whole
    point of the control: the sentence it sits under is the only sign
    the reader had that anything was missing."""

    from pypl2mp3.web import app as web

    path = _song(tmp_path, "aaaaaaaaaaa")

    # The extractor has its own tests; this one is about the route. It
    # writes for real, so what follows travels the whole way back —
    # file, listing, space — rather than through the double.
    monkeypatch.setattr(
        web, "features_for",
        lambda song: (store_features(song, [1.0] * FEATURE_COUNT),
                      [1.0] * FEATURE_COUNT)[1],
    )

    async with await _console(tmp_path) as client:
        before = await _panel(client, "aaaaaaaaaaa")
        assert "has not been analysed yet" in before

        done = await client.post(f"/songs/{_key('aaaaaaaaaaa')}/analyse")
        assert done.status_code == 200, done.text
        assert "has not been analysed yet" not in done.text, done.text

        after = await _panel(client, "aaaaaaaaaaa")

    assert "has not been analysed yet" not in after, (
        "the vector did not survive the request that wrote it"
    )
    assert path.read_bytes().count(b"\xff\xfb") > 0, "the audio was lost"


async def test_the_control_is_offered_only_to_a_song_without_one(
    tmp_path, monkeypatch
):
    """An action with nothing to do is not offered. A song that already
    has a vector gets the ordinary empty-panel sentence and no button,
    because analysing it again would decode the file for no change."""

    _song(tmp_path, "aaaaaaaaaaa")
    known = _song(tmp_path, "bbbbbbbbbbb")
    store_features(known, [0.5] * FEATURE_COUNT)

    async with await _console(tmp_path) as client:
        without = await _panel(client, "aaaaaaaaaaa")
        with_one = await _panel(client, "bbbbbbbbbbb")

    assert "/analyse" in without, "a song with no vector is offered no cure"
    assert "/analyse" not in with_one, (
        "the button is offered to a song that has nothing to gain from it"
    )


async def test_a_refused_analysis_is_answered_in_the_panel(
    tmp_path, monkeypatch
):
    """htmx does not swap a response it was given an error status for,
    so a 4xx here would leave the button dead and the reader with
    nothing at all. The reason is carried instead — a missing decoder
    and a damaged file are different problems — and the button comes
    back, because installing what was missing is worth a retry."""

    from pypl2mp3.web import app as web

    _song(tmp_path, "aaaaaaaaaaa")

    def refuse(song):
        raise FeatureError("ffmpeg is not installed")

    monkeypatch.setattr(web, "features_for", refuse)

    async with await _console(tmp_path) as client:
        answer = await client.post(f"/songs/{_key('aaaaaaaaaaa')}/analyse")

    assert answer.status_code == 200, (
        f"htmx will not swap a {answer.status_code}, so nothing is said"
    )
    assert "ffmpeg is not installed" in answer.text, answer.text
    assert "/analyse" in answer.text, "no way to try again"


async def test_a_new_vector_tells_the_page_the_repository_changed(
    tmp_path, monkeypatch
):
    """It reaches further than this panel: the song becomes a point on
    the map and a candidate neighbour for every other song. A refusal
    changed nothing, so it says nothing — the listing and the nav both
    refetch on this event."""

    from pypl2mp3.web import app as web

    _song(tmp_path, "aaaaaaaaaaa")
    monkeypatch.setattr(
        web, "features_for",
        lambda song: (store_features(song, [1.0] * FEATURE_COUNT),
                      [1.0] * FEATURE_COUNT)[1],
    )

    async with await _console(tmp_path) as client:
        done = await client.post(f"/songs/{_key('aaaaaaaaaaa')}/analyse")

        def refuse(song):
            raise FeatureError("decoded to nothing")

        monkeypatch.setattr(web, "features_for", refuse)
        _song(tmp_path, "bbbbbbbbbbb")
        refused = await client.post(f"/songs/{_key('bbbbbbbbbbb')}/analyse")

    assert done.headers.get("HX-Trigger") == "songsChanged", done.headers
    assert "HX-Trigger" not in refused.headers, (
        "a refusal makes the whole page refetch for nothing"
    )


async def test_the_control_carries_the_selection_it_was_opened_under(
    tmp_path, monkeypatch
):
    """What comes back is the panel, and its neighbours may only be
    songs the listing holds. Posting without the filters would answer
    about the whole library — the same missing argument that once made
    a saved song report itself as unanalysed."""

    _song(tmp_path, "aaaaaaaaaaa")

    async with await _console(tmp_path) as client:
        panel = await _panel(
            client, "aaaaaaaaaaa",
            "?playlist=PL0000000000000000000000000000001",
        )

    posted = re.search(r'hx-post="([^"]*?/analyse[^"]*)"', panel)
    assert posted, panel
    assert "playlist=" in posted.group(1), (
        f"the cure answers about a different selection: {posted.group(1)}"
    )


async def test_the_wait_for_a_vector_takes_over_the_panel(tmp_path):
    """A second and a half is long enough to wonder whether the click
    landed. The panel turns over to the bars while the file is decoded,
    the way the wait for Shazam does — the indicator named is the panel
    and not the button, which is what lets the whole face change.
    """

    _song(tmp_path, "aaaaaaaaaaa")

    async with await _console(tmp_path) as client:
        panel = await _panel(client, "aaaaaaaaaaa")
        css = (await client.get("/static/console.css")).text

    empty = panel[panel.index('class="neighbours-none"'):]
    empty = empty[:empty.index("</div>")]
    assert 'class="pulse"' in empty, (
        f"nothing moves while the song is decoded: {empty}"
    )
    assert 'hx-indicator="#neighbours"' in empty, (
        "the button marks itself, so only the button could change"
    )

    # Every rule hides and none reveals: writing a default as hidden and
    # revealing it under a class puts two rules in competition, and the
    # day a third covers both they win together.
    swap = re.search(
        r"#neighbours:not\(\.htmx-request\) \.none-waiting,\n"
        r"#neighbours\.htmx-request \.none-says,\n"
        r"#neighbours\.htmx-request \.analyse-one \{([^}]*)\}",
        css,
    )
    assert swap and "display: none" in swap.group(1), css


async def test_an_empty_panel_says_why_in_the_middle_of_it(tmp_path):
    """One thing to read and one thing to do, with nothing above them to
    line up against — so they sit in the middle of the cell the five
    rows would have filled, the way out under the sentence rather than
    trailing after it."""

    _song(tmp_path, "aaaaaaaaaaa")

    async with await _console(tmp_path) as client:
        panel = await _panel(client, "aaaaaaaaaaa")
        css = (await client.get("/static/console.css")).text

    block = re.search(r"\n\.neighbours-none \{([^}]*)\}", css)
    assert block, css
    rules = block.group(1)
    for declaration in ("flex-direction: column", "align-items: center",
                        "justify-content: center", "height: 100%"):
        assert declaration in rules, f"{declaration} missing from {rules}"

    # The sentence first, the button under it: a column puts them in
    # source order, so the order in the markup is the order on screen.
    empty = panel[panel.index('class="neighbours-none"'):]
    assert empty.index("none-says") < empty.index("analyse-one"), (
        "the way out is offered before the problem is stated"
    )


def test_one_drawing_serves_everything_that_waits_on_audio():
    """Six bars and six phase delays copied into a second template is
    how two of them end up breathing differently."""

    here = pathlib.Path("src/pypl2mp3/web/templates")
    assert (here / "_pulse.html").read_text().count("<rect") >= 4

    for caller in ("_shazam.html", "_neighbours.html"):
        source = (here / caller).read_text()
        assert '{% include "_pulse.html" %}' in source, (
            f"{caller} draws its own, or shows nothing moving"
        )
        assert "<rect" not in source, (
            f"{caller} still carries a copy of the bars"
        )
