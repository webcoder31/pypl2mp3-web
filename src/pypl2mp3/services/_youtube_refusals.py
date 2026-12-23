#!/usr/bin/env python3
"""Reading what YouTube actually said when it would not describe a video.

Shared because two callers need the same distinction and must not
disagree about it: the import, which retries a refusal and does not
retry a video that is off limits, and the check, which says so when
YouTube named nothing it was asked about.
"""


def _chain(error: BaseException) -> list[BaseException]:
    """This exception and everything behind it, outermost first."""

    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error

    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__

    return chain


def root_cause(error: BaseException) -> BaseException:
    """Walk to the deepest cause.

    SongModel wraps everything in a SongModelException, so the surface
    message reads "Failed to fetch information" whether the video is age
    restricted, region blocked, or simply refused. The distinction lives
    somewhere under that wrapper.
    """

    return _chain(error)[-1]


# YouTube answers a refused request with a payload that has no
# `videoDetails` block, and no `streamingData` either — no title, no
# author, and no stream to download.
#
# pytubefix translates that in one place. Reading `title` raises a
# KeyError on the missing block, and the handler for it asks
# `check_availability()` what the payload's `playabilityStatus` said,
# which raises the exception that names the real reason: BotDetection
# for a refusal, LoginRequired, MembersOnly, VideoUnavailable and the
# rest for a video that is simply out of reach.
#
# The trap is that those are raised from *inside* that `except
# KeyError`, so every one of them carries the KeyError as its
# __context__. Walk a chain to the bottom and the name pytubefix went
# to the trouble of working out is the one thing you walk straight
# past: a members-only video reads as a refusal, and gets retried
# forever.
#
# So the chain is read from the outside in, and the first name
# pytubefix uses is the answer.
_MISSING_DETAILS = "videoDetails"

_REFUSED = "refused by YouTube"

# What pytubefix calls a failure, and what to call it on the page.
# Never a bare Python class name: "KeyError" tells the reader nothing
# about their download, and the full type and message are kept on the
# row anyway, in the `issue` the panel shows on hover.
#
# Doubling as the list of names worth stopping at while reading a
# chain, which is why nothing is added here that pytubefix does not
# raise.
_REASONS = {
    "BotDetection": _REFUSED,
    "AgeRestrictedError": "age restricted",
    "AgeCheckRequiredError": "age restricted",
    "AgeCheckRequiredAccountError": "age restricted",
    "LoginRequired": "login required",
    "VideoRegionBlocked": "blocked in this country",
    "VideoPrivate": "private",
    "MembersOnly": "members only",
    "VideoUnavailable": "unavailable",
    "VideoRemovedByUploader": "removed by uploader",
    "VideoRemovedByYouTubeForViolatingTOS": "removed by YouTube",
    "VideoBlockedByCopyright": "blocked for copyright",
    "AccountTerminated": "account terminated",
    "SABRError": "stream protection",
    "LiveStreamError": "live stream",
}


def _named_cause(error: BaseException) -> BaseException | None:
    """The outermost exception pytubefix put a name to, if any did.

    Outermost rather than deepest: the name is raised from under the
    KeyError it explains, so the bottom of the chain is the symptom and
    the top of it is the diagnosis.
    """

    for current in _chain(error):
        if type(current).__name__ in _REASONS:
            return current

    return None


def _declined_unnamed(error: BaseException) -> bool:
    """A refusal that reached us with nothing naming it.

    `title` is the only property that translates; `length`, `keywords`
    and `channel_id` index the missing block directly and let the
    KeyError out as it is. Read through one of those, a refusal arrives
    under no name at all, and this is what is left to recognise it by.
    """

    cause = root_cause(error)

    return isinstance(cause, KeyError) and cause.args[:1] == (
        _MISSING_DETAILS,
    )


def cause_to_report(error: BaseException) -> BaseException:
    """The exception worth showing someone, out of a chain of them.

    The name pytubefix worked out, where there is one. Falling back to
    the deepest cause, which is where the reason lives when the wrapper
    is ours and nothing underneath it was named.
    """

    return _named_cause(error) or root_cause(error)


def is_bot_detection(error: BaseException) -> bool:
    """Whether YouTube refused this request, rather than the video being
    off limits.

    The only failure worth retrying: age restriction and region blocking
    are properties of the video and will hold on a second attempt, while
    a refusal has been seen to clear moments later.
    """

    named = _named_cause(error)
    if named is not None:
        return type(named).__name__ == "BotDetection"

    return _declined_unnamed(error)


def failure_reason(error: BaseException) -> str:
    """A short, honest label for why a song did not import."""

    named = _named_cause(error)
    if named is not None:
        return _REASONS[type(named).__name__]

    # Everything pytubefix names for a reason we can restate is in the
    # table above. Anything else is a fault nobody anticipated, and
    # saying so is more use than naming the class it was raised from.
    return _REFUSED if _declined_unnamed(error) else "unexpected error"
