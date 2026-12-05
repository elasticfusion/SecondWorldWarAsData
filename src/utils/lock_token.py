"""The ownership token of a phase lock row (``cache_key`` = the lock key, ``response`` = token).

ONE definition for the trigger Lambda (which takes the launch's lock and passes the token to the
task as ``LOCK_TOKEN``) and the ECS entrypoint (which refreshes and frees exactly that row).

A token is ``<acquire epoch seconds>:<random hex nonce>``. The leading number keeps the lock-age
reads working (``acquired_at``); the nonce makes the token unguessable, so a row that merely
carries the same book and a similar time is not mistaken for this launch's. Rows written before
the nonce existed hold the bare epoch seconds: ``acquired_at`` reads both.
"""

import secrets
import time
from typing import Optional

LOCK_TOKEN_ENV = "LOCK_TOKEN"  # nosec B105 - the name of an env var, not a secret
_NONCE_BYTES = 8


def new_token(now: Optional[int] = None) -> str:
    """A fresh lock token stamped with ``now`` (default: the current time)."""
    stamp = int(time.time()) if now is None else int(now)
    return f"{stamp}:{secrets.token_hex(_NONCE_BYTES)}"


def acquired_at(token: object) -> Optional[int]:
    """The acquire time (epoch seconds) in ``token``, old bare-number rows included; None when it
    holds none."""
    head = str(token or "").split(":", 1)[0]
    try:
        return int(head)
    except ValueError:
        return None
