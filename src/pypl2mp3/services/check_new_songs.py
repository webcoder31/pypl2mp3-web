#!/usr/bin/env python3
"""Compare a local playlist against its YouTube source.

This is the one operation whose duration is genuinely unpredictable: it
depends entirely on the link quality at the time of the call. That is why
it never runs on the synchronous path of a page render — it runs as a job,
and its result is cached and timestamped by the caller.
"""

from dataclasses import dataclass
from pathlib import Path

from pytubefix import Playlist, YouTube

from pypl2mp3.libs.repository import get_repository_playlist
from pypl2mp3.libs.utils import get_song_id_from_filename, get_song_id_from_url
from pypl2mp3.ports.progress import ProgressPort
from pypl2mp3.services.playlist_order import write_order
from pypl2mp3.services._youtube_refusals import is_bot_detection

STAGE = "check_new_songs"


@dataclass(frozen=True)
class NewSongsReport:
    """What the remote playlist has that the local folder does not."""

    playlist_id: str
    total_remote: int
    already_local: int
    missing: list[str]
    # Of the missing songs the caller asked to have named, how
    # many came back without one, and how many of those were
    # YouTube declining rather than the video being off limits.
    # Zero when no names were asked for: nothing was attempted,
    # so nothing failed.
    unnamed: int = 0
    refused: int = 0


def check_new_songs(
    repository_path: Path,
    playlist_id: str,
    progress: ProgressPort,
    with_labels: bool = False,
) -> NewSongsReport:
    """List the videos present remotely but missing locally.

    Args:
        repository_path: folder where playlists are stored.
        playlist_id: id, URL or index of the playlist.
        progress: receives the stage, and each missing song if asked.
        with_labels: also announce every missing song by name, one
            `item_listed` at a time. Off by default, and it has to be:
            a name costs one YouTube request per song, so a check of
            thirty new songs goes from one request to thirty-one. A
            caller that only counts them should not pay that.

    Raises:
        Exception: whatever pytubefix raises if the playlist cannot be
            reached. Never swallowed — reporting "nothing new" after a
            network failure would be a lie.
    """

    progress.stage_started(STAGE, "Checking for new songs:")

    selected = get_repository_playlist(
        Path(repository_path), playlist_id, must_exist=False
    )

    # pytubefix fetches lazily; every attribute read below can raise.
    playlist = Playlist(selected.url)
    remote_ids = [
        song_id
        for song_id in map(get_song_id_from_url, playlist.video_urls)
        if song_id is not None
    ]

    playlist_folder = Path(repository_path) / (
        f"{playlist.owner} - {playlist.title} [{selected.id}]"
    )
    local_ids = {
        song_id
        for song_id in map(
            get_song_id_from_filename,
            playlist_folder.glob("*.mp3"),
        )
        if song_id is not None
    }

    missing = [song_id for song_id in remote_ids if song_id not in local_ids]

    # The order comes free with the answer: this is the one moment the
    # whole remote playlist is in hand, in its own order, and it cost a
    # single request. Recorded beside the songs so the listing can be
    # read the way the playlist is.
    if playlist_folder.is_dir():
        write_order(playlist_folder, selected.id, remote_ids)

    unnamed = 0
    refused = 0

    if with_labels:
        for done, song_id in enumerate(missing, 1):
            name, error = _name_of(song_id)
            if error is not None:
                unnamed += 1
                if is_bot_detection(error):
                    refused += 1

            # Announced one at a time rather than in a batch at the end:
            # each name is a network round trip, and a panel that fills
            # in as they arrive beats one that shows nothing for a minute.
            progress.item_listed(song_id, name)
            progress.stage_progress(STAGE, done * 100.0 / len(missing))

    progress.stage_progress(STAGE, 100.0)
    progress.stage_done(STAGE)

    return NewSongsReport(
        playlist_id=selected.id,
        total_remote=len(remote_ids),
        already_local=len(remote_ids) - len(missing),
        missing=missing,
        unnamed=unnamed,
        refused=refused,
    )


def _name_of(youtube_id: str) -> tuple[str, BaseException | None]:
    """A video's "author - title", and what stopped it if nothing came.

    Empty rather than the id: the caller shows the id anyway, and a name
    that is secretly an id reads as a song called "dQw4w9WgXcQ" rather
    than as a song nobody could name.

    Empty rather than raising, either. YouTube refuses these often enough
    — bot detection, age restriction, a deleted video — that treating a
    refusal as fatal would make the panel unusable on exactly the
    playlists that need it most. The list is what the check is for, and
    the list stands whatever the names do: it comes off the playlist
    page, which needs no player to read.

    The refusal comes back beside the empty name, though. One video
    nobody titled and a playlist YouTube declined to describe at all
    read the same on the page — a column of "unnamed" — and they are
    not the same thing to do something about.
    """

    try:
        video = YouTube(f"https://youtube.com/watch?v={youtube_id}")

        return f"{video.author} - {video.title}", None
    except Exception as error:
        return "", error
