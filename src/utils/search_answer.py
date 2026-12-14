"""Whether a search engine's answer is an answer at all (owner 2026-12-12).

Seen 2026-12-12 (USA-E-XChannel Phase 3, probes from the ECS NAT egress): Google and Yandex answered
CAPTCHAs, and the one engine left, Bing (through OpenSERP), searched the query's FIRST WORD only -
"John W. Merrill Lt. Col. USA World War II military service" came back as Bible Gateway "John 1",
"Carl Spaatz WWII general biography" as Carl's Jr. Those answers were cached as "what the web has"
for 14 days and every result was judged by Grok (paid) and rejected.

``degraded`` names that signature without any word list: the results mention the query's literal
first word and no other of its words; results that mention none of them are left to the relevance
check. A real answer for a multi-word query mentions at least one more of its words (the
surname, the unit, "WWII", "military") in a title, snippet or URL. Words are compared without
accents ("Dusseldorf" is "Düsseldorf") and by stem (a word of 7+ letters matches on its first 7:
"biography" is "biographical"; a shorter one without a plural "s": "photo" is "photos"), and
fewer than ``MIN_ROWS`` results are too few to tell. A degraded answer is not an answer: the caller keeps it out of the cache and counts it
toward stopping the step.

Known blind spot: a real answer made only of foreign-language pages that name the subject and
nothing else of the query (a German "George S. Patton - Wikipedia" for "Patton WWII general
biography") reads as degraded. Ten such answers IN A ROW stop a run; OpenSERP's Google lane is
English, so this is rare - and the book resumes on its own.

The streak is the PROCESS's (all books and both readers - Phase 3's entity searches and the
bibliography resolver - share it), and the stop is ``grok_models.stop_run``'s: every later Grok
call in the process stops too, for its transient window. A Phase 3 task is one book's run; the SQS
worker resets the streak after its pause (``openserp_enrichment.reset_circuit``).
"""

from __future__ import annotations

import re
import threading
import unicodedata
from typing import Any, Dict, Iterable, List

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_MIN_LEN = 3  # shorter tokens ("W.", "II", "of") say nothing about a match
_STEM = (
    7  # words this long or longer match on their first _STEM letters ("biograp"; 5 was
)
# too loose for names: "Merrill" matched "Merriam-Webster")
_MAX_FIELD = 2000  # characters read from one result field (an answer is bounded anyway)
MIN_ROWS = 3  # fewer results than this are too few to call an answer degraded


def _fold(text: str) -> str:
    """Casefolded, accents removed ("Düsseldorf" -> "dusseldorf")."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _key(word: str) -> str:
    """A word's comparison key: its first ``_STEM`` letters for a long word, else the word."""
    return word[:_STEM] if len(word) >= _STEM else word.rstrip("s") or word


def _words(text: str, min_len: int = _MIN_LEN) -> List[str]:
    return [w for w in _WORD.findall(_fold(text or "")) if len(w) >= min_len]


def _row_words(row: Dict[str, Any], min_len: int = _MIN_LEN) -> set:
    """The whole words of a result's title, snippet and URL (whole words: "col" is not in
    "school")."""
    text = " ".join(
        str(row.get(k) or "")[:_MAX_FIELD]
        for k in ("title", "description", "snippet", "url", "page_url")
    )
    return {_key(w) for w in _words(text, min_len)}


def degraded(query: str, rows: Iterable[Dict[str, Any]]) -> bool:
    """True when ``rows`` (a search answer) mention the query's first word and nothing else of it.
    The first word is the query's literal first word, however short ("M4" in "M4 Sherman photo"):
    that is the one a broken engine searches. Results that mention none of the query's words (a
    foreign-language page, a placeholder) are not this signature, and an empty answer or a query
    with no other usable word is never called degraded (nothing to tell)."""
    tokens = _words(query, min_len=1)
    if not tokens:
        return False
    first = _key(tokens[0])
    rest = {_key(w) for w in tokens[1:] if len(w) >= _MIN_LEN} - {first}
    rows = [r for r in rows if isinstance(r, dict)]
    if not rest or len(rows) < MIN_ROWS:
        return False
    seen = set().union(*(_row_words(r, min_len=1) for r in rows))
    return first in seen and not (rest & seen)


# --- a run of degraded answers stops the step -----------------------------------------------

_streak = {"n": 0}
_lock = threading.Lock()
DEFAULT_STOP_AFTER = 10


def _stop_after() -> int:
    """``openserp.degraded_stop_after`` (default 10): degraded answers in a row before the run
    stops."""
    try:
        from src.utils.config import load_config

        n = int((load_config().get("openserp") or {}).get("degraded_stop_after", 0))
        return n if n > 0 else DEFAULT_STOP_AFTER
    except Exception:  # noqa: BLE001 - the default
        return DEFAULT_STOP_AFTER


def check(
    query: str, rows: List[Dict[str, Any]], where: str, counts_toward_stop: bool = True
) -> bool:
    """True when the answer is degraded (``degraded``): said (counted), and the caller keeps it
    out of the cache. ``openserp.degraded_stop_after`` such answers in a row stop the run like an
    unreachable OpenSERP (the book is deferred and resumes on its own); a real answer resets the
    count. ``where`` names the reader. Raises ``grok_models.ServiceUnreachable`` on the stop.

    ``counts_toward_stop=False`` (image searches, owner 2026-12-14): the answer is still judged,
    said and kept out of the cache, but neither adds to nor resets the streak. Photo searches for
    obscure places honestly find little that names them (Bing, the one image engine answering from
    AWS, returned "Fosse Soucy" -> Shoah exhibits), and the places sort together alphabetically, so
    they tripped a stop meant for an engine that searches one word. Text searches still stop it.
    Such an answer is an info line, not a warning (expected for obscure places); a whole image
    engine broken shows in the completion summary's degraded count and the updater's daily probe.
    """
    from src.utils.observe import observe, observe_warn_counted

    if not degraded(query, rows):
        # only an answer big enough to judge resets the count: a degraded engine returning one or
        # two junk rows must not keep clearing it. An image answer never touches the count.
        if (
            counts_toward_stop
            and len([r for r in rows if isinstance(r, dict)]) >= MIN_ROWS
        ):
            with _lock:
                _streak["n"] = 0
        return False
    if not counts_toward_stop:
        # expected for obscure places: counted (queries_degraded, in the completion summary), not
        # an alert. An image engine broken for real shows in the updater's capability matrix.
        observe("openserp", "image_answer_degraded", where=where)
        return True
    with _lock:
        _streak["n"] += 1
        streak = _streak["n"]
    limit = _stop_after()
    observe_warn_counted(
        "openserp",
        "answer_degraded",
        key=(where,),
        note="a search answer matched nothing of its query but the first word (the engines "
        "answered CAPTCHAs or a broken engine searched one word): not cached, asked again "
        f"next run. {limit} in a row stop the run - check the OpenSERP task's log for "
        "'CAPTCHA detected' and its engines",
        where=where,
        streak=streak,
    )
    if streak >= limit:
        from src.utils import grok_models

        with _lock:
            _streak["n"] = (
                0  # the stop is this streak's: a later answer starts a new count
            )

        grok_models.stop_run(
            grok_models.SearchDegraded,
            "openserp",
            f"{streak} search answers in a row matched only the first query word",
            note="the search engines are degraded (OpenSERP answers, its engines do not): "
            "look for 'CAPTCHA detected' in the OpenSERP task's log (/ecs/dev-wwii-openserp) "
            "and which engines still answer; the book is deferred and resumes on its own",
        )
    return True


def reset() -> None:
    """A new run starts with no streak."""
    with _lock:
        _streak["n"] = 0
