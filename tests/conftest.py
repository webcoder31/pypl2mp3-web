"""Test-wide guards.

The suite must not reach the network. It slipped once, quietly: making
the playlist check name each missing song sent one YouTube request per
song, and the tests that exercised it went from instant to seconds and
started failing on their own polling budgets. Nothing said so — they had
patched `Playlist` and not `YouTube`, and the calls simply went out.

Blocking the socket makes that mistake loud instead of slow, and stops
the suite hammering the very service whose refusals it exists to handle.

A test must also not outlive its own threads. Work handed to
asyncio.to_thread runs in a pool thread, and cancelling the task reaches
the coroutine, never the thread it is waiting on. One left running
carries on inside the next test and reports its progress into an event
loop that has been closed, which takes the interpreter down with it —
in whichever test happened to be running at the time. Nothing in the
source tells a test that waits for its thread from one that abandons
it; only the moment it ends does, which is where the second guard
stands.
"""

import socket
import sys
import threading
from pathlib import Path

import pytest

import pypl2mp3

OURS = (
    f"{Path(pypl2mp3.__file__).resolve().parent}/",
    f"{Path(__file__).resolve().parent}/",
)


class NetworkUsedInATest(RuntimeError):
    """Raised when a test tries to open a connection."""


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Refuse outbound connections for the length of every test.

    Loopback stays open: nothing here uses it, but a future test that
    starts a real server should fail on its own merits rather than on
    this.
    """

    real_connect = socket.socket.connect

    def refuse(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else address
        if host in ("127.0.0.1", "::1", "localhost"):
            return real_connect(self, address, *args, **kwargs)

        raise NetworkUsedInATest(
            f"a test tried to reach {host}. Patch the client it goes "
            "through — YouTube here is always a double."
        )

    monkeypatch.setattr(socket.socket, "connect", refuse)


class ThreadLeftRunning(RuntimeError):
    """Raised when a test ends with a worker thread still at work."""


def _threads_at_work():
    """Name every thread but this one that is still running something.

    A pool thread between two pieces of work is parked on a queue and
    names nothing worth reporting. A working one holds either a frame of
    our own code or the pool's own `run` — and that second case is what
    catches a double that handed a standard-library function straight to
    the pool, whose stack names nothing of ours at all.
    """

    at_work = []
    main = threading.main_thread().ident

    for ident, frame in sys._current_frames().items():
        if ident == main:
            continue

        stack = []
        while frame is not None:
            stack.append(frame)
            frame = frame.f_back

        ours = next(
            (f for f in stack if f.f_code.co_filename.startswith(OURS)),
            None,
        )
        working = any(
            f.f_code.co_name == "run"
            and f.f_code.co_filename.endswith("concurrent/futures/thread.py")
            for f in stack
        )

        if ours is None and not working:
            continue

        shown = ours if ours is not None else stack[0]
        at_work.append(
            f"{Path(shown.f_code.co_filename).name}:{shown.f_lineno}"
            f" in {shown.f_code.co_name}"
        )

    return at_work


@pytest.fixture(autouse=True)
def _no_thread_left_running():
    """Fail a test that ends while a worker thread is still working.

    Nothing here is about speed: a thread still at work has not been
    waited for, however short its remaining work, and the next test is
    where it will land.

    Which is also how to read the failure. A thread outliving several
    tests fails every one of them, each named for ending while it ran;
    the first is the one that left it behind, and the rest are what it
    walked through.
    """

    yield

    at_work = _threads_at_work()
    if at_work:
        raise ThreadLeftRunning(
            "the test ended with a worker thread still running: "
            + ", ".join(at_work)
            + ". Cancelling a job does not reach its thread — wait for "
            "the work instead: `await finished(app, job_id)`, from "
            "tests.awaiting."
        )
