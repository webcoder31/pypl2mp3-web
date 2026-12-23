#!/usr/bin/env python3
"""FastAPI application serving the local web interface.

The server binds the loopback interface only. This is a single-user local
tool: it must never become reachable from the network because someone
passed the wrong flag.
"""

import asyncio
import collections
import os
import random
import urllib.parse
import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from pypl2mp3.libs.song import SongModel
from pypl2mp3.libs.waveform import WaveformError, peaks_for
from pypl2mp3.services._song_callbacks import IMPORT_STAGES
from pypl2mp3.services.check_new_songs import check_new_songs
from pypl2mp3.services.list_artists import list_artists
from pypl2mp3.services.list_playlists import list_playlists
from pypl2mp3.services.find_song import (
    SongNotFound,
    find_song_file,
    song_key,
)
from pypl2mp3.services.fix_junks import apply_fix, propose_fix
from pypl2mp3.libs.features import FeatureError, features_for
from pypl2mp3.services.import_playlist import import_playlist
from pypl2mp3.services.junkize_songs import junkize_song
from pypl2mp3.services import song_map
from pypl2mp3.services.similarity import Space, chain
from pypl2mp3.services.list_songs import (
    DEFAULT_MATCH_THRESHOLD,
    in_playlist_order,
    list_songs,
    summarize,
)
from pypl2mp3.web.jobs import JobAlreadyRunning, JobRegistry
from pypl2mp3.web.web_progress import WebProgress

# Arbitrary, memorable, unlikely to collide with a dev server.
DEFAULT_PORT = 8731

# How many songs the bulk analysis decodes at once.
#
# ffmpeg is a subprocess and numpy drops the interpreter lock for the
# transforms, so the threads genuinely overlap. Measured on the real
# library, twelve songs a round: 3.49s a song on one thread, 2.35 on
# two, 1.87 on three, 1.78 on four, 2.23 on six, 2.16 on eight. Four
# physical cores, and the curve says so — past them the threads take
# the work off each other rather than adding any.
#
# Three and four are the same number twice: run head to head, four
# rounds each, alternated so a slow patch could not favour one, the
# medians were 22.5s and 21.4s with ranges that almost entirely
# overlap. Four is kept because it is what the machine has.
#
# `min` because this runs on other people's machines and a smaller one
# should not be oversubscribed. The literal is not cpu_count(): that
# reports eight here, the hyperthreads, and eight measured worse than
# two.
#
# End to end through this route, on sixteen real songs with their
# frames stripped: 52.8s on one thread against 27.9s on four, 3.30s a
# song against 1.75 — 1.89x, which puts a full library nearer twenty
# minutes than forty.
#
# It is not free. The console answers while it runs, which is what the
# worker thread was for, but a list fragment goes from a median of
# 4.1ms to 9.2ms and a worst of 24.5ms to 53.0ms, measured over
# hundreds of requests during the pass. Both are far under anything a
# hand notices; neither is nothing.
ANALYSIS_THREADS = min(4, os.cpu_count() or 4)


def create_app(repository_path: Path) -> FastAPI:
    """Build the application for a given playlist repository.

    Args:
        repository_path: folder where playlists are stored.

    Returns:
        A configured FastAPI application.
    """

    app = FastAPI(title="PYPL2MP3", docs_url=None, redoc_url=None)
    app.state.repository_path = Path(repository_path)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {
            "status": "ok",
            "repository": str(app.state.repository_path),
        }

    package_root = Path(__file__).parent

    class RevalidatingStatics(StaticFiles):
        """Static files the browser must always check before reusing.

        Starlette sends an ETag and a Last-Modified but no Cache-Control,
        which leaves the browser to guess how long a file stays fresh.
        Chrome guesses a tenth of the file's age — so a stylesheet last
        touched ten hours ago is held for an hour without asking, and an
        edit simply does not arrive. That cost a whole round of chasing a
        bug that had already been fixed.

        `no-cache` does not mean "do not store": it means "revalidate
        first". With the ETag already there that is one 304 per load,
        over the loopback interface.
        """

        def file_response(self, *args, **kwargs):
            response = super().file_response(*args, **kwargs)
            response.headers["cache-control"] = "no-cache"

            return response

    app.mount(
        "/static",
        RevalidatingStatics(directory=package_root / "static"),
        name="static",
    )
    templates = Jinja2Templates(directory=str(package_root / "templates"))

    app.state.jobs = JobRegistry()

    # Waveform extractions in flight, by song. Two requests for the same
    # song — a double click, or the player and a reload racing — would
    # otherwise each run ffmpeg and each write the file, and the second
    # write could land on top of the first. They share one task instead.
    # Per app rather than module-level: every app has its own event loop,
    # and a task belongs to the loop that created it.
    app.state.peak_jobs: dict[str, asyncio.Task] = {}

    # What was ticked when Start was pressed, by playlist. The panel
    # draws its rows from the check and narrows them with this, so the
    # list you chose from stays on screen unchanged while the import
    # works through it.
    app.state.import_selection: dict[str, set[str] | None] = {}

    def _count_reasons(failures) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in failures:
            counts[item.reason] = counts.get(item.reason, 0) + 1

        return dict(sorted(counts.items(), key=lambda kv: -kv[1]))

    def _playlist_name(playlist_id: str) -> str:
        """The playlist's display name, without counting its songs.

        One directory listing. list_playlists would do, but it globs
        every playlist's MP3s to count them, and this runs once a second
        while a job polls.
        """

        # [[] and []] match literal brackets in fnmatch.
        for folder in app.state.repository_path.glob(f"*[[]{playlist_id}[]]"):
            return folder.name.replace(f"[{playlist_id}]", "").strip()

        return playlist_id

    def _job_fragment(
        request, job_id, playlist_id, state, result, error, elapsed=None,
        current=None
    ):
        """Render the self-polling fragment consumed by HTMX.

        `polling` is false for every terminal state, so the returned
        fragment carries no `hx-trigger` and the browser stops polling on
        its own — no client-side counter or stop condition needed. "busy"
        (a duplicate click while a job is already running) is *not*
        terminal: the fragment still carries the id the button targets, so
        if it did not keep polling, the swap on the second click would
        replace the live polling element with a dead one and the browser
        would never learn the job finished.
        """

        response = templates.TemplateResponse(
            request,
            "job.html",
            {
                "job_id": job_id,
                "playlist_id": playlist_id,
                "playlist_name": _playlist_name(playlist_id),
                # Two job kinds can target the same playlist. Without the
                # kind in the element id, a check and an import would fight
                # over one DOM node and swap each other away.
                "kind": job_id.partition(":")[0] or "job",
                "state": state,
                "result": result,
                "error": error,
                "elapsed": elapsed,
                "current": current or {},
                # What to say when no song has been announced yet.
                "busy_label": (
                    "Importing" if job_id.startswith("import:")
                    else "Checking"
                ),
                # Rendered verbatim next to the status text. Empty for the
                # first second so a fast job never flashes " 0s".
                "tick": f" {elapsed}s" if elapsed else "",
                "polling": state in ("pending", "running", "busy"),
            },
        )

        # #list and #nav refetch on songsChanged, and until now only a
        # save fired it — so an import wrote its files and the page had
        # no way of knowing. The songs were on disk and the listing kept
        # showing what it had.
        if _wrote_songs(job_id, state, result):
            response.headers["HX-Trigger"] = "songsChanged"

        return response

    def _wrote_songs(job_id: str, state: str, result) -> bool:
        """Whether a job in this state has put songs on disk.

        Checking only reads YouTube, so it never has. An import has,
        unless it finished having found nothing to fetch — which is the
        common case and would otherwise refetch the whole listing for
        nothing.

        A failed or cancelled import carries no report, so what it wrote
        before stopping is unknown: it counts. One wasted refetch beats
        songs sitting on disk that the page denies exist.
        """

        if not job_id.startswith("import:"):
            return False

        if state in ("pending", "running", "busy"):
            return False

        if state == "completed":
            return bool((result or {}).get("imported"))

        return True

    def _shazam_fragment(request, key: str, job):
        """Shazam's answer, or the poll that waits for it."""

        return templates.TemplateResponse(
            request,
            "_shazam.html",
            {
                "key": key,
                "state": job.state.value,
                "result": job.result,
                "error": job.error,
                "tick": (
                    f" {job.elapsed_seconds}s" if job.elapsed_seconds else ""
                ),
                "polling": job.state.value in ("pending", "running"),
            },
        )

    @app.post("/playlists/{playlist_id}/check")
    async def start_check(playlist_id: str, request: Request):
        loop = asyncio.get_running_loop()
        repository_path = app.state.repository_path
        is_htmx = request.headers.get("HX-Request") is not None

        async def work(job) -> dict:
            progress = WebProgress(app.state.jobs, job.job_id, loop)
            # Run in a worker thread: song.py and pytubefix block
            # synchronously, and the event loop must stay responsive.
            report = await asyncio.to_thread(
                check_new_songs,
                repository_path,
                playlist_id,
                progress,
                # The panel lists what it finds for ticking, and a list
                # of eleven-character video ids is not something anyone
                # can choose from.
                True,
            )
            return {
                "total_remote": report.total_remote,
                "already_local": report.already_local,
                "missing": report.missing,
                "unnamed": report.unnamed,
                "refused": report.refused,
            }

        # A new look means a new list; whatever was ticked for the last
        # run has nothing to say about this one.
        app.state.import_selection.pop(playlist_id, None)

        try:
            job = app.state.jobs.start(f"check:{playlist_id}", work)
        except JobAlreadyRunning:
            if is_htmx:
                # HTMX never swaps the DOM on a 4xx, so a bare 409 would
                # look exactly like an inert button. Answer in-band with
                # the pane, which already shows the run in progress.
                return templates.TemplateResponse(
                    request,
                    "_imports.html",
                    _imports_context(request, playlist_id),
                )
            raise HTTPException(
                status_code=409, detail="already checking this playlist"
            )

        if is_htmx:
            # The pane, not a ribbon entry: this is the panel the button
            # opened, and it is where the whole run is watched.
            return templates.TemplateResponse(
                request,
                "_imports.html",
                _imports_context(request, playlist_id),
            )

        return {"job_id": job.job_id}

    @app.post("/playlists/{playlist_id}/import")
    async def start_import(playlist_id: str, request: Request):
        """Import the songs that were ticked, or everything missing.

        Awaited directly on the server's loop, not handed to a worker
        thread: `create_from_youtube` now runs its own blocking steps —
        download, ffmpeg, cover art — through asyncio.to_thread, so the
        coroutine itself cooperates and the loop stays free.
        """

        loop = asyncio.get_running_loop()
        repository_path = app.state.repository_path
        is_htmx = request.headers.get("HX-Request") is not None
        job_id = f"import:{playlist_id}"

        # The ticked rows, straight off the form.
        #
        # An unticked checkbox sends nothing, so "songs" being absent
        # cannot tell "no panel sent a selection" from "every row was
        # unticked" — and reading the second as the first downloaded the
        # whole playlist on a gesture that asked for none of it. The
        # panel always sends `selection`, so that is what decides; the
        # service already keeps None and [] apart.
        form = await request.form()
        only = form.getlist("songs") if "selection" in form else None
        app.state.import_selection[playlist_id] = (
            set(only) if only is not None else None
        )

        async def work(job) -> dict:
            progress = WebProgress(app.state.jobs, job.job_id, loop)
            report = await import_playlist(
                repository_path, playlist_id, progress, only=only
            )
            return {
                "total_remote": report.total_remote,
                "already_local": report.already_local,
                "imported": [
                    {
                        "youtube_id": song.youtube_id,
                        "filename": song.filename,
                        "artist": song.artist,
                        "title": song.title,
                        "score": song.shazam_match_score,
                        # Imported but unmatched: on disk, still needing a
                        # trip through the fix screen.
                        "is_junk": song.is_junk,
                    }
                    for song in report.imported
                ],
                "failed": [
                    {
                        "youtube_id": item.youtube_id,
                        "reason": item.reason,
                        "issue": item.issue,
                    }
                    for item in report.failed
                ],
                # Grouped so the page can say "12 age restricted" instead
                # of listing 22 opaque lines.
                "failed_by_reason": _count_reasons(report.failed),
            }

        try:
            job = app.state.jobs.start(job_id, work)
        except JobAlreadyRunning:
            if is_htmx:
                # HTMX never swaps the DOM on a 4xx, so a bare 409 would
                # look exactly like an inert button. Answer in-band with
                # the pane, which already shows the run in progress.
                return templates.TemplateResponse(
                    request,
                    "_imports.html",
                    _imports_context(request, playlist_id),
                )
            raise HTTPException(
                status_code=409, detail="already importing this playlist"
            )

        if is_htmx:
            # The pane, not a ribbon entry: this is the panel the button
            # opened, and it is where the whole run is watched.
            return templates.TemplateResponse(
                request,
                "_imports.html",
                _imports_context(request, playlist_id),
            )

        return {"job_id": job.job_id}

    @app.post("/features/analyse")
    async def start_analysis():
        """Give every song in the repository a vector.

        One job for the whole library rather than one per playlist: the
        neighbours and the map both span everything, and a half-analysed
        library is exactly what draws a map with holes in it.
        """

        repository_path = app.state.repository_path

        async def work(job) -> dict:
            songs = sorted(Path(repository_path).glob("*/*.mp3"))

            def analyse() -> dict:
                analysed = failed = 0

                # The counting happens here, in the one thread draining
                # the results, so there is nothing for the workers to
                # share and nothing to lock.
                with ThreadPoolExecutor(
                    max_workers=ANALYSIS_THREADS,
                    thread_name_prefix="analyse",
                ) as pool:
                    waiting = [pool.submit(features_for, song)
                               for song in songs]

                    for done in as_completed(waiting):
                        try:
                            done.result()
                            analysed += 1
                        except Exception:
                            # One unreadable file must not cost the
                            # other nine hundred and forty-three.
                            failed += 1

                return {"analysed": analysed, "failed": failed,
                        "total": len(songs)}

            # Off the event loop: ffmpeg and numpy both block, and there
            # is a player to go on answering. The pool lives inside that
            # one thread, which waits on it.
            return await asyncio.to_thread(analyse)

        try:
            job = app.state.jobs.start("features", work)
        except JobAlreadyRunning:
            # Joining the run rather than refusing: two passes over the
            # same files, each rewriting the same tags, is how a library
            # ends up with a half-written MP3 in it.
            job = app.state.jobs.get("features")

        return {"job_id": job.job_id}

    @app.get("/jobs/{job_id}")
    def job_status(job_id: str, request: Request):
        job = app.state.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="unknown job")

        if request.headers.get("HX-Request") is not None:
            # Job ids are minted as f"check:{playlist_id}" by start_check
            # above; recover the playlist id so the fragment's element id
            # matches the one the button's hx-target points at.
            playlist_id = job_id.partition(":")[2] or job_id
            return _job_fragment(
                request,
                job.job_id,
                playlist_id,
                job.state.value,
                job.result,
                job.error,
                job.elapsed_seconds,
                job.current,
            )

        return {
            "state": job.state.value,
            "current": job.current,
            "events": job.events,
            "result": job.result,
            "error": job.error,
        }

    def _label_of(song) -> str:
        """"Artist - Title", or whichever half of it exists."""

        return " - ".join(part for part in (song.artist, song.title) if part)

    def _space(songs):
        """The distances over a selection, for the songs that have a
        vector. Built on demand and not kept: it belongs to a selection,
        and a selection changes with every keystroke in the filter."""

        return Space.build([
            (song.key, song.youtube_id, list(song.features))
            for song in songs if song.features
        ])

    def _selection(
        playlist: str, q: str, junk: int, match: float, artist: str = "",
        order: str = "", start: str = "",
    ):
        """The songs a query selects. Shared by the shell and the fragment.

        The artist filter is applied here rather than pushed into
        list_songs: picking a name off the nav means that name exactly,
        not the fuzzy scoring the search box wants.
        """

        songs = list_songs(
            app.state.repository_path,
            junk_only=bool(junk),
            keywords=q,
            match_threshold=match,
            playlist_identifier=playlist or None,
        )

        if artist:
            wanted = artist.casefold()
            songs = [s for s in songs if s.artist.casefold() == wanted]

        # The listing is the play order, so the order it arrives in is
        # the one that will be heard. Two of the three the toolbar offers
        # are the server's to render: the playlist's own, as YouTube
        # holds it, and the alphabet, which is what `list_songs` already
        # returns. The third, shuffling, is the page's — it needs no
        # round trip and no repository.
        #
        # Here and not in `list_songs`, because the CLI lists by artist
        # and must go on doing so.
        if order == "radio":
            # A walk from each song to its nearest, which makes the row
            # after any song that song's nearest among those still to
            # come — by construction, so nothing decides it when a track
            # ends.
            space = _space(songs)
            keys = [song.key for song in songs]

            # Nothing said where to begin, so the page has just been
            # opened on the radio with nothing playing. Somewhere at
            # random rather than the top of the listing: the top is the
            # same song every time, and since every step after it
            # follows from it, so is the whole walk. The library has
            # nine hundred ways in and used to offer one.
            #
            # Only from the songs the space knows. A key it does not
            # know is ignored and the walk falls back to the top, which
            # is the behaviour this is here to avoid.
            if not start:
                known = [key for key in keys if space.knows(key)]
                if known:
                    start = random.choice(known)

            walk = chain(space, keys, start)
            where = {key: at for at, key in enumerate(walk)}

            return sorted(songs, key=lambda song: where[song.key])

        ranked = in_playlist_order(app.state.repository_path, songs)

        if order == "name":
            # Ranked all the same, and then put back in the order
            # `list_songs` returned: a playlist that dropped a song
            # dropped it whichever way the listing is stacked, so the
            # mark stays. Only going last belongs to the play order.
            where = {song.path: at for at, song in enumerate(songs)}
            ranked.sort(key=lambda song: where[song.path])

        return ranked

    @app.get("/", response_class=HTMLResponse)
    def console(
        request: Request,
        playlist: str = "",
        q: str = "",
        junk: int = 0,
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
        order: str = "",
        start: str = "",
        playing: str = "",
    ) -> HTMLResponse:
        """The whole application, in one page.

        Everything is here: playlists, the listing, the inspector, and a
        player that outlives every interaction. The query lives in the
        URL so reloading restores the view.
        """

        summaries = list_playlists(app.state.repository_path)

        # The unfiltered set, which the artist presets are grouped from.
        # A pass over 900 songs costs 1.4s, so when nothing is filtered —
        # the usual case — the listing reuses this rather than asking
        # again for the same thing.
        everything = _selection(playlist, "", 0, match, order=order,
                                start=start)
        filtered = (
            everything
            if not (q or junk or artist)
            else _selection(playlist, q, junk, match, artist, order,
                            start)
        )

        # Where the walk actually began. In radio order the first row is
        # the start by construction, so nothing has to be handed back
        # out of the selection to find it. Written into the form, so
        # every refetch after this one — a filter keystroke, a save, a
        # playlist change — carries it and gets the same walk instead of
        # drawing a new one and reshuffling the listing under the
        # reader.
        begun = filtered[0].key if (order == "radio" and filtered) else start

        return templates.TemplateResponse(
            request,
            "console.html",
            {
                "summaries": summaries,
                "artists": list_artists(everything),
                "songs": filtered,
                "show_playlist": not playlist,
                "playlist": playlist,
                "query": q,
                "junk_only": bool(junk),
                "artist": artist,
                # Which order the listing arrived in, so a reload
                # lights the icon that is actually true. Never
                # "shuffle": a random order lives in the browser, so a
                # page fetched afresh is not in one whatever was asked.
                # The radio is not like that — the server can walk a
                # selection without being told where to start — so it
                # survives a reload as the other two do. Where it began
                # goes back with it, because that is the half a reload
                # cannot work out for itself.
                "order": order if order in ("name", "radio") else "youtube",
                "start": begun,
                # What was playing when the address was last written.
                # Carried, not acted on: the server does not know
                # whether that song is still in the selection, and the
                # page does — the rows are right in front of it.
                "playing": playing,
                "total_songs": sum(s.total_songs for s in summaries),
                "total_junk": sum(s.junk_songs for s in summaries),
                "repository": str(app.state.repository_path),
                # The pane is included in the shell rather than fetched
                # after it, so a reload during an import shows the import
                # rather than an empty tab that fills in a second later.
                **_imports_context(request, playlist),
            },
        )

    def _merge_items(listed, working, selection) -> list[dict]:
        """The list you chose from, with the work done to it since.

        The rows come from the check, narrowed to what was ticked — not
        from the import. The import cannot name a single song until it
        has fetched the playlist from YouTube again, so taking the rows
        from it meant pressing Start emptied the panel, left it blank for
        as long as that round trip took, and then filled it back in with
        a run already several songs deep. The list was on screen and
        correct the whole time.

        Order comes from the check: it is the order the songs will be
        fetched in, so a row never moves under the pointer. A song the
        import knows and the check does not is appended — after a restart
        there is no check to speak of, and a run with no rows at all
        would be worse than rows in an unexpected order.
        """

        rows = {}
        for item in (listed.items.values() if listed else ()):
            if selection is None or item["item_id"] in selection:
                rows[item["item_id"]] = dict(item)

        for item in (working.items.values() if working else ()):
            known = rows.get(item["item_id"], {})
            merged = {**known, **item}
            # The sweep announces a position, not a name. Whatever the
            # list called the song is what the reader recognises.
            merged["label"] = known.get("label") or item.get("label") or ""
            rows[item["item_id"]] = merged

        return list(rows.values())

    def _imports_context(request, playlist: str) -> dict:
        """What the imports pane shows, and which job it is watching.

        Whichever of the two started last. While an import runs, that is
        the import: the list you chose from is history and the rows that
        matter are the ones being fetched. The moment you ask for a new
        list, it is the check — and that half was missing, so a finished
        import stayed on screen for ever and a second one could never be
        started.
        """

        checking = app.state.jobs.get(f"check:{playlist}") if playlist else None
        running = app.state.jobs.get(f"import:{playlist}") if playlist else None
        both = [job for job in (checking, running) if job is not None]
        job = max(both, key=lambda one: one.started_at) if both else None

        if job is None:
            phase = "idle"
        elif job is running:
            if job.state.value in ("pending", "running"):
                phase = "importing"
            elif job.state.value == "cancelled":
                # Distinct from "done": the songs that did not arrive
                # are not missing because they failed, and reporting
                # "4 imported" for a run of twelve you stopped yourself
                # says nothing about the eight.
                phase = "stopped"
            else:
                phase = "done"
        else:
            phase = (
                "checking"
                if job.state.value in ("pending", "running")
                else "choosing"
            )

        # The check produced the list and its names; the import is
        # working through it and knows only the songs it has reached.
        # Neither alone is the pane: showing the import's items would
        # drop every song not yet started and label the one in flight
        # "1/4", and showing the check's would never move.
        # The check always supplies the names; the import supplies the
        # rows only when it is the run being shown.
        items = _merge_items(
            checking,
            running if job is running else None,
            app.state.import_selection.get(playlist) if job is running else None,
        )
        states = [item.get("state") for item in items]

        # A row with no name shows "unnamed", and a whole column of
        # them reads as a playlist of untitled videos. Usually it is
        # YouTube declining to describe any of them, which is a fact
        # about this moment rather than about the songs, and the pane
        # has to be able to say which of the two it is.
        found = checking.result if checking is not None else None
        found = found if isinstance(found, dict) else {}
        unnamed = found.get("unnamed", 0)
        names_missing = bool(
            unnamed and unnamed == len(found.get("missing", []))
        )

        # A row that finished is a file now, and clicking it opens that
        # file rather than whichever copy of the video the repository
        # lists first. Only the finished ones: nothing has reached the
        # disk for the others, so there is nothing to name.
        for item in items:
            if item.get("state") == "done" and playlist:
                item["key"] = song_key(playlist, item["item_id"])

        return {
            "playlist_id": playlist,
            "playlist_name": _playlist_name(playlist) if playlist else "",
            "phase": phase,
            # What the pane shows when nothing is in flight: every
            # playlist there is, not the one the nav happens to be
            # filtering by. Deciding what to fetch means comparing them,
            # and the tab used to answer that question with a sentence
            # telling you to go and press a button somewhere else.
            "summaries": (
                list_playlists(app.state.repository_path)
                if phase == "idle" else []
            ),
            "items": items,
            "names_missing": names_missing,
            # Every one of them refused, rather than a mix with a
            # video or two that is merely private: only then is the
            # client itself the thing to go and look at.
            "names_refused": (
                names_missing and found.get("refused", 0) == unnamed
            ),
            "done_count": states.count("done"),
            "failed_count": states.count("failed"),
            # Empty for the first second, so a fast check never flashes
            # " 0s" before it has said anything.
            "tick": (
                f" {job.elapsed_seconds}s"
                if job and job.elapsed_seconds
                else ""
            ),
            "stages": IMPORT_STAGES,
            "polling": phase in ("checking", "importing"),
            # Read by the tab strip, which sits outside this fragment and
            # so cannot be rendered by it. A count rather than a dot: how
            # far along a twelve-song import is, is the thing you switched
            # away from the pane not to have to watch.
            #
            # Checking counts too, and it is the slower half — one YouTube
            # request per new song. It has no total to count towards until
            # it finishes, so it reports what it has found so far and says
            # it is not done by trailing off.
            "badge": (
                f"{states.count('done')}/{len(items)}"
                if phase == "importing"
                else f"{len(items) or ''}…" if phase == "checking"
                else ""
            ),
        }

    # How long to wait for a cancel to land before answering anyway. The
    # song in flight is downloading inside a worker thread, and a thread
    # cannot be interrupted from outside: the cancel arrives when that
    # step finishes. Usually instant, occasionally the rest of a track.
    STOP_GRACE = 2.0

    @app.post("/playlists/{playlist_id}/import/stop")
    async def stop_import(playlist_id: str, request: Request):
        """Stop a running import.

        What has already arrived stays: songs are written one at a time,
        and the ones on disk are as good as any other.

        Cancelling only asks — the task learns of it at its next await —
        so this waits for the answer before rendering. Without that, the
        click returned a pane that still said "Importing", and only the
        poll a second later showed the run had stopped.
        """

        job = app.state.jobs.get(f"import:{playlist_id}")
        app.state.jobs.cancel(f"import:{playlist_id}")

        if job is not None and job.task is not None:
            # wait(), not await task: awaiting a cancelled task raises the
            # cancellation into *this* handler, and swallowing that would
            # also swallow a genuine cancel of the request itself.
            await asyncio.wait({job.task}, timeout=STOP_GRACE)

        if request.headers.get("HX-Request") is not None:
            return templates.TemplateResponse(
                request,
                "_imports.html",
                _imports_context(request, playlist_id),
            )

        return RedirectResponse(url="/", status_code=303)

    @app.get("/fragments/imports", response_class=HTMLResponse)
    def imports_fragment(
        request: Request, playlist: str = ""
    ) -> HTMLResponse:
        """The imports pane: what there is to fetch, and how it is going."""

        return templates.TemplateResponse(
            request, "_imports.html", _imports_context(request, playlist)
        )

    @app.get("/fragments/nav", response_class=HTMLResponse)
    def nav_fragment(
        request: Request,
        playlist: str = "",
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
    ) -> HTMLResponse:
        """Playlists and artist presets, for the selected scope.

        Refetched when the playlist changes: the presets cover that
        playlist, so leaving the old ones on screen would offer artists
        the listing can no longer show.
        """

        summaries = list_playlists(app.state.repository_path)

        return templates.TemplateResponse(
            request,
            "_nav.html",
            {
                "summaries": summaries,
                "artists": list_artists(_selection(playlist, "", 0, match)),
                "playlist": playlist,
                "artist": artist,
                "total_songs": sum(s.total_songs for s in summaries),
            },
        )

    @app.get("/fragments/list", response_class=HTMLResponse)
    def list_fragment(
        request: Request,
        playlist: str = "",
        q: str = "",
        junk: int = 0,
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
        order: str = "",
        start: str = "",
    ) -> HTMLResponse:
        """The listing on its own, for the console to swap in."""

        songs = _selection(playlist, q, junk, match, artist, order, start)

        return templates.TemplateResponse(
            request,
            "_list.html",
            {
                "songs": songs,
                # Only with the radio, and only then: it is 48 KB over
                # this library, which is nothing once but not nothing on
                # every keystroke in the filter box.
                "radio_map": (
                    json.dumps(_space(songs).table(), separators=(",", ":"))
                    if order == "radio" else ""
                ),
                # Repeating one playlist's name down 874 rows teaches
                # nothing. It earns its place only when the selection
                # spans more than one.
                "show_playlist": not playlist,
            },
        )

    def _current_playlist(request) -> str:
        """The playlist the browser is looking at, if any.

        Routes that answer with one row rather than a whole listing need
        it to render that row like its neighbours. htmx sends the page's
        address in HX-Current-URL; there is nowhere else to read it from.
        """

        current = request.headers.get("HX-Current-URL", "")

        return parse_qs(urlparse(current).query).get("playlist", [""])[0]

    def _summary_or_404(key: str):
        try:
            return summarize(SongModel(
                find_song_file(app.state.repository_path, key)
            ))
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

    @app.get("/fragments/inspector/{key}", response_class=HTMLResponse)
    def inspector_fragment(
        key: str,
        request: Request,
        playlist: str = "",
        q: str = "",
        junk: int = 0,
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
        order: str = "",
        start: str = "",
    ) -> HTMLResponse:
        """One song's details, the form that changes them, and its five
        nearest — all three sharing one cell, so the panel is the same
        height whichever is showing.

        It carries the filters for the neighbours' sake: they may only
        offer what the listing holds.
        """

        return templates.TemplateResponse(
            request,
            "_inspector.html",
            {
                "song": _summary_or_404(key),
                "filters": _filter_query(playlist, q, junk, artist, match,
                                         order, start),
                **_neighbours_of(key, playlist, q, junk, match, artist,
                                 order, start),
            },
        )

    # The layout costs two seconds over 944 songs, so it is kept —
    # keyed on exactly the songs it was computed for, which is what
    # makes a stale one impossible rather than unlikely. Two entries:
    # the whole library, and whatever is being looked at beside it.
    app.state.map_cache = {}

    @app.get("/map/points")
    async def map_points(
        playlist: str = "",
        q: str = "",
        junk: int = 0,
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
    ):
        """Where every song in the selection sits, and what colours it.

        Position comes from the sound and colour from the genre, which
        is two independent sources on purpose: if the colours clump, the
        vector caught something real; if they are peppered at random, it
        did not. The map checks itself.
        """

        songs = _selection(playlist, q, junk, match, artist)
        signature = tuple(song.key for song in songs)

        places = app.state.map_cache.get(signature)
        if places is None:
            space = _space(songs)
            # In a worker thread: numpy blocks, and the event loop has a
            # player to go on answering.
            places = await asyncio.to_thread(
                song_map.layout, space, [song.key for song in songs]
            )
            if len(app.state.map_cache) > 2:
                app.state.map_cache.clear()
            app.state.map_cache[signature] = places

        # The genres worth a colour of their own. Forty-nine distinct
        # ones would not be a legend, it would be a second problem.
        counted = collections.Counter(
            song.genre for song in songs if song.genre
        )
        lit = [name for name, _ in counted.most_common(12)]
        shade = {name: at for at, name in enumerate(lit)}

        return {
            "genres": lit,
            "points": [
                {
                    "key": song.key,
                    "id": song.youtube_id,
                    "label": _label_of(song),
                    "genre": song.genre,
                    # -1 for the thirty-seven that share a grey, and for
                    # the hundred and twenty-four with no genre at all.
                    "shade": shade.get(song.genre, -1),
                    "at": [round(value, 4) for value in places[song.key]],
                    "known": bool(song.features),
                }
                for song in songs
            ],
        }

    def _filter_query(playlist, q, junk, artist, match, order, start) -> str:
        """The current selection, as a query string.

        It rides on the save form's action rather than in its body. The
        filter form has an `artist` field and so does the inspector's,
        and `hx-include` would post both under one name — the save would
        then write the artist you were filtering by onto the song.
        """

        said = {
            "playlist": playlist, "q": q, "artist": artist,
            "order": order, "start": start,
        }
        parts = [(name, value) for name, value in said.items() if value]
        if junk:
            parts.append(("junk", "1"))
        if match != DEFAULT_MATCH_THRESHOLD:
            parts.append(("match", str(match)))

        return ("?" + urllib.parse.urlencode(parts)) if parts else ""

    def _neighbours_of(key: str, playlist, q, junk, match, artist,
                       order, start) -> dict:
        """The five songs nearest one, inside the current selection.

        It takes the filters because the radio may only offer what it
        could actually play, and what it could play is what the listing
        holds. In "All songs" that is the whole library; filtered to one
        playlist, it stays inside it.

        Returns the panel's whole context, because the inspector renders
        the panel inside itself: one request a song rather than two, and
        the two can no longer disagree about which song is being shown.
        """

        songs = _selection(playlist, q, junk, match, artist, order, start)
        space = _space(songs)
        by_key = {song.key: song for song in songs}

        # Only what is still ahead: offering the song just played would
        # be offering to go backwards, which the player already has a
        # button for.
        every = [song.key for song in songs]
        after = every
        if key in every:
            after = every[every.index(key) + 1:]

        found = space.neighbours(key, count=5, among=set(after))

        # Unless there is nothing ahead. The last song of any listing has
        # nothing after it — and so did any song that a save had just
        # renamed to the end of the alphabet — which left the panel empty
        # for no reason the reader could see. Behind is better than
        # nothing: you can still line up a song you passed.
        if not found:
            found = space.neighbours(key, count=5)

        return {
                "key": key,
                "analysed": space.knows(key),
                "neighbours": [
                    {
                        "key": near.key,
                        "youtube_id": by_key[near.key].youtube_id,
                        "label": _label_of(by_key[near.key]),
                        "percentile": round(near.percentile),
                        # Five marks rather than a number nobody can
                        # read. The scale is the space's own, because it
                        # has to mean the same thing over eleven songs
                        # and over nine hundred.
                        "dots": space.closeness(near.distance),
                        "facet": near.facet,
                        # The walk puts the nearest next, so in radio
                        # order the first of these IS the row after this
                        # one. Said by comparing the two rather than
                        # assumed, because a song lined up by hand can
                        # have taken that place.
                        "is_next": bool(after) and near.key == after[0],
                    }
                    for near in found
                ],
        }

    @app.get("/fragments/workbench/{key}", response_class=HTMLResponse)
    def workbench_fragment(
        key: str, request: Request
    ) -> HTMLResponse:
        """The same song, laid out for judging a run of them.

        A separate template rather than a flag on the inspector: this one
        asks Shazam on sight, which the inspector deliberately does not.
        """

        return templates.TemplateResponse(
            request,
            "_workbench.html",
            {"song": _summary_or_404(key)},
        )

    @app.get("/fragments/shazam/{key}", response_class=HTMLResponse)
    def shazam_fragment(key: str, request: Request):
        """Where a running identification has got to.

        Nothing while it is still running, and that is the point. The
        block polls once a second and the waiting markup is the same
        every time, so answering with it made htmx tear the element down
        and build it again — which restarts the bars' animation on every
        tick and reads as a flicker. A 204 tells htmx to swap nothing,
        the element is left alone, and the bars run.
        """

        job = app.state.jobs.get(f"shazam:{key}")
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")

        if job.state.value in ("pending", "running"):
            return Response(status_code=204)

        return _shazam_fragment(request, key, job)


    @app.post("/songs/{key}/shazam")
    async def shazam_song(key: str, request: Request):
        """Ask Shazam what this is. Writes nothing.

        A job rather than a held-open request: identification takes
        seconds, and SongModel waits 15s between calls.
        """

        loop = asyncio.get_running_loop()
        repository_path = app.state.repository_path
        job_id = f"shazam:{key}"

        async def work(job) -> dict:
            progress = WebProgress(app.state.jobs, job.job_id, loop)
            proposal = await propose_fix(repository_path, key, progress)
            return {
                "matched": proposal.matched,
                "artist": proposal.shazam_artist,
                "title": proposal.shazam_title,
                "cover_art_url": proposal.shazam_cover_art_url,
                "score": proposal.shazam_match_score,
                "release": proposal.release,
                "recording": proposal.recording,
            }

        try:
            job = app.state.jobs.start(job_id, work)
        except JobAlreadyRunning:
            job = app.state.jobs.get(job_id)

        if request.headers.get("HX-Request") is not None:
            return _shazam_fragment(request, key, job)

        return {"job_id": job.job_id}

    @app.post("/songs/{key}/shazam/cancel")
    async def cancel_shazam(key: str):
        """Drop an identification nobody is going to read.

        The model waits fifteen seconds between calls, and that wait is
        the whole cost of skipping: six cards stepped past leave six jobs
        taking the throttle in turn, and the song you actually stopped on
        queues behind every one of them — a minute and a half before it
        is even asked. The card is gone; so is the reason for the job.

        Cancelling reaches it inside `asyncio.sleep`, so the place it was
        holding is free at once. Silent about an id it does not know: the
        caller is saying "not wanted", and a job that never started or
        has already finished is not wanted either.
        """

        return {"cancelled": app.state.jobs.cancel(f"shazam:{key}")}

    @app.post("/songs/{key}/fix")
    async def submit_fix(
        key: str,
        request: Request,
        playlist: str = "",
        q: str = "",
        junk: int = 0,
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
        order: str = "",
        start: str = "",
    ):
        """Write the metadata the user settled on.

        The selection rides in on the query string, because what comes
        back is the whole panel — neighbours included — and those may
        only offer what the listing holds. Without it the panel returned
        with no neighbours at all, which it reported as "this song has
        not been analysed yet": a sentence about the file, for what was
        really a missing argument.
        """

        form = await request.form()

        try:
            result = await apply_fix(
                app.state.repository_path,
                key,
                artist=str(form.get("artist", "")).strip(),
                title=str(form.get("title", "")).strip(),
                cover_art_url=str(form.get("cover_art_url", "")).strip(),
            )
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

        # The file was renamed, but it keeps its YouTube id, so the finder
        # locates it again under its new name.
        song = summarize(SongModel(
            find_song_file(app.state.repository_path, key)
        ))

        if request.headers.get("HX-Request") is not None:
            # HX-Trigger rather than an out-of-band row swap: fixing a junk
            # song makes it not junk, so in a junk-filtered listing the row
            # must *leave*, not update. Only the server knows whether the
            # song still belongs to the current selection, so the console
            # refetches the listing and finds out.
            response = templates.TemplateResponse(
                request,
                "_inspector.html",
                {
                    "song": song,
                    "saved": True,
                    "filters": _filter_query(playlist, q, junk, artist,
                                             match, order, start),
                    **_neighbours_of(song.key, playlist, q, junk, match,
                                     artist, order, start),
                },
            )
            response.headers["HX-Trigger"] = "songsChanged"
            return response

        # A plain form POST navigates to whatever comes back, so returning
        # JSON left the browser showing raw data. Send it back to the list
        # it came from. 303 so a reload does not re-submit the form.
        return RedirectResponse(url="/?junk=1", status_code=303)

    @app.post("/songs/{key}/analyse")
    async def analyse_one_song(
        key: str,
        request: Request,
        playlist: str = "",
        q: str = "",
        junk: int = 0,
        artist: str = "",
        match: float = DEFAULT_MATCH_THRESHOLD,
        order: str = "",
        start: str = "",
    ):
        """Give one song the vector the rest of the library already has.

        A song dropped into a playlist by hand rather than imported has
        none, and the panel could only say so: the one cure on offer was
        a pass over the whole library for the sake of a single file.

        The selection rides in for the same reason it does on a save —
        what comes back is the panel, and the neighbours it may offer
        are only the songs the listing holds.
        """

        try:
            path = find_song_file(app.state.repository_path, key)
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

        # Off the event loop: ffmpeg and numpy both block, and a song of
        # ordinary length costs a second or two. There is a player to go
        # on answering meanwhile.
        failure = None
        try:
            await asyncio.to_thread(features_for, path)
        except FeatureError as error:
            # Said in the panel rather than returned as a 4xx: htmx does
            # not swap a failed response, so an error status would leave
            # the button dead and the reader with nothing at all.
            failure = str(error)

        context = {
            "song": _summary_or_404(key),
            "filters": _filter_query(playlist, q, junk, artist, match,
                                     order, start),
            **_neighbours_of(key, playlist, q, junk, match, artist,
                             order, start),
        }
        if failure is not None:
            context["analysis_error"] = failure

        response = templates.TemplateResponse(
            request, "_inspector.html", context
        )
        if failure is None:
            # A vector reaches further than this panel: the song joins
            # the map, and becomes a candidate neighbour for every other
            # song in the selection.
            response.headers["HX-Trigger"] = "songsChanged"
        return response

    @app.get("/songs/{key}/cover")
    def song_cover(key: str) -> Response:
        """Serve the embedded cover art, if the file carries one."""

        try:
            song = SongModel(
                find_song_file(app.state.repository_path, key)
            )
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

        pictures = song.mp3.tags.getall("APIC") if song.mp3.tags else []
        if not pictures:
            raise HTTPException(status_code=404, detail="no cover art")

        return Response(
            content=pictures[0].data,
            media_type=pictures[0].mime or "image/jpeg",
        )

    @app.get("/songs/{key}/audio")
    def song_audio(key: str) -> FileResponse:
        """Stream one song's MP3.

        FileResponse handles Range requests, which is what lets the
        browser's audio element seek without downloading the whole file
        first.
        """

        try:
            song_file = find_song_file(app.state.repository_path, key)
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

        return FileResponse(
            song_file, media_type="audio/mpeg", filename=song_file.name
        )

    @app.get("/songs/{key}/peaks")
    async def song_peaks(key: str) -> Response:
        """Serve one song's waveform, as one loudness per bar.

        Values run 0 to 1 rather than the 0 to 255 stored in the file:
        the endpoint should be readable on its own, and 400 short decimals
        cost under 3 KB over a loopback interface.

        Decoding blocks for about half a second the first time, so it goes
        to a thread. Every later request reads the tag and returns at once.
        """

        try:
            song_file = find_song_file(app.state.repository_path, key)
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

        jobs = app.state.peak_jobs
        task = jobs.get(key)
        if task is None:
            task = asyncio.create_task(asyncio.to_thread(peaks_for, song_file))
            jobs[key] = task
            task.add_done_callback(lambda _: jobs.pop(key, None))

        try:
            # Shielded so that a listener skipping to the next song — which
            # cancels this request — does not also kill a decode that other
            # listeners, or the next request for this song, are waiting on.
            peaks = await asyncio.shield(task)
        except WaveformError as error:
            # No waveform is not a broken page: the player falls back to
            # the plain bar, which seeks exactly as well.
            raise HTTPException(status_code=404, detail=str(error))

        return JSONResponse([round(value / 255, 3) for value in peaks])

    @app.post("/songs/{key}/junkize")
    def junkize(key: str, request: Request):
        """Clear one song's metadata and mark it as junk.

        Destructive and not undoable, so the button carries an hx-confirm.
        The route returns the song's row re-rendered from its new state,
        which replaces itself in place — the listing shows the outcome
        without a reload.
        """

        try:
            result = junkize_song(app.state.repository_path, key)
        except SongNotFound:
            raise HTTPException(status_code=404, detail="unknown song")

        song = summarize(SongModel(result.path))

        if request.headers.get("HX-Request") is not None:
            return templates.TemplateResponse(
                request,
                "_song_row.html",
                {
                    "song": song,
                    "junkized": True,
                    # The replaced row has to match its neighbours, and
                    # only the page knows whether a playlist is
                    # selected. HX-Current-URL is where htmx puts it.
                    "show_playlist": not _current_playlist(request),
                },
            )

        return {
            "youtube_id": result.youtube_id,
            "previous_filename": result.previous_filename,
            "filename": result.filename,
        }

    return app


def serve(repository_path: Path, port: int = DEFAULT_PORT) -> None:
    """Run the server until interrupted.

    Binds 127.0.0.1 unconditionally — the host is deliberately not a
    parameter.
    """

    uvicorn.run(
        create_app(repository_path),
        host="127.0.0.1",
        port=port,
        log_level="warning",
    )
