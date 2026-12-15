"""One alert per outage (or per repeating failure), not one per occurrence (owner-approved, audit #6).

``RepeatWindow``: at most one alert per key per ``seconds``; the caller learns how many it held back.
``OutageAlerter``: an outage that opens and closes repeatedly (a circuit breaker with a cool-down)
alerts on the FIRST open, then at most once per hour with "<service> still down (<n> opens,
<minutes> min)", and sends one "recovered" once the service has answered for ``settle_s`` with no
new open (a flapping service stays one outage, not a down/recovered loop). Alert state moves only
when an alert was DELIVERED: a dropped first alert is retried on the next open, and no "recovered"
is sent for an outage nobody was told about. A run that ends inside the settle time sends no
"recovered"; the completion notice carries the search counts. Per process, in memory (a task is
one process). Thread-safe. Never raises into the caller's work.
"""

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional, Tuple

from src.utils.observe import observe, observe_error, publish_alert

REPEAT_S = 3600.0
SETTLE_S = 900.0  # answers for this long with no new open = recovered (cool-downs are <= 300 s)
_MAX_KEYS = (
    1000  # distinct keys held: keys come from file names, so the table is bounded
)


class RepeatWindow:
    """At most one alert per key per ``seconds``."""

    def __init__(
        self, seconds: float = REPEAT_S, clock: Callable[[], float] = time.time
    ):
        self._seconds = seconds
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (last sent, held since); oldest first, so a full table drops only its oldest key
        self._state: "OrderedDict[Any, Tuple[Optional[float], int]]" = OrderedDict()

    def allow(self, key: Any = "") -> Tuple[bool, int]:
        """(True, repeats held back since the last alert) when this occurrence should alert; else
        (False, 0): it is counted for the next alert."""
        now = self._clock()
        with self._lock:
            if key not in self._state and len(self._state) >= _MAX_KEYS:
                self._state.popitem(
                    last=False
                )  # bounded: the oldest key alerts once more
            last, held = self._state.get(key, (None, 0))
            if last is not None and now - last < self._seconds:
                self._state[key] = (last, held + 1)
                return False, 0
            self._state[key] = (now, 0)
            self._state.move_to_end(key)
            return True, held

    def forget(self, key: Any = "") -> None:
        """The alert ``allow`` granted was NOT delivered: release the key so the next occurrence
        tries again (not an hour of silence). Its held-back count is kept."""
        with self._lock:
            last_held = self._state.get(key)
            if last_held is not None:
                self._state[key] = (None, last_held[1])

    def reset(self) -> None:
        with self._lock:
            self._state.clear()


class OutageAlerter:
    """First open alerts; a still-open outage repeats at most once per ``repeat_s``; answering for
    ``settle_s`` after an alert sends one "recovered". ``label`` names the service ("OpenSERP").
    """

    def __init__(
        self,
        scope: str,
        event: str,
        label: str,
        recovered_note: str = "",
        repeat_s: float = REPEAT_S,
        settle_s: float = SETTLE_S,
        clock: Callable[[], float] = time.time,
    ):
        self._scope, self._event, self._label = scope, event, label
        self._recovered_note = recovered_note
        self._repeat_s = repeat_s
        self._settle_s = settle_s
        self._clock = clock
        self._lock = threading.Lock()
        self._clear()

    def _clear(self) -> None:
        """Caller holds the lock (or is __init__)."""
        self._opens = 0
        self._started = 0.0
        self._last_alert = 0.0
        self._alerted = False
        self._answering_since: Optional[float] = None

    def _send(self, event: str, note: str, fields: dict) -> bool:
        """One status=error OBSERV line, escalated as its own alert; True iff it was delivered."""
        delivered: list = []
        observe_error(
            self._scope,
            event,
            note=note,
            _delivered=delivered,
            _dedup_key=f"outage.{event}",  # this class does the rate limiting
            **fields,
        )
        return bool(delivered and delivered[0])

    def opened(self, *, note: str, **fields: Any) -> str:
        """One open of the outage. Returns what was done: "first", "repeat" (the hourly "still
        down") or "quiet" (logged, not sent). A first/repeat that was not delivered is retried at
        the next open."""
        now = self._clock()
        with self._lock:
            self._opens += 1
            self._answering_since = None  # it failed again: the same outage goes on
            if self._opens == 1:
                self._started = now
            opens = self._opens
            previous = self._last_alert
            if not self._alerted:
                kind = "first"
                self._alerted, self._last_alert = (
                    True,
                    now,
                )  # claimed: one sender per open
            elif now - self._last_alert >= self._repeat_s:
                kind = "repeat"
                self._last_alert = now
            else:
                kind = "quiet"
            minutes = int((now - self._started) // 60)
        if kind == "quiet":
            observe(
                self._scope,
                f"{self._event}_again",
                opens=opens,
                minutes=minutes,
                note=f"the same {self._label} outage, already alerted: the next 'still down' "
                f"notice is due {int(self._repeat_s // 60)} min after the last alert",
            )
            return kind
        if kind == "first":
            sent = self._send(self._event, note, fields)
        else:
            sent = self._send(
                f"{self._event}_still_down",
                f"{self._label} still down ({opens} opens, {minutes} min). {note}",
                dict(fields, opens=opens, minutes=minutes),
            )
        if not sent:
            with (
                self._lock
            ):  # not delivered: undo the claim so the next open tries again
                if kind == "first":
                    self._alerted = False
                self._last_alert = previous
        return kind

    def recovered(self) -> bool:
        """The service answered. Sends one notice (True) once it has answered for ``settle_s``
        with no new open after an alert was delivered; silent otherwise. Cheap when nothing is
        open: called on every success."""
        now = self._clock()
        with self._lock:
            if not self._alerted:
                if self._opens:
                    self._clear()  # an outage nobody was told about ended: nothing to send
                return False
            if self._answering_since is None:
                self._answering_since = now
                return False
            if now - self._answering_since < self._settle_s:
                return False
            opens = self._opens
            minutes = int((self._answering_since - self._started) // 60)
            self._clear()
        publish_alert(
            f"WWII Pipeline: {self._label} recovered",
            f"{self._label} answers again after {minutes} min down ({opens} opens). Nothing to "
            "do. " + self._recovered_note,
            attempts=3,
        )
        return True

    def reset(self) -> None:
        with self._lock:
            self._clear()
