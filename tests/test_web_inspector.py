"""The inspector: fixing a song without leaving the page."""

import re
from pathlib import Path

import httpx
from mutagen.id3 import ID3, TXXX

from pypl2mp3.services.find_song import song_key_in_folder
from pypl2mp3.web.app import create_app

PLAYLIST = "Owner - Alpha [PL0000000000000000000000000000001]"
HX = {"HX-Request": "true"}

_MP3_FRAME = b"\xff\xfb\x90\xc0" + b"\x00" * 413


def _make_song(repo: Path, artist, title, vid, junk=False):
    folder = repo / PLAYLIST
    folder.mkdir(parents=True, exist_ok=True)
    suffix = " (JUNK)" if junk else ""
    path = folder / f"{artist} - {title} [{vid}]{suffix}.mp3"
    path.write_bytes(_MP3_FRAME * 8)

    frames = ID3()
    frames.add(TXXX(encoding=3, desc="YouTube ID", text=vid))
    frames.save(path)

    return path



def _key(vid, playlist=PLAYLIST):
    """The address the web uses for one song.

    Not the video: a video held by two playlists is two files, and the
    routes name the file. `song_key` is the one definition of the pair.
    """

    return song_key_in_folder(playlist, vid)

def _client(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def test_the_inspector_carries_the_song_and_its_form(tmp_path):
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        body = (await client.get(f"/fragments/inspector/{_key('aaaaaaaaaaa')}")).text

    assert f"/songs/{_key('aaaaaaaaaaa')}/cover" in body, "no cover art"
    assert 'name="artist"' in body
    assert 'name="title"' in body
    assert 'name="cover_art_url"' in body
    assert 'data-song-id="aaaaaaaaaaa"' in body, (
        "console.js needs this to know which song is on show"
    )


async def test_the_inspector_is_a_fragment_and_holds_no_player(tmp_path):
    """It is swapped into #inspector; a second <audio> would fight the bar."""

    _make_song(tmp_path, "ARTIST", "Song", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        body = (await client.get(f"/fragments/inspector/{_key('aaaaaaaaaaa')}")).text

    assert "<audio" not in body, "the inspector brought its own player back"
    for tag in ("<html", "<body", "<head"):
        assert tag not in body, tag


async def test_the_inspector_does_not_call_shazam_on_load(tmp_path, monkeypatch):
    """Shazam costs seconds and waits fifteen more between calls."""

    called = []

    async def spy(self, **kwargs):
        called.append(self)

    monkeypatch.setattr("pypl2mp3.libs.song.SongModel.shazam_song", spy)
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        assert (
            await client.get(f"/fragments/inspector/{_key('aaaaaaaaaaa')}")
        ).status_code == 200

    assert called == [], "opening the panel must not identify the song"


async def test_an_unknown_song_has_no_inspector(tmp_path):
    _make_song(tmp_path, "ARTIST", "Song", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        assert (
            await client.get(f"/fragments/inspector/{_key('zzzzzzzzzzz')}")
        ).status_code == 404


async def test_saving_tells_the_listing_to_refetch(tmp_path):
    """A fixed junk song must leave a junk-filtered view, not sit in it
    looking repaired. Only the server knows whether it still belongs, so
    the console is told to ask again."""

    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        response = await client.post(
            f"/songs/{_key('aaaaaaaaaaa')}/fix",
            headers=HX,
            data={"artist": "THE PHARCYDE", "title": "Passin Me By"},
        )

    assert response.status_code == 200
    assert response.headers.get("HX-Trigger") == "songsChanged"


async def test_saving_returns_the_updated_panel_not_a_row(tmp_path):
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        body = (
            await client.post(
                f"/songs/{_key('aaaaaaaaaaa')}/fix",
                headers=HX,
                data={"artist": "THE PHARCYDE", "title": "Passin Me By"},
            )
        ).text

    assert 'value="THE PHARCYDE"' in body, "the panel shows the old artist"
    assert 'name="title"' in body, "this is not the inspector"
    assert "⚠" not in body, "the song is still flagged as junk"


async def test_the_listing_refetches_on_that_signal(tmp_path):
    """The signal is useless if nothing listens for it."""

    _make_song(tmp_path, "ARTIST", "Song", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        body = (await client.get("/")).text

    listing = re.search(r"<main[^>]*id=\"list\"[^>]*>", body, re.DOTALL)
    assert listing, "no listing element"
    assert 'hx-trigger="songsChanged from:body"' in listing.group(0)
    assert 'hx-get="/fragments/list"' in listing.group(0)
    assert 'hx-include="#filters"' in listing.group(0), (
        "refetching without the filters would drop the current selection"
    )


async def test_the_search_box_filters_as_you_type(tmp_path):
    _make_song(tmp_path, "ARTIST", "Song", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        body = (await client.get("/")).text

    form = re.search(r"<form[^>]*id=\"filters\"[^>]*>", body, re.DOTALL)
    assert form, "no filter form"
    trigger = re.search(r'hx-trigger="([^"]+)"', form.group(0)).group(1)

    assert "keyup" in trigger, "filtering still needs a click on a button"
    assert "changed" in trigger, (
        "without `changed`, arrow keys and modifiers refetch an "
        "unchanged query"
    )
    assert "delay:" in trigger, "a request per keystroke on 900 songs"
    assert "submit" in trigger, "pressing enter must not be a dead end"


async def test_shazam_answers_in_the_panel_rather_than_as_json(
    tmp_path, monkeypatch
):
    """The user's words: "je ne vois pas à quoi sert le JSON affiché"."""

    async def fake(self, shazam_match_threshold=50, **kwargs):
        self.shazam_artist = "THE PHARCYDE"
        self.shazam_title = "Passin Me By"
        self.shazam_cover_art_url = "http://example.invalid/art.jpg"
        self.shazam_match_score = 88.0

    monkeypatch.setattr("pypl2mp3.libs.song.SongModel.shazam_song", fake)
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        started = await client.post(f"/songs/{_key('aaaaaaaaaaa')}/shazam", headers=HX)

        assert started.status_code == 200
        assert "job_id" not in started.text, "raw JSON is back"
        assert 'id="shazam"' in started.text

        # Poll until the job settles, the way the fragment does.
        for _ in range(60):
            body = (
                await client.get(f"/fragments/shazam/{_key('aaaaaaaaaaa')}", headers=HX)
            ).text
            if "Listening" not in body:
                break

    assert "88% match" in body, body
    assert "THE PHARCYDE - Passin Me By" in body


async def test_the_proposal_fills_the_form_instead_of_writing_the_tags(
    tmp_path, monkeypatch
):
    """Shazam is confident about remixes it has never heard."""

    async def fake(self, shazam_match_threshold=50, **kwargs):
        self.shazam_artist = "THE PHARCYDE"
        self.shazam_title = "Passin Me By"
        self.shazam_cover_art_url = ""
        self.shazam_match_score = 88.0

    monkeypatch.setattr("pypl2mp3.libs.song.SongModel.shazam_song", fake)
    path = _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        await client.post(f"/songs/{_key('aaaaaaaaaaa')}/shazam", headers=HX)
        for _ in range(60):
            body = (
                await client.get(f"/fragments/shazam/{_key('aaaaaaaaaaa')}", headers=HX)
            ).text
            if "Listening" not in body:
                break

    assert 'data-shazam-artist="THE PHARCYDE"' in body, (
        "the proposal must reach the form, not be applied behind the user"
    )
    assert path.exists(), "identifying a song must not rename its file"
    assert ID3(path).getall("TPE1") == [], "identifying wrote the tags"


async def test_polling_stops_once_shazam_has_answered(
    tmp_path, monkeypatch
):
    """A terminal fragment carries no hx-trigger, so the browser stops."""

    async def fake(self, shazam_match_threshold=50, **kwargs):
        self.shazam_artist = "A"
        self.shazam_title = "B"
        self.shazam_cover_art_url = ""
        self.shazam_match_score = 90.0

    monkeypatch.setattr("pypl2mp3.libs.song.SongModel.shazam_song", fake)
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        await client.post(f"/songs/{_key('aaaaaaaaaaa')}/shazam", headers=HX)
        for _ in range(60):
            body = (
                await client.get(f"/fragments/shazam/{_key('aaaaaaaaaaa')}", headers=HX)
            ).text
            if "Listening" not in body:
                break

    assert "hx-trigger" not in body, "the browser keeps polling forever"


async def test_shazam_without_a_job_is_a_404_not_an_empty_panel(tmp_path):
    _make_song(tmp_path, "ARTIST", "Song", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        assert (
            await client.get(f"/fragments/shazam/{_key('aaaaaaaaaaa')}")
        ).status_code == 404


async def test_the_script_guards_unsaved_edits_before_following_the_player(
    tmp_path,
):
    """A wiring check, not a behaviour check.

    Whether the guard actually holds needs a browser engine. What this
    catches is the guard being deleted: the panel follows the playing
    song, so a track ending mid-sentence would otherwise wipe whatever
    was being typed.
    """

    async with _client(create_app(tmp_path)) as client:
        script = (await client.get("/static/console.js")).text

    assert "/fragments/inspector/" in script, "the panel never follows"
    guard = script[script.index("function inspect(key, asked)"):]
    guard = guard[: guard.index("\n  }")]
    assert "if (dirty)" in guard, "no guard on unsaved edits"
    assert "return" in guard, guard[:200]

    # And it says so. Holding the panel back is deliberate — a track
    # ending mid-sentence must not wipe what you were typing — but doing
    # it in silence left the panel looking stuck on the wrong song.
    assert "holding-edits" in guard, (
        "the panel stops following the player without saying why"
    )
    assert 'event.target.closest("#inspector")' in script, (
        "nothing marks the panel dirty when you type in it"
    )


async def test_a_song_asked_for_again_is_asked_of_the_server_again(tmp_path):
    """The panel is a reading of a file, and the file changes under it.

    An import writes the vector of the song it has just fetched; the CLI
    works on the same folder. The shortcut compared the song on screen
    with the song wanted and loaded nothing when they matched, so a
    reader looking at a panel that had gone out of date had no way to
    say so — the row answered the click by doing nothing at all, and
    neither did any other control on the page.

    A wiring check, like the guard above it: whether the request goes
    out needs a browser engine. What this catches is the shortcut
    growing back over every caller.
    """

    async with _client(create_app(tmp_path)) as client:
        script = (await client.get("/static/console.js")).text

    guard = script[script.index("function inspect(key, asked)"):]
    guard = guard[: guard.index("\n  }")]
    assert "!asked" in guard, (
        "the panel refuses to reload a song it is already showing, "
        "whoever asks"
    )

    # Down the two functions between a click and the panel, or the flag
    # is read in a scope nothing ever sets.
    assert "inspect(queue[index].key, asked)" in script, (
        "play() follows the song without saying whether it was asked for"
    )
    assert "play(startAt > 0 ? startAt : 0, asked)" in script, (
        "setQueue() starts a song without saying whether it was asked for"
    )

    # And the two clicks that name a song already on screen.
    assert "inspect(imported.dataset.songKey, true)" in script, (
        "clicking an imported row cannot refresh the panel it opens"
    )

    listing = script[
        script.index('closest("#list tr[data-song-id]")'):
    ]
    listing = " ".join(listing[: listing.index("\n    }")].split())
    assert "}), true )" in listing, (
        "clicking the row of the song on show cannot refresh its panel"
    )


async def test_the_panel_offers_to_play_what_it_shows(tmp_path):
    """Two cursors are allowed here — inspecting a song without cutting
    the one you are listening to is deliberate, and the junk fix-link
    exists for exactly that — but nothing said which was which. The
    player went on with its own song while the panel described another,
    and pressing play resumed the first.
    """

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        panel = (await client.get(f"/fragments/inspector/{_key('aaaaaaaaaaa')}")).text
        css = (await client.get("/static/console.css")).text
        script = (await client.get("/static/console.js")).text

    assert "play-this" in panel, panel[:400]

    # Rendered always and hidden by the page: the server cannot know what
    # is playing, because the queue lives in the browser.
    hidden = re.search(
        r"#inspector\.is-playing \.play-this \{([^}]*)\}", css
    )
    assert hidden and "display: none" in hidden.group(1), css[-400:]
    assert "is-playing" in script, "nothing ever sets the class"

    # And it carries the weight Save carries, because it commits to
    # something: it changes what you are listening to.
    # The resting rule, not the hover one — that carries the accent too,
    # so matching either let the fill be dropped without a test noticing.
    rules = [
        (selector, body)
        for selector, body in re.findall(
            r"\n([^\n{}]+(?:,\n[^\n{}]+)*)\{([^}]*)\}", css
        )
        if "#inspector .play-this" in selector and ":hover" not in selector
    ]
    assert rules, "the button has no resting rule at all"
    selector, body = rules[0]
    assert "background: var(--accent);" in body, body
    assert '#inspector button[type="submit"]' in selector, (
        "it is filled by a rule of its own, which can drift from Save's"
    )


async def test_playing_from_the_panel_uses_the_listing(tmp_path):
    """So the queue and what you can see stay the same thing. Falling
    back to a queue of one is for a song the listing does not hold —
    filtered out, or imported into a view that does not show it — and a
    button that sometimes does nothing would be worse."""

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        script = (await client.get("/static/console.js")).text

    handler = script[script.index('closest("#inspector .play-this")'):]
    handler = handler[: handler.index("\n      return;")]
    assert "queueFromRows()" in handler, handler[:300]
    assert "setQueue" in handler, handler[:300]
    assert "at >= 0" in handler, (
        "the panel always plays the song alone, throwing away the queue"
    )


async def test_the_shazam_block_says_which_element_it_replaces(tmp_path):
    """It sits inside the form, and htmx inherits `hx-target` from
    ancestors — so a block that only said `outerHTML` took the form's
    `#inspector` and every poll replaced the whole panel with itself.

    It swapped itself correctly for as long as it had no ancestor with an
    opinion, which is why moving it broke it and nothing said so: the
    first swap looked right, and the second one ate the page.
    """

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        panel = (await client.get(
            f"/fragments/inspector/{_key('aaaaaaaaaaa')}", headers=HX)).text

    form = re.search(r"<form[^>]*>", panel).group(0)
    assert 'hx-target="#inspector"' in form, (
        "this test's premise is gone: the form no longer sets a target"
    )

    block = Path("src/pypl2mp3/web/templates/_shazam.html").read_text()
    poll = block[block.index("{% if polling %}"):block.index("{% endif %}>")]

    assert 'hx-target="this"' in poll, (
        f"the poll inherits a target from the form it now lives in: {poll}"
    )


async def test_the_block_takes_the_fields_place_rather_than_pushing_them(
    tmp_path
):
    """Asking Shazam used to insert the answer above the form, which moved
    the three inputs down the panel at the moment you were about to read
    them — and moved them back when it went.

    They share one grid cell now — three of them, since the neighbours
    joined. All stay in it whichever is showing, because the hidden ones
    are `visibility` and not `display`, so the slot is always as tall as
    the tallest. Measured in a browser: 280px of panel before, during
    and after.
    """

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        panel = (await client.get(
            f"/fragments/inspector/{_key('aaaaaaaaaaa')}", headers=HX)).text
        css = (await client.get("/static/console.css")).text

    at = panel.index('<div class="inspector-slot">')
    slot = panel[at:panel.index('<p class="inspector-actions">', at)]

    for part in ('id="shazam"', 'id="neighbours"', 'class="inspector-fields"'):
        assert part in slot, f"{part} left the cell"

    assert slot.index('id="shazam"') < slot.index('id="neighbours"'), (
        "the block covers what follows it, so it has to come first"
    )

    assert ".inspector-slot > * { grid-area: 1 / 1; }" in css, (
        "the three no longer stack in one cell, so the panel will jump"
    )
    # A sibling selector did this when the cell held two. With the
    # neighbours between them the `+` no longer reached the fields, so
    # the block covers everything that follows it instead.
    assert "#shazam.showing ~ * { visibility: hidden; }" in css

    # And the fragment has to claim the class the selector waits for.
    # Without it the block simply draws over nothing and the fields stay
    # where they are, which looks exactly like the bug this replaced.
    block = Path("src/pypl2mp3/web/templates/_shazam.html").read_text()
    root = block[block.index("<div id=\"shazam\""):block.index(">", block.index("<div id=\"shazam\""))]
    assert "showing" in root, root
    # `display: none` would take the covered faces out of the grid and
    # let the slot collapse to the block's height. Every rule that hides
    # one of the three has to use `visibility` for the same reason — the
    # constant height is the whole point of the cell.
    # And no rule anywhere puts a face back to `visible`: one that did
    # would carry the extra class that beats the rule covering it, which
    # is how asking Shazam with the fields up drew both at once.
    assert "visibility: visible" not in css, (
        "a rule sets visibility back, and will out-weigh one that hides"
    )

    for selector in (
        r"#shazam\.showing ~ \*",
        r"#inspector-body:not\(\.showing-edit\) \.inspector-fields",
        r"#inspector-body\.showing-edit #neighbours",
    ):
        rule = re.search(selector + r" \{([^}]*)\}", css)
        assert rule, f"{selector} is gone"
        assert "display: none" not in rule.group(1), selector
        assert "visibility" in rule.group(1), selector


async def test_the_answer_offers_both_ways_out(tmp_path):
    """Taking it fills the fields and lets Save through; dismissing leaves
    them as they were. Without the second, the only way to refuse an
    answer was to reload the panel."""

    block = Path("src/pypl2mp3/web/templates/_shazam.html").read_text()

    # The proposal itself, where both buttons have to sit side by side —
    # asked of that branch and not of the file, because every other
    # branch also carries a Dismiss and would answer for it.
    # Sliced on the template's own branch rather than matched with a
    # regex: `(.*?)</div>` stops at the first inner close, which is above
    # the buttons — so it read as if they were not there.
    proposal = block[
        block.index('<div class="proposal">'):block.index("{% else %}")
    ]

    assert "data-shazam-artist=" in proposal, proposal
    assert "data-shazam-dismiss" in proposal, (
        f"the answer can be taken but not refused: {proposal}"
    )

    # And every other terminal state can be dismissed too, not just the
    # one that proposes something: "Shazam does not recognise it" was a
    # dead end with no way back to the fields.
    for state in ("job-none", "job-error"):
        after = block[block.index(state):]
        assert "data-shazam-dismiss" in after[:400], state


async def test_save_waits_for_a_change(tmp_path):
    """A Save that is always available invites the click that rewrites a
    file with exactly what it already held — a rename, a timestamp, and
    the cover's cached address, for nothing."""

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        panel = (await client.get(
            f"/fragments/inspector/{_key('aaaaaaaaaaa')}", headers=HX)).text
        js = (await client.get("/static/console.js")).text

    submit = re.search(r"<button type=\"submit\"[^>]*>Save MP3</button>", panel)
    assert submit and "disabled" in submit.group(0), submit and submit.group(0)

    # Both doors have to go through it: typing, and taking Shazam's
    # answer. The second is why this is a function and not a line — it
    # was a flag with one side effect, and a second caller was about to
    # forget it.
    assert "function rereadEdits()" in js
    assert js.count("rereadEdits();") >= 2, (
        "only one of the two ways to change the form reaches the check"
    )

    # Read, never latched. The flag only went one way before, so typing
    # a character and deleting it again left the panel claiming it held
    # unsaved work — Save enabled, the player no longer followed — until
    # the panel was replaced. Measured in a browser: Save enabled after
    # one keystroke, disabled again after deleting it.
    reads = re.search(r"function rereadEdits\(\) \{(.*?)\n  \}", js, re.DOTALL)
    assert "editedFields().length > 0" in reads.group(1), reads.group(1)
    assert "save.disabled = !changed" in reads.group(1), reads.group(1)

    # And what "changed" means: against what the server rendered, which
    # is what the file holds. An input's defaultValue is its `value`
    # attribute, so nothing is kept on the side to go stale when htmx
    # swaps the panel for another song.
    fields = re.search(
        r"function editedFields\(\) \{(.*?)\n  \}", js, re.DOTALL
    )
    assert "field.value !== field.defaultValue" in fields.group(1), (
        fields.group(1)
    )


async def test_an_edit_can_be_taken_back(tmp_path):
    """Save was the only way out of an edit: nothing put the fields back
    to what the file holds, so a change made by mistake had to be undone
    by hand or saved.

    Cancel reads the values the server rendered, which are still sitting
    in every input's `value` attribute — so it fetches nothing, and it
    cannot be out of date the way a copy kept on the side would be.

    Measured in a browser: Save enabled and Cancel shown after a
    keystroke, the field back to its old value and both gone after the
    click.
    """

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        panel = (await client.get(
            f"/fragments/inspector/{_key('aaaaaaaaaaa')}", headers=HX)).text
        js = (await client.get("/static/console.js")).text
        css = (await client.get("/static/console.css")).text

    assert "data-undo-edits" in panel, "there is no way to cancel an edit"

    undo = js[js.index('closest("[data-undo-edits]")'):]
    undo = undo[:undo.index("\n  });")]
    assert "field.value = field.defaultValue" in undo, undo
    assert "rereadEdits();" in undo, (
        "cancelling does not put the panel back to rights"
    )

    # Only while something differs, so the filename beside it takes the
    # room back when there is nothing to cancel.
    assert ".inspector-undo { display: none; }" in css
    assert "#inspector.editing .inspector-undo" in css


async def test_the_held_notice_does_not_cost_the_column_a_row(tmp_path):
    """The panel stops following the player while it holds unsaved work,
    and says so — in silence it just looked stuck on the wrong song.

    It said it on the line that carries the metadata board, where there
    is no room: the board takes 559 pixels of 608 on a real song, so the
    sentence wrapped, the line went from 18.7px to 37.3px and the detail
    column from 279.5 to 298.2 against the cover's 280. An 18.2px
    overrun, which is the budget the rules around it are written to
    keep.

    One word in the actions row instead. That row is already there and
    the filename beside it gives way and truncates: measured, the column
    holds at 279.5 and the row at 27.5 whether the notice is up or not,
    and the filename goes from 508.6px to 364.6. The sentence it used to
    be is the title attribute.
    """

    _make_song(tmp_path, "IAMX", "Kiss", "aaaaaaaaaaa")

    async with _client(create_app(tmp_path)) as client:
        panel = (await client.get(
            f"/fragments/inspector/{_key('aaaaaaaaaaa')}", headers=HX)).text

    line = re.search(r'<p class="id">(.*?)</p>', panel, re.DOTALL)
    assert line and "held" not in line.group(1), (
        "the notice is back on the line that has no room for it"
    )

    row = re.search(r'<p class="inspector-actions">(.*?)</p>', panel, re.DOTALL)
    assert row and 'class="held"' in row.group(1), (
        "the notice is not in the row that has room"
    )
    assert ">unsaved<" in row.group(1), (
        "the notice is a sentence again, and the row has no room for one"
    )
    assert "title=" in row.group(1).split('class="held"')[0][-120:] or \
        'title="The panel stays' in row.group(1), (
            "the sentence it used to be is nowhere"
        )


async def test_the_wait_wears_the_same_box_as_the_answer(tmp_path):
    """One becoming the other must move nothing. They share the class
    that gives the box its size and border; only the ground and the
    direction differ — grey rather than the accent tint, because there
    is nothing to accept yet and a green box that turns out to say "no
    match" has promised something it cannot keep.

    Measured in a browser: 480×111 for both.
    """

    block = Path("src/pypl2mp3/web/templates/_shazam.html").read_text()
    waiting = block[block.index("{% if state in"):block.index("{% elif state ==")]

    assert 'class="proposal waiting"' in waiting, waiting
    assert "Listening…" in waiting, waiting
    # No counter, on purpose. It never counted: the prefetch warms the
    # answers, so the job is usually finished before the first poll and
    # the only frame painted was "0s" — a broken clock rather than a fast
    # reply. The bars say "still going" without pretending to measure.
    assert "elapsed" not in waiting, (
        f"the counter is back, and it will read 0s forever: {waiting}"
    )

    async with _client(create_app(tmp_path)) as client:
        css = (await client.get("/static/console.css")).text

    rule = re.search(
        r"#shazam\.showing \.proposal\.waiting \{([^}]*)\}", css
    ).group(1)

    for wanted in ("justify-content: center", "background: var(--sunken)"):
        assert wanted in rule, f"{wanted} missing: {rule}"


async def test_the_wait_shows_that_it_is_still_going(tmp_path):
    """An equaliser rather than a spinner: what is being waited on is
    listening to audio, and the shape says so before the word does. The
    number says how long, the bars say it has not stopped.
    """

    async with _client(create_app(tmp_path)) as client:
        css = (await client.get("/static/console.css")).text

    # One drawing, included where it is needed. Six bars and six phase
    # delays copied into a second template is how two of them end up
    # breathing differently.
    bars = Path("src/pypl2mp3/web/templates/_pulse.html").read_text()
    assert bars.count("<rect") >= 4, "too few bars to read as an equaliser"
    block = Path("src/pypl2mp3/web/templates/_shazam.html").read_text()
    assert '{% include "_pulse.html" %}' in block, (
        "the wait for Shazam shows nothing moving"
    )

    rule = re.search(r"\n\.pulse rect \{([^}]*)\}", css).group(1)
    assert "animation: pulse-bar" in rule, rule
    # An SVG child's transform origin is the viewport's corner otherwise,
    # so every bar would scale from the top left and the icon fly apart.
    assert "transform-box: fill-box" in rule, rule
    # Out of phase, or it is one bar drawn six times.
    assert css.count(".pulse rect:nth-child(") >= 3, css.count(
        ".pulse rect:nth-child("
    )

    # Keyframes run straight through the blanket rule that neutralises
    # transitions, so this one has to be named.
    reduced = re.search(
        r"@media \(prefers-reduced-motion: reduce\) \{(.*?)\n\}", css, re.DOTALL
    ).group(1)
    assert ".pulse rect { animation: none; }" in reduced, reduced


async def test_a_running_identification_answers_with_nothing(
    tmp_path, monkeypatch
):
    """The block polls once a second and the waiting markup is the same
    every time. Answering with it made htmx tear the element down and
    build it again on every tick, which restarts the bars' animation and
    reads as a flicker — reported from the other side of the screen
    before anything here noticed.

    A 204 tells htmx to swap nothing. The element is left alone and the
    bars run.

    The polling loops elsewhere in this file never reach this: their fake
    answers instantly, so the first poll already finds the job finished.
    This one holds it open on purpose.
    """

    import asyncio

    held = asyncio.Event()

    async def slow(self, **kwargs):
        await held.wait()
        self.shazam_artist = "THE PHARCYDE"
        self.shazam_title = "Passin Me By"
        self.shazam_match_score = 88.0

    monkeypatch.setattr("pypl2mp3.libs.song.SongModel.shazam_song", slow)
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        started = await client.post(f"/songs/{_key('aaaaaaaaaaa')}/shazam", headers=HX)

        assert started.status_code == 200
        assert "Listening" in started.text, (
            "the wait has to be painted once, by the answer to the POST"
        )

        polled = await client.get(
            f"/fragments/shazam/{_key('aaaaaaaaaaa')}", headers=HX
        )

        assert polled.status_code == 204, (
            f"the poll rebuilds the block while nothing has changed: "
            f"{polled.text[:120]}"
        )
        assert not polled.text

        # And once it settles, the answer comes through the same door.
        held.set()

        for _ in range(60):
            done = await client.get(
                f"/fragments/shazam/{_key('aaaaaaaaaaa')}", headers=HX
            )
            if done.status_code == 200:
                break
            await asyncio.sleep(0.05)

    assert done.status_code == 200, "the answer never arrived"
    assert "88% match" in done.text, done.text


async def test_the_block_does_not_blink_while_it_polls(tmp_path):
    """Dimming says "a request is in flight", which is useful when a
    request is an event and noise when it is a heartbeat: the block would
    drop to half opacity and back on every tick for as long as Shazam
    took to answer."""

    async with _client(create_app(tmp_path)) as client:
        css = (await client.get("/static/console.css")).text

    assert ".htmx-request.job { opacity: 0.5; }" in css, (
        "this test's premise is gone: jobs are no longer dimmed"
    )
    assert "#shazam.htmx-request { opacity: 1; }" in css, (
        "the self-polling block dims on every tick"
    )


async def test_the_answer_shows_what_it_says_about_the_release(
    tmp_path, monkeypatch
):
    """Two lines under the name it proposes, in the same shape the board
    turns to — one formatter, so the same fact reads the same way
    wherever it appears.

    Smaller than the name: the name is what is being judged, these are
    what it is judged by, and they must not compete for the eye.

    Six lines of content in the height of three fields, because the block
    shares their grid cell and anything taller moves the panel off the
    cover. Measured at 130 against 130.
    """

    async def fake(self, **kwargs):
        self.shazam_artist = "IAMX"
        self.shazam_title = "Kiss"
        self.shazam_match_score = 97.0
        self._shazam_release = {
            "album": "Alive in New Light", "year": "2018",
            "genre": "Alternative", "isrc": "GBDHC1907207",
        }

    monkeypatch.setattr("pypl2mp3.libs.song.SongModel.shazam_song", fake)
    _make_song(tmp_path, "UNKNOWN", "Something", "aaaaaaaaaaa", junk=True)

    async with _client(create_app(tmp_path)) as client:
        body = (await client.post(
            f"/songs/{_key('aaaaaaaaaaa')}/shazam", headers=HX
        )).text

        for _ in range(60):
            if "Listening" not in body:
                break
            answer = await client.get(
                f"/fragments/shazam/{_key('aaaaaaaaaaa')}", headers=HX
            )
            if answer.status_code == 200:
                body = answer.text

        css = (await client.get("/static/console.css")).text

    assert "Album: Alive in New Light · 2018 · Alternative" in body, body
    assert "Recording (ISRC): GB · 2019 · DHC · 07207" in body, body

    aside = re.search(r"\n\.proposal-aside \{([^}]*)\}", css).group(1)
    assert "--fs-sm" in aside, (
        f"the release lines are not smaller than the name: {aside}"
    )

    # The score leads the row of actions rather than heading the block:
    # it is a judgement on what is above it, so it reads better after
    # it — and giving up its own line is what paid for the air between
    # the three that remain.
    actions = re.search(
        r'<span class="proposal-actions">(.*?)</span>\s*</div>',
        body, re.DOTALL,
    )
    assert actions, "the actions row is gone"
    assert actions.group(1).index('class="score') < actions.group(1).index(
        "<button"
    ), "the score no longer leads the row"
    assert body.index('class="proposal-value"') < body.index(
        'class="proposal-actions"'
    ), "the score is back above the name"

    # And the row is pushed to the foot of the block, so the gap in front
    # of it is whatever the block has spare. Two rules make that work and
    # the second took measuring to find: `.proposal` carries a 0.6rem
    # vertical margin from where the block used to sit above the form, and
    # inside the cell that margin ate the space the block could have
    # filled — the content sat at 111 in a box of 130 with the difference
    # spent outside it, where it separated nothing. Measured after: 22px.
    assert "#shazam.showing .proposal { margin: 0; }" in css, (
        "the block's old margin is back, and the gap goes with it"
    )
    assert re.search(
        r"#shazam\.showing \.proposal \.proposal-actions \{ margin-top: [\d.]+rem; \}",
        css,
    ), "the row of actions has no gap of its own before it"


def test_the_panel_switch_does_not_share_a_name_with_the_flap_board():
    """Two `function showFace` in one scope is not an error: the second
    replaces the first, silently, and every call in the file goes to
    whichever came last.

    That is what happened. The switch between the neighbours and the
    fields was written with the same name and the same attribute as the
    split-flap board on the identity line, so the board's calls arrived
    at the switch with an element where a name belonged, and the
    switch's calls arrived at the board. Nothing threw. The suite stayed
    green.
    """

    source = Path("src/pypl2mp3/web/static/console.js").read_text()

    assert source.count("function showFace(") == 1, (
        "two functions share the name showFace; the later one wins and "
        "every call in the file goes to it"
    )

    # And the attributes stay apart, or one click handler answers for
    # both.
    panel = Path("src/pypl2mp3/web/templates/_inspector.html").read_text()
    assert 'data-shows="neighbours"' in panel and 'data-shows="edit"' in panel
    assert 'data-face="neighbours"' not in panel
