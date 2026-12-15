"""Stop a thread pool's queued work when the code consuming it aborts."""

import logging
from concurrent.futures import Executor
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)


@contextmanager
def cancel_queued_on_abort(pool: Executor) -> Iterator[None]:
    """Inside ``with pool:``: when the body raises anything (a run stop such as WikimediaBlocked
    out of ``future.result()``, or Ctrl-C), cancel every task not yet started before re-raising.
    Without it the pool's own exit still runs each queued task, paying their Grok calls for a run
    that is already stopping. Tasks already running finish (they cannot be interrupted).
    """
    try:
        yield
    except BaseException as e:
        logger.warning(
            "stopping the worker pool on %s: queued tasks are cancelled, running ones finish",
            type(e).__name__,
        )
        pool.shutdown(wait=False, cancel_futures=True)
        raise
