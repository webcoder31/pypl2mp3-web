"""The exceptions a refused video really raises, raised by pytubefix.

When YouTube will not describe a video, its answer carries no
`videoDetails` block. Reading `title` hits a KeyError on that block,
and the handler for it asks what `playabilityStatus` said and raises
the exception that names the real reason — from inside the `except`,
so the KeyError rides along as __context__.

That chaining is what the classifier has to read correctly, so these
come from the library rather than from a hand-built exception: one
assembled here would only prove that the tests agree with themselves,
and would go on passing the day pytubefix stops chaining.

Nothing reaches the network. Priming `_vid_info` hands the property
what it would otherwise have fetched.
"""

from pytubefix import YouTube

#: A refusal with no reason attached, for the few properties that index
#: the missing block instead of translating it (`length`, `keywords`,
#: `channel_id`) — those let the KeyError out as it is.
UNNAMED = KeyError("videoDetails")


def _answer(status: str, reason: str) -> dict:
    """What YouTube sends back for a video it will not describe."""

    return {
        "responseContext": {},
        "trackingParams": "",
        "adBreakHeartbeatParams": "",
        "playabilityStatus": {
            "status": status,
            "reason": reason,
            "messages": [reason],
        },
    }


def raised_by_pytubefix(status: str, reason: str) -> BaseException:
    """What reading a refused video's title raises, chaining and all."""

    video = YouTube("https://youtube.com/watch?v=xxxxxxxxxxx")
    video._vid_info = _answer(status, reason)

    try:
        video.title
    except BaseException as error:
        return error

    raise AssertionError(f"pytubefix read a title out of {status}")
