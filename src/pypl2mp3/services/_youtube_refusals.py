#!/usr/bin/env python3
"""Reading what YouTube actually said when it would not describe a video.

Shared because two callers need the same distinction and must not
disagree about it: the import, which retries a refusal and does not
retry a video that is off limits, and the check, which says so when
YouTube named nothing it was asked about.
"""


def root_cause(error: BaseException) -> BaseException:
    """Walk to the deepest cause.

    SongModel wraps everything in a SongModelException, so the surface
    message reads "Failed to fetch information" whether the video is age
    restricted, region blocked, or simply refused. The distinction lives
    at the bottom of the chain.
    """

    seen = {id(error)}
    current = error

    while True:
        deeper = current.__cause__ or current.__context__
        if deeper is None or id(deeper) in seen:
            return current
        seen.add(id(deeper))
        current = deeper


# YouTube answers a refused request with a payload that has no
# `videoDetails` block — no title, no author, no duration. pytubefix
# reads that key in twelve places and guards it in exactly one, `title`,
# where the KeyError is caught and turned into BotDetection. Every other
# property lets it out raw.
#
# So one cause surfaced under two names, and which one you got depended
# on nothing but the order the properties happened to be read in. The
# label was unreadable half the time, and — worse — the retry was decided
# by that same accident: a refusal seen through `author` was filed as
# permanent and never tried again.
_MISSING_DETAILS = "videoDetails"


def _is_refusal(error: BaseException) -> bool:
    """Whether YouTube declined to describe the video at all."""

    cause = root_cause(error)
    if type(cause).__name__ == "BotDetection":
        return True

    return isinstance(cause, KeyError) and cause.args[:1] == (
        _MISSING_DETAILS,
    )


def is_bot_detection(error: BaseException) -> bool:
    """Whether YouTube refused this request, rather than the video being
    off limits.

    The only failure worth retrying: age restriction and region blocking
    are properties of the video and will hold on a second attempt, while
    a refusal has been seen to clear moments later.
    """

    return _is_refusal(error)


def failure_reason(error: BaseException) -> str:
    """A short, honest label for why a song did not import.

    Never a bare Python class name. "KeyError" tells the reader nothing
    about their download, and the full type and message are kept on the
    row anyway, in the `issue` the panel shows on hover.
    """

    if _is_refusal(error):
        return "refused by YouTube"

    name = type(root_cause(error)).__name__

    return {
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
        # Everything pytubefix names for a reason we can restate. Anything
        # else is a fault nobody anticipated, and saying so is more use
        # than naming the class it was raised from.
    }.get(name, "unexpected error")
