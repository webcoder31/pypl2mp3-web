"""Waiting for the work a test started, so none of it outlives the test.

A job does its work in a pool thread, through asyncio.to_thread.
Cancelling the job reaches the coroutine, never the thread it is
waiting on: a test that cancels and walks away is a test whose thread
keeps going inside the next one. Waiting is what ends the thread.
"""


async def finished(app, job_id):
    """Wait for a job to end, whichever way it ends.

    A job that raised is a job that finished: the registry records the
    failure on the job rather than letting it out of the task, so this
    waits for the work and never speaks for its outcome.
    """

    job = app.state.jobs.get(job_id)
    if job is None or job.task is None:
        return

    await job.task
