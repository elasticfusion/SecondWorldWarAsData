"""Bibliography management — deduplicated document/book reference storage."""

import hashlib
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.schemas import ULID_REGEX
from src.utils.entity_records import citation_identity, load_record, merge_mentions
from src.utils.deterministic_ids import bibliography_id, book_id
from src.utils.ids import new_ulid
from src.utils.json_io import ALERT, RAISE, read_json
from src.utils.url_hygiene import http_url_or_none
from src.utils.observe import (
    observe,
    observe_error,
    observe_warn,
    observe_warn_counted,
)

logger = logging.getLogger(__name__)

# Memoized per-process writer id (ECS task id or per-process ULID) used as the bibliography
# shard-filename suffix so concurrent tasks never clobber each other on the shared S3 prefix.
_WRITER_ID: Optional[str] = None

# Citation fragments that are cross-references / stubs, not real document references —
# never worth a bibliography record on their own (they point AT another note).
_STUB_RE = re.compile(
    r"^\s*(ibid\.?|op\.?\s*cit\.?|loc\.?\s*cit\.?|idem|id\.|supra|passim|q\.?\s*v\.?"
    r"|ante|see\s+(above|below|n\.?\s*\d+)"
    r"|cited\s+(in\s+)?n\.?\s*\d+)(\s*,?\s*(above|below))?\s*\.?\s*$",
    re.IGNORECASE,
)


def _plain_text(text: str) -> str:
    """A note's words without markdown emphasis ("*Ibid.*." -> "Ibid.")."""
    return (
        re.sub(r"\s+", " ", (text or "").replace("*", " ")).strip().replace(" .", ".")
    )


def is_stub_citation(text: str) -> bool:
    """A citation fragment that is a bare cross-reference/stub (e.g. 'Ibid.',
    'See n. 5, above.') carries no standalone document identity — skip it."""
    t = _plain_text(text)
    if len(t) < 4:
        return True
    return bool(_STUB_RE.match(t))


# "Ibid., p. 47." (``ibid`` WITH trailing content): resolved by ``_store_piece``; a reference, not a work
# (``_points_elsewhere``).
_IBID_CONTENT_RE = re.compile(r"^\s*ibid\.?\s*[,.]", re.IGNORECASE)
# `op. cit.` WITH trailing content (e.g. "Hodges, op. cit., 112.") is NOT a bare stub — it points
# back to a fuller citation EARLIER IN THE SAME CHAPTER (per the corpus rule: a shortened reference
# always refers to something in that chapter). "Ibid." is resolved by ``_store_piece``.
_OPCIT_CONTENT_RE = re.compile(
    r"^\s*(?P<author>.+?),\s*op\.?\s*cit\.?\b", re.IGNORECASE
)


def _short_title(verbatim: str) -> str:
    """The leading short-title segment of a citation (text before the first comma or
    semicolon), normalized for matching. 'Irwin Diary; Ltr, ...' -> 'irwin diary'."""
    head = re.split(r"[;,]", (verbatim or "").strip(), maxsplit=1)[0]
    return _normalize_title(head)


def _resolve_back_reference(
    verbatim: str, works_so_far: List[Dict[str, str]]
) -> Optional[str]:
    """If ``verbatim`` is a chapter-local back-reference, return the TITLE of the
    antecedent full citation it points to (so title-dedup merges it as a mention);
    otherwise None. ``works_so_far`` is the ordered list of full citations already seen in
    THIS chapter, each ``{'title':..., 'short':..., 'author':...}``.
    """
    if not works_so_far:
        return None
    t = (verbatim or "").strip()

    # 1. "Hodges, op. cit., 112." -> most recent full citation by that author.
    m = _OPCIT_CONTENT_RE.match(t)
    if m:
        return _resolve_opcit(m.group("author"), works_so_far)

    # 2. Short-title repeat (e.g. "Irwin Diary.") -> an earlier full citation whose
    #    short-title matches. Only when the repeat is itself short (a single segment);
    #    a long multi-clause citation is a new work, not a repeat.
    return _resolve_short_title_repeat(t, works_so_far)


def _resolve_opcit(
    author_raw: str, works_so_far: List[Dict[str, str]]
) -> Optional[str]:
    """Resolve an 'op. cit.' back-reference to the most recent work by that author."""
    author = _normalize_title(author_raw)
    for w in reversed(works_so_far):
        if author and (author in w["author"] or author in w["short"]):
            return w["title"]
    # No work by that author: the previous work would be a guess, so it stays unresolved.
    observe_warn_counted(
        "bib",
        "opcit_unresolved",
        key=("opcit",),
        note="an 'op. cit.' back-reference names an author with no earlier full citation in "
        "this chapter; it was left unlinked (not guessed). Check the chapter's footnote order "
        "or add the full citation",
    )
    return None


def _resolve_short_title_repeat(
    t: str, works_so_far: List[Dict[str, str]]
) -> Optional[str]:
    """Resolve a single-segment short-title repeat to the earlier full citation it matches."""
    norm = _short_title(t)
    if norm and _normalize_title(t) == norm:  # single-segment => candidate repeat
        for w in works_so_far:
            if w["short"] and w["short"] == norm:
                return w["title"]
    return None


def extract_bibliography_deterministic(
    parsed_file: Path,
    output_root: Path,
    book: str,
    chapter: str,
) -> int:
    """PRIMARY, deterministic bibliography pass — NO LLM / batch / cache.

    Reads the Phase-1-parsed footnotes/endnotes (``*-parsed.json`` / ``*-endnotes.json``,
    each carrying ``{number, url, text}`` captured deterministically by
    ``src.parser.extract_footnotes``) and writes ONE bibliography-candidate record per
    distinct citation via :func:`store_bibliography_entry`. The record's
    ``verbatim_reference`` is the parsed citation text and ``resource_urls`` is the source
    URL — real, citable provenance that EXISTS the moment Phase 1 parses the chapter,
    independent of the fragile event→supplemental→batch→cache→retrieve chain.

    The LLM supplemental step is now an ENRICHMENT OVERLAY (parse author/title/publisher,
    classify document-vs-factual) on these existing records, not their creator — so a
    missed/failed LLM pass degrades gracefully instead of yielding zero bibliography.

    Idempotent: :func:`store_bibliography_entry` dedups by title/verbatim, so re-running
    (submit pass, retrieve re-run, reconcile) only appends mentions, never duplicates.

    Returns the number of citations stored (new or mention-appended).
    """
    notes = collect_parsed_notes(parsed_file)
    if notes is None:
        return 0
    bib_dir = output_root / "bibliography"
    chapter_ids = _chapter_section_ids(parsed_file, output_root)
    if chapter_ids:  # parsed notes carry no ids: the chapter's own anchor (note's wins)
        notes = [{**chapter_ids, **n} for n in notes]
    stored, skipped_stub = _store_notes(notes, bib_dir, book, chapter)
    try:
        observe(
            "bib",
            "deterministic",
            status="ok",
            file=parsed_file.name,
            notes=len(notes),
            stored=stored,
            skipped_stub=skipped_stub,
            source_section=bool(chapter_ids),
        )
    except Exception:  # noqa: BLE001 - observability never breaks the pass
        pass
    return stored


def _chapter_section_ids(parsed_file: Path, output_root: Path) -> Dict[str, str]:
    """``{EventID, SourceSectionID}`` of the chapter the parsed file is, or ``{}`` (alerted).

    EventID is derived exactly as the event pass does (``deterministic_ids.event_id`` over the
    parsed book / ``chapter_key`` / section_id, see ``windows.window_event``); it is returned only
    when the chapter's ``source_section`` record exists, whose SourceSectionID is then read from it
    (``source_section._find_section_record_by_event_id``: the event's own dir first)."""
    from src.extraction.source_section import _find_section_record_by_event_id
    from src.utils.deterministic_ids import chapter_key, event_id

    data = read_json(parsed_file, default=None, on_corrupt=ALERT, scope="bibliography")
    if not isinstance(data, dict):
        return {}
    section = data.get("section_id") or data.get("section") or "full"
    eid = event_id(data.get("book"), chapter_key(data), section)
    rec_path = _find_section_record_by_event_id(
        output_root, eid, near=parsed_file.parent / "source_section"
    )
    rec = (
        read_json(
            rec_path,
            default=None,
            on_corrupt=ALERT,
            scope="bibliography",
            note=f"{rec_path.name} cannot be read, so this chapter's mentions get no "
            "SourceSectionID; repair or delete the file, then re-run the step",
        )
        if rec_path
        else None
    )
    sid = rec.get("SourceSectionID") if isinstance(rec, dict) else None
    if isinstance(sid, str) and ULID_REGEX.match(sid):
        return {"EventID": eid, "SourceSectionID": sid}
    observe_warn_counted(
        "bibliography",
        "chapter_source_section_missing",
        key=("no_record" if rec_path is None else "bad_record",),
        file=parsed_file.name,
        note="this chapter's bibliography mentions get no SourceSectionID/EventID (provenance "
        "gap); run the Phase 2 event + source_section pass for the chapter, then re-run the "
        "bibliography pass",
    )
    return {}


def materialize_bibliography_to_local(output_root: Path) -> int:
    """No-op (DynamoDB entity store removed). The deterministic pass + store_bibliography_entry
    now write ``output/bibliography/*.json`` directly to the S3-authoritative store, so there
    is nothing to mirror from Dynamo. Retained so the Phase-2 call site is undisturbed. Returns 0.
    """
    return 0


def collect_parsed_notes(parsed_file: Path) -> Optional[List[Dict[str, Any]]]:
    """Read the parsed file and return tagged footnote/endnote dicts, or ``None`` if the
    file is absent/unreadable (so the caller returns 0 without raising)."""
    if not parsed_file or not parsed_file.exists():
        return None
    # a malformed parse must not break the pass: alerted, then None
    data = read_json(
        parsed_file,
        default=None,
        on_corrupt=ALERT,
        scope="bibliography",
        note=f"{parsed_file.name} cannot be read, so this chapter's footnotes get no bibliography "
        "records; repair the file (re-run Phase 1 for the chapter), then re-run Phase 2",
    )
    if data is None:
        return None
    if not isinstance(data, dict):
        observe_warn_counted(
            "bibliography",
            "parsed_file_not_object",
            key=(type(data).__name__,),
            note=f"{parsed_file.name} holds a JSON {type(data).__name__}, not an object, so this "
            "chapter's footnotes get no bibliography records; repair the file (re-run Phase 1 "
            "for the chapter), then re-run Phase 2",
            file=parsed_file.name,
        )
        return None
    return tag_parsed_notes(data, parsed_file)


def _note_label(n: Dict[str, Any], array_label: str) -> str:
    """The note's own label (Phase 1 records the SOURCE's ``kind`` per note, src/notes); the array
    key is only the fallback for records written before notes carried a kind."""
    kind = n.get("kind")
    return kind if kind in ("footnote", "endnote") else array_label


def _note_id(book: str, stem: str, label: str, number: str, nth: int) -> str:
    """The ``footnote_id`` of the ``nth`` (1-based) note numbered ``number`` in file ``stem``: the
    first numbered one by its number, any repeat or unnumbered one by number + ``#nth``; a repeat
    or a missing number is warned once (``_observe_unnumbered_or_repeated``)."""
    from src.utils.deterministic_ids import footnote_id

    if number and nth == 1:
        return footnote_id(book, stem, number, label)
    _observe_unnumbered_or_repeated(book, stem, number)
    return footnote_id(book, stem, f"{number}#{nth}", label)


def tag_parsed_notes(data: Dict[str, Any], parsed_file: Path) -> List[Dict[str, Any]]:
    """The footnotes/endnotes OF ONE PARSED FILE (``footnote_notes.owned_note_filter``: a chunk file
    keeps only the notes anchored in its own paragraphs), each tagged with its ``_ref_type`` and
    ``_note_id`` (``deterministic_ids.footnote_id`` over the file's stem: the id of the note's
    notes-event sub-event, which every bibliography mention made from the note carries as
    ``NoteSubEventID``). A repeated number of one file gets an occurrence id (``26#2``), a note
    with no number ``#1``, ``#2``, ...: no note is dropped for its number.
    """
    from src.extraction.footnote_notes import file_stem, note_key, owned_note_filter

    book = str(data.get("book") or "")
    stem = file_stem(parsed_file)
    owned = owned_note_filter(data, parsed_file)
    seen: Dict[Tuple[str, str], int] = {}
    notes: List[Dict[str, Any]] = []
    # Accept either key - footnotes (same-page) or endnotes (end-of-chapter).
    for key, array_label in (("footnotes", "footnote"), ("endnotes", "endnote")):
        listed = data.get(key)
        for n in listed if isinstance(listed, list) else []:
            if not isinstance(n, dict) or not owned(n):
                continue
            label = _note_label(n, array_label)
            tagged = {**n, "_ref_type": label}
            if book:
                number = note_key(n.get("number"))
                nth = seen[(label, number)] = seen.get((label, number), 0) + 1
                tagged["_note_id"] = _note_id(book, stem, label, number, nth)
            notes.append(tagged)
    return notes


def _observe_unnumbered_or_repeated(book: str, stem: str, number: str) -> None:
    """OBSERV warning (once per file + number): a note repeats a number of its file or has none."""
    observe_warn_counted(
        "bib",
        "note_number_repeated" if number else "note_without_number",
        key=(book, stem, number),
        note="two notes of this file carry one number (or a note has none): both keep their text, "
        "told apart by occurrence (26#2); check the file's note numbering (a restart inside one "
        "file, or a notes section the parser merged) and re-run Phase 1 if it is wrong",
        book=book[:60],
        file=stem,
        number=number,
    )


# Multi-document citation delimiter. GREEN BOOKS separate distinct documents in a single
# footnote with a SEMICOLON; the COMMA is intra-citation there ("Thorson, former G-3, FUSA,
# 12 Sep 56") and must NOT split. This is corpus-specific: OTHER source families may delimit
# differently (a comma CAN be a document separator elsewhere), so the delimiter is a
# parameter, not a baked-in universal rule — keep green-book semantics as the default and
# override per corpus when that work is done.
_GREENBOOK_DOC_DELIMITER = ";"


def _expand_multidoc_notes(
    notes: List[Dict[str, Any]],
    delimiter: str = _GREENBOOK_DOC_DELIMITER,
) -> List[Dict[str, Any]]:
    """Split notes that cite MULTIPLE documents into one sub-note (CITATION PIECE) per document.

    ``delimiter`` defaults to the green-book semicolon (safe: comma is intra-citation in
    that corpus). Other corpora may pass a different delimiter - do NOT assume comma splits
    universally. Single-document notes pass through unchanged. A piece keeps the note's number,
    url and kind (the footnote it came from stays ONE footnote: its mention says footnote 65, not
    "65b") and says which piece it is in ``piece`` ("a", "b", ...); its text is the piece's own
    words. The split serves bibliography records only: the footnote's notes sub-event keeps the
    whole text (``footnote_notes``).
    """
    out: List[Dict[str, Any]] = []
    for note in notes:
        text = (note.get("text") or "").strip()
        parts = [p.strip() for p in text.split(delimiter) if p.strip()]
        if len(parts) <= 1:
            out.append(note)
            continue
        for i, part in enumerate(parts):
            out.append({**note, "text": part, "piece": chr(ord("a") + i % 26)})
    return out


def piece_reference(number: Any, piece: Any) -> str:
    """The note number a CITATION PIECE is matched by outside the bibliography (a corpus link in a
    note citing several works): the note's number for its first piece, the number plus the piece
    letter for the others ("3", "3b", "3c"). A mention stores both separately
    (``reference_number`` 3, ``piece`` b)."""
    base = str(number if number is not None else "")
    letter = str(piece or "")
    return base + letter if letter and letter != "a" else base


_IBID = re.compile(r"^\s*ibid\b", re.IGNORECASE)


def _is_ibid(text: str) -> bool:
    """True for "Ibid.", "*Ibid.*." or "Ibid., p. 47." (markdown emphasis ignored): a reference to the
    citation(s) of the PREVIOUS footnote."""
    return bool(_IBID.match(re.sub(r"[*_]", "", text or "")))


def _store_ibid(
    material: Dict[str, Any],
    piece: Dict[str, Any],
    prev_works: Optional[List[Dict[str, str]]],
    ctx: Tuple[Path, str, str],
    counts: Dict[str, Any],
) -> List[Dict[str, str]]:
    """Attach an "Ibid." piece to the works of the previous footnote (``prev_works``; None when the
    file has no previous note). One work: the mention is attached to it. SEVERAL works: "Ibid." does
    not say which, so the mention is attached to the FIRST only and marked ``ibid_ambiguous`` (a
    reader sees the guess; attaching to all would assert citations the author may not have made).
    Returns the works the Ibid stands for (a following Ibid resolves through them)."""
    bib_dir, book, chapter = ctx
    if prev_works is None:  # the first note of the file: nothing precedes it (expected)
        counts["ibid_first_in_file"] += 1
        return []
    if not prev_works:
        _observe_ibid_unresolved(book, chapter, piece.get("number"))
        counts["ibid_unresolved"] += 1
        return []
    ambiguous = len(prev_works) > 1
    extra = {"ibid_ambiguous": True} if ambiguous else {}
    _store_one(
        dict(material, citation={"title": prev_works[0]["title"]}, **extra),
        bib_dir,
        book,
        chapter,
        piece,
        counts,
        "ibid_attached",
    )
    counts["ibid_ambiguous" if ambiguous else "ibid_resolved"] += 1
    return prev_works


def _store_piece(
    piece: Dict[str, Any],
    ctx: Tuple[Path, str, str],
    works_so_far: List[Dict[str, str]],
    prev_works: Optional[List[Dict[str, str]]],
    counts: Dict[str, Any],
) -> List[Dict[str, str]]:
    """Store one citation piece of a note; returns the WORKS it cites (``{"title"}`` the record is
    keyed by): its own, or - for an "Ibid." - those of the previous footnote, to whose record the
    piece is attached as one more mention (never a record of its own: the same "Ibid." text of
    different footnotes would otherwise merge into one record, by text, across footnotes).
    """
    bib_dir, book, chapter = ctx
    ibid = _is_ibid(piece.get("text") or "")
    material = _note_to_material(piece, allow_stub=ibid)
    if material is None:  # empty text or bare cross-reference stub
        counts["skipped_stub"] += 1
        return []
    verbatim = material.get("verbatim_reference", "")
    if ibid:
        return _store_ibid(material, piece, prev_works, ctx, counts)
    antecedent_title = _resolve_back_reference(verbatim, works_so_far)
    if antecedent_title:
        # Back-reference: store under the antecedent's title so dedup merges the mention.
        material.setdefault("citation", {})["title"] = antecedent_title
        work = {"title": antecedent_title}
    else:
        # New full citation: remember it for later back-references in this chapter.
        work = {"title": verbatim}  # title falls back to verbatim in store_*
        works_so_far.append(
            {
                "title": verbatim,
                "short": _short_title(verbatim),
                "author": _normalize_title(
                    (material.get("citation") or {}).get("author") or ""
                ),
            }
        )
    _store_one(material, bib_dir, book, chapter, piece, counts)
    return [work]


def _store_one(
    material: Dict[str, Any],
    bib_dir: Path,
    book: str,
    chapter: str,
    note: Dict[str, Any],
    counts: Dict[str, Any],
    counted: str = "stored",
) -> None:
    """Store one material; a failure is counted (one bad citation must not abort the pass)."""
    try:
        if store_bibliography_entry(bib_dir, material, book=book, chapter=chapter):
            counts[counted] += 1
    except Exception as e:  # noqa: BLE001 - one bad citation must not abort the pass
        logger.warning(
            "Deterministic bibliography: store failed for %s fn%s: %s",
            chapter,
            note.get("number"),
            e,
        )
        counts["failed"].append(f"{note.get('number')}:{type(e).__name__}")


def _observe_ibid_unresolved(book: str, chapter: str, number: Any) -> None:
    observe_warn_counted(
        "bib",
        "ibid_unresolved",
        key=(book, chapter),
        note="an 'Ibid.' footnote follows a note that has no citation, so it points at no "
        "bibliography record (left unlinked, not guessed); check the chapter's footnote order "
        "or that the previous note's citation was parsed",
        book=book[:60],
        chapter=chapter,
        first_note=str(number),
    )


def _store_notes(
    notes: List[Dict[str, Any]], bib_dir: Path, book: str, chapter: str
) -> tuple:
    """Store a bibliography record per usable note. Returns (stored, skipped_stub).

    Sequence-aware within the chapter: an "Ibid." (bare, emphasised or with trailing content)
    resolves to the works cited by the PREVIOUS footnote and is attached to their records as a
    mention; a back-reference (op. cit. with trailing content, or a short-title repeat like a
    second 'Irwin Diary.') is resolved to the TITLE of its antecedent full citation earlier in THIS
    chapter and stored under that title, so the existing title-dedup merges it as another mention
    instead of creating a duplicate, unresolvable record. (Per the corpus rule: a shortened
    reference always points to something in the same chapter.)
    """
    counts: Dict[str, Any] = {
        "stored": 0,
        "skipped_stub": 0,
        "ibid_resolved": 0,
        "ibid_ambiguous": 0,
        "ibid_first_in_file": 0,
        "ibid_attached": 0,
        "ibid_unresolved": 0,
        "failed": [],  # "<note number>:<ExceptionType>" per citation that failed to store
    }
    works_so_far: List[Dict[str, str]] = []
    # the works the previous footnote cites (None before the file's first note)
    prev_works: Optional[List[Dict[str, str]]] = None
    for note in notes:
        here: List[Dict[str, str]] = []
        firsts = counts["ibid_first_in_file"]
        for piece in _expand_multidoc_notes([note]):
            here.extend(
                _store_piece(
                    piece, (bib_dir, book, chapter), works_so_far, prev_works, counts
                )
            )
        # an Ibid with nothing before it leaves "nothing before" for the next one (expected)
        leading_ibid = prev_works is None and counts["ibid_first_in_file"] > firsts
        prev_works = None if leading_ibid and not here else here
    failed = counts["failed"]
    if failed:
        observe_error(
            "bib",
            "store_notes_failed",
            note=(
                f"{len(failed)} citation(s) of {chapter} were not stored (no record, so no "
                "provenance for them); see the per-note warnings, fix the cause and re-run "
                "Phase 2 for this chapter"
            ),
            book=book,
            chapter=chapter,
            failed=len(failed),
            stored=counts["stored"],
            first=",".join(failed[:5]),
        )
    observe(
        "bib",
        "footnote_links",
        status="ok",
        book=book,
        chapter=chapter,
        ibid_resolved=counts["ibid_resolved"],
        ibid_ambiguous=counts["ibid_ambiguous"],
        ibid_first_in_file=counts["ibid_first_in_file"],
        ibid_unresolved=counts["ibid_unresolved"],
    )
    return counts["stored"], counts["skipped_stub"]


def _note_provenance(note: Dict[str, Any]) -> Dict[str, Any]:
    """The provenance a parsed note carries (a real ULID only; ``_build_mention`` drops anything
    else): the citing source_section and, when known, the event / sub-event; the footnote it came
    from (``NoteSubEventID``, its sub-event in the notes-event) and, for one of several citations of
    it, which (``piece``)."""
    keys = ("SourceSectionID", "EventID", "Sub-eventID", "piece")
    found = {k: note[k] for k in keys if note.get(k)}
    if note.get("_note_id"):
        found["NoteSubEventID"] = note["_note_id"]
    return found


def _note_to_material(
    note: Dict[str, Any], allow_stub: bool = False
) -> Optional[Dict[str, Any]]:
    """Build a deterministic bibliography material from a parsed footnote/endnote (or one citation
    piece of it: ``piece``).

    Returns ``None`` when the note has no usable text or is a bare cross-reference stub
    (``ibid``/``see n. N``, markdown emphasis ignored) that carries no standalone document
    identity - unless ``allow_stub`` (an "Ibid." the caller attaches to the previous footnote's
    records).
    """
    text = (note.get("text") or "").strip()
    if not text or (not allow_stub and is_stub_citation(text)):
        return None
    # Defense-in-depth: only keep http(s) source URLs — a crafted source doc could inject
    # javascript:/data:/file: URLs that would surface downstream in UI/export.
    url = http_url_or_none(note.get("url")) or ""
    number = note.get("number")
    material = {
        "verbatim_reference": text,
        "reference_type": note.get("_ref_type", "footnote"),
        "reference_number": str(number) if number is not None else "",
        "content_class": "document_reference",
        # Title + alt_title are BOTH left for Grok (the LLM enrichment step): per the
        # agreed design, alt_title is SEMANTIC (expand green-book shorthand -> full,
        # searchable form, resolve names where known) and is therefore Grok's job, NOT a
        # deterministic derivation. The dedup/resolver key falls back to the MENTION
        # verbatim (always present), so a null alt_title here is safe.
        "citation": {"title": "Unknown", "alt_title": None},
        # SOURCE URL = provenance (where the citation TEXT appeared, e.g. the ibiblio
        # hyperwar page) -> carried on the mention. Deliberately NOT `resource_urls`:
        # resource_urls means "where the CITED document is obtainable" (NARA/archive.org),
        # filled by Phase-3 resolution. Putting the source URL in resource_urls would trip
        # the resolver's "has resource_urls -> already resolved" short-circuit and PREVENT
        # NARA resolution. So resource_urls starts EMPTY.
        "source_url": url,
        "resource_urls": [],
    }
    material.update(_note_provenance(note))
    # NO licence here (owner 2026-12-03): a bibliography licence is not inherited from the page
    # that cites the work (a HyperWar volume is public domain; a commercial book it cites is
    # not). Each cited work is judged on its own facts by copyright_calculator in Phase 3.
    return material


# NOTE: alt_title is intentionally NOT derived deterministically. It is a SEMANTIC field
# (expand green-book shorthand -> full searchable title, resolve names) and is set by Grok
# in the Phase-3 enrichment step (_enrich_bib_file). The deterministic pass leaves it None.


def _deterministic_bib_filename(keys: Dict[str, str]) -> str:
    """Stable CANONICAL per-citation filename derived from the match key: ``bib_<16-hex>.json``.
    The same citation always maps to the same canonical name regardless of which Fargate task
    produced it. This is the name RECONCILE collapses to; concurrent WRITERS use
    ``_bib_shard_filename`` (a unique shard) to avoid clobbering each other, and reconcile folds
    the shards into this canonical file. Primary key is the normalized title (= verbatim when
    title='Unknown'), then archive-ref, then author."""
    return f"bib_{_bib_hash(keys)}.json"


def _bib_hash(keys: Dict[str, str]) -> str:
    """16-hex grouping hash for a citation's match key (title -> ref -> author)."""
    primary = keys.get("title") or keys.get("ref") or keys.get("author") or ""
    return hashlib.sha256(primary.encode("utf-8")).hexdigest()[:16]


def _bib_shard_filename(keys: Dict[str, str]) -> str:
    """Unique per-WRITER shard filename ``bib_<hash>__<writer_id>.json``. The ``<hash>`` groups
    the shard with every other write of the same citation; the ``<writer_id>`` suffix is stable
    for the lifetime of THIS task/process (ECS task id, else a per-process ULID) so two
    concurrent Fargate tasks — which share the single ``output/bibliography/`` S3 prefix — NEVER
    write the same key (an additive last-writer-wins S3 sync cannot drop a mention), while
    repeated writes of the SAME citation WITHIN one task resolve to the SAME shard and union in
    place. ``reconcile_bibliography_dir`` later groups shards by ``<hash>`` and collapses them to
    the canonical ``bib_<hash>.json``."""
    return f"bib_{_bib_hash(keys)}__{_writer_id()}.json"


def _writer_id() -> str:
    """Stable identifier for the current writer (task/process). Memoized so every write in this
    process shares one shard suffix. Prefers the Fargate ECS task id; falls back to a ULID
    generated once per process."""
    global _WRITER_ID
    if _WRITER_ID is None:
        _WRITER_ID = os.environ.get("ECS_TASK_ID") or new_ulid()
    return _WRITER_ID


def _hash_from_bib_filename(name: str) -> Optional[str]:
    """Extract the grouping ``<hash>`` from a canonical ``bib_<hash>.json`` or a shard
    ``bib_<hash>__<ulid>.json`` filename. Returns None for non-conforming names (e.g. legacy
    random-ULID files), which reconcile then groups by recomputed match key instead."""
    m = re.match(r"^bib_([0-9a-f]{16})(?:__[^.]+)?\.json$", name)
    return m.group(1) if m else None


def _slugify(title: str) -> str:
    """Convert title to filename slug."""
    slug = re.sub(r"[^\w\s-]", "", title.lower().strip())
    slug = re.sub(r"[\s-]+", "_", slug)
    return slug[:80]


def _normalize_title(title: str) -> str:
    """Normalize title for matching: the citation's DOCUMENT identity (``_document_key``),
    lower-cased with punctuation runs collapsed."""
    title = _document_key(title).lower().strip()
    title = re.sub(r"[,.:;'\"\-]+", " ", title)
    return re.sub(r"\s+", " ", title).strip()


# --- citation -> document identity -----------------------------------------------------------
# Owner decision (2026-11-07): "116th Inf S-3 Jnl should be one record, with multiple citations".
# A periodic record (unit journal, German KTB war diary, log) is ONE document; the date of the
# entry cited ("6 Jun 44", "27 Jan and 9 Jun 44") belongs to the CITATION (the mention keeps the
# full verbatim), not to the document's identity. For other documents (an interview "31 May 47")
# the date IS identity and is kept. Pages ("p. 81", "pp. 275ff.") are always citation detail,
# and "See" / "cf." are citing cues.
_CITE_CUE = re.compile(r"^(?:see\s+also|see|cf\.?|also)\s+", re.IGNORECASE)
_PAGES = re.compile(
    r"[,;]?\s{0,3}\bpp?\.\s{0,3}[0-9ivxlc]{1,8}(?:\s{0,3}[-–]\s{0,3}[0-9]{1,6})?(?:\s{0,3}ff)?"
    r"\.?\s{0,3}$",
    re.IGNORECASE,
)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
    r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)(?![a-z])\.?"
)  # explicit names: "Marine", "Junction", "Decoy" are not months
_ORD = r"(?:st|nd|rd|th)?"
# "6 Jun", "6th June", "6-7 Jun" (a day range)
_DAY_MONTH = (
    rf"\d{{1,2}}{_ORD}(?:\s{{0,3}}[-–]\s{{0,3}}\d{{1,2}}{_ORD})?\s{{1,3}}{_MONTH}"
)
# separators between dated entries: "27 Jan and 9 Jun", "6, 7 Jun", "30 May-1 Jun"
_DATE_SEP = r"(?:\s{0,3}[,–-]\s{0,3}|\s{1,3}and\s{1,3})"
_ENTRY_DATE = re.compile(
    # (?<![^\s,;]): the date starts after whitespace / a separator, never inside an identifier
    # ("KTB 1.I.-30.VI.44, 6 Jun 44": the "44" of the period is not a day of the entry date).
    # The year is optional ("Jnl, 6 Jun").
    rf"[,;]?\s{{0,3}}(?<![^\s,;])(?:\d{{1,2}}{_ORD}{_DATE_SEP}){{0,3}}{_DAY_MONTH}"
    rf"(?:{_DATE_SEP}{_DAY_MONTH}){{0,10}}(?:\s{{1,3}}\d{{1,4}})?[.,;]?\s{{0,3}}$",
    re.IGNORECASE,
)
# US order: "June 6, 1944", "Jun 6th"
_ENTRY_DATE_US = re.compile(
    rf"[,;]?\s{{0,3}}(?<![^\s,;]){_MONTH}\s{{1,3}}\d{{1,2}}{_ORD}"
    rf"(?:\s{{0,3}},?\s{{0,3}}\d{{2,4}})?[.,;]?\s{{0,3}}$",
    re.IGNORECASE,
)
# Periodic records whose cited DATE is an entry, not the document's identity. Not the generic
# "journal": "Journal of Modern History, 14 Mar 1944" is an issue whose date identifies it.
_PERIODIC_RECORD = re.compile(r"\b(?:ktb|jnl|diary|tagebuch|log)\b", re.IGNORECASE)
_CITE_NOISE = frozenset({"see", "cf", "also", "the", "a", "an"})


def _document_key(citation_text: str) -> str:
    """The DOCUMENT a citation names: markdown emphasis, citing cues, trailing pages and - for a
    periodic record - the trailing entry date removed. "*Seventh Army, KTB 1.I.-30.VI.44,* 6 Jun
    44." -> "Seventh Army, KTB 1.I.-30.VI.44"; "See First Army G-3 Jnl." -> "First Army G-3 Jnl".
    """
    text = (citation_text or "").replace("*", " ")
    text = _CITE_CUE.sub("", re.sub(r"\s+", " ", text).strip())
    for _ in range(3):  # "KTB ..., 6 Jun 44, p. 3": strip in any order
        before = text
        text = _PAGES.sub("", text).strip()
        if _PERIODIC_RECORD.search(text):
            text = _ENTRY_DATE.sub("", text).strip()
            text = _ENTRY_DATE_US.sub("", text).strip()
        if text == before:
            break
    return text.rstrip(" ,;.") or (citation_text or "")


_VOLUME_WORDS = frozenset(
    {"vol", "volume", "part", "pt", "book", "bk", "no", "series", "annex"}
)
# a volume NUMBER (Roman or Arabic) - "Book of the Dead" has no volume identifier
_VOLUME_NUMBER = re.compile(
    r"(?=[ivxlc\d])(?:c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})|\d{1,4}[a-z]{0,2})"
)


def _identifiers(normalized: str) -> set:
    """Document identifiers in a normalized key: the digit-bearing tokens (B-432, S-3, 116th,
    1.I.-30.VI.44, 1939) plus the word after a volume/part marker ("vol iii" -> "vol iii"), so
    Roman-numeral volumes are told apart."""
    tokens = normalized.split()
    ids = {t for t in tokens if any(c.isdigit() for c in t)}
    for word, nxt in zip(tokens, tokens[1:]):
        if word in _VOLUME_WORDS and _VOLUME_NUMBER.fullmatch(nxt):
            ids.add(f"{word} {nxt}")
    return ids


def _same_document(a: str, b: str) -> bool:
    """Whether two normalized citation keys name the same document. Fuzzy similarity alone
    merged "*Seventh Army*, KTB ..." into "*Fifteenth Army*, KTB ..." (0.897) and would merge
    MS # B-432 / B-433. So, beyond >=0.85 similarity: the identifying START must match (the owner's
    start-of-name rule, src/utils/name_start) and the document identifiers must be IDENTICAL (a
    different manuscript / journal / volume number is a different document; "Vol III" and an
    untagged title are not assumed to be the same work)."""
    from difflib import SequenceMatcher

    from src.utils.name_start import starts_match

    if a == b:
        return True
    if not starts_match(a, b, _CITE_NOISE):
        return False
    if _identifiers(a) != _identifiers(b):
        return False
    return SequenceMatcher(None, a, b).ratio() >= 0.85


def _normalize_ref(ref: str) -> str:
    """Normalize an archive reference number (NARA RG/entry/box etc.) for exact
    matching — strip case, punctuation-runs, and whitespace."""
    ref = (ref or "").lower().strip()
    ref = re.sub(r"[.,;:#]+", " ", ref)
    return re.sub(r"\s+", " ", ref).strip()


def _author_key(citation: Dict[str, Any]) -> str:
    """Build a normalized author key from citation.author (an array of strings)."""
    authors = citation.get("author") or []
    if isinstance(authors, str):
        authors = [authors]
    joined = " ".join(a for a in authors if a)
    joined = re.sub(r"[,.;:'\"\-]+", " ", joined.lower())
    return re.sub(r"\s+", " ", joined).strip()


def _match_keys(material_or_entry: Dict[str, Any], title: str) -> Dict[str, str]:
    """Extract the dedup match keys for a bibliography material/entry, in fallback
    priority: title (primary) -> archive_reference_number -> author (operator spec).
    Returns {'title', 'ref', 'author'} (empty strings when absent)."""
    citation = material_or_entry.get("citation") or {}
    ref = material_or_entry.get("archive_reference_number") or citation.get(
        "archive_reference_number", ""
    )
    return {
        "title": _normalize_title(title),
        "ref": _normalize_ref(ref or ""),
        "author": _author_key(citation),
    }


def _load_index(bib_dir: Path) -> Dict[str, Dict[str, str]]:
    """Load the multi-key bibliography index. Structure:
    {'titles': {norm_title: id}, 'refs': {norm_ref: id}, 'authors': {author: id}}.
    Back-compat: a legacy flat {norm_title: filename} index is read as 'titles'. An unreadable
    index raises (``load_json_index``): an empty one would duplicate every citation."""
    from src.extraction._entity_common import load_json_index

    raw = load_json_index(bib_dir / "index.json", "bibliography")
    if raw and not any(k in raw for k in ("titles", "refs", "authors")):
        return {"titles": raw, "refs": {}, "authors": {}}  # legacy flat
    return {
        "titles": raw.get("titles", {}),
        "refs": raw.get("refs", {}),
        "authors": raw.get("authors", {}),
    }


def _save_index(bib_dir: Path, index: Dict[str, Dict[str, str]]) -> None:
    """Save the multi-key bibliography index (rebuilt by reconcile, so it replaces the old one),
    under the file lock like every index writer."""
    from src.utils.file_lock import locked_json

    with locked_json(bib_dir / "index.json") as (_, save):
        save(index)


def _find_match(
    keys: Dict[str, str], index: Dict[str, Dict[str, str]]
) -> Optional[str]:
    """Find an existing entry, title-focused with fallback to archive-ref then
    author (operator spec). Returns the mapped filename/id or None.

    1. TITLE: exact normalized, then 0.85 fuzzy.
    2. ARCHIVE REF: exact normalized match (a NARA reference uniquely identifies a
       source even when the title string differs).
    3. AUTHOR: exact normalized author-key match (weak — same author+work cited
       with a divergent title)."""

    titles = index.get("titles", {})
    norm = keys.get("title", "")
    if norm and norm in titles:
        return titles[norm]
    if norm:
        for existing_title, ref in titles.items():
            if _same_document(norm, existing_title):
                return ref
    ref_key = keys.get("ref", "")
    if ref_key and ref_key in index.get("refs", {}):
        return index["refs"][ref_key]
    author = keys.get("author", "")
    if author and author in index.get("authors", {}):
        return index["authors"][author]
    return None


def _index_entry(
    index: Dict[str, Dict[str, str]], keys: Dict[str, str], value: str
) -> None:
    """Register an entry's keys (title/ref/author) -> value in the multi-key index."""
    if keys.get("title"):
        index.setdefault("titles", {})[keys["title"]] = value
    if keys.get("ref"):
        index.setdefault("refs", {})[keys["ref"]] = value
    if keys.get("author"):
        index.setdefault("authors", {})[keys["author"]] = value


def _note_flags(material: Dict[str, Any]) -> Dict[str, Any]:
    """The mention fields a footnote's citation adds: which of its citations it is (``piece``: a, b,
    ...) and ``ibid_ambiguous`` (an "Ibid." after a note of several works: the first work guessed).
    """
    flags: Dict[str, Any] = {}
    if material.get("piece"):
        flags["piece"] = str(material["piece"])
    if material.get("ibid_ambiguous"):
        flags["ibid_ambiguous"] = True
    return flags


def _build_mention(
    material: Dict[str, Any],
    book: str,
    chapter: str,
) -> Dict[str, Any]:
    """Build a mention entry from a supplemental material."""
    mention = {
        "book": book,
        "chapter": chapter,
        "reference_type": material.get("reference_type", ""),
        "reference_number": material.get("reference_number", ""),
        "verbatim_reference": material.get("verbatim_reference", ""),
    }
    if (
        book
    ):  # provenance back to the citing book (its slug is immutable: BookID is stable)
        mention["BookID"] = book_id(book)
    # EventID/Sub-eventID are NON-nullable ULIDs but OPTIONAL in the mention schema. Only
    # attach them when the material carries a real 26-char ULID — never "" (which would fail
    # the pattern and block the whole bibliography write).
    import re as _re

    from src.schemas import ULID_PATTERN as _ULID  # single ULID source

    for idf in ("EventID", "Sub-eventID", "SourceSectionID", "NoteSubEventID"):
        val = material.get(idf)
        if isinstance(val, str) and _re.match(_ULID, val):
            mention[idf] = val
    mention.update(_note_flags(material))
    # Add page/volume from citation if present
    citation = material.get("citation") or {}
    if citation.get("pages"):
        mention["pages"] = citation["pages"]
    if citation.get("volume"):
        mention["volume"] = citation["volume"]
    # Provenance: the SOURCE URL where the citation TEXT appeared (e.g. the ibiblio
    # hyperwar page). Distinct from the entry's `resource_urls` (where the CITED document
    # is obtainable — filled by Phase-3 resolution). Kept on the mention so it does not
    # trip the resolver's "has resource_urls -> already resolved" short-circuit.
    if material.get("source_url"):
        mention["source_url"] = material["source_url"]
    return mention


def _derive_bib_title(citation: Dict[str, Any], material: Dict[str, Any]) -> str:
    """Best available title for a bibliography record (A000 fix).

    Published works resolve to a real ``citation.title``. UNPUBLISHED archival/military citations
    (interviews, letters, German MS studies, corps memoranda) have no clean title — their identity
    lives in ``alt_title`` or the mention's ``verbatim_reference``. Promote the first non-empty,
    non-"Unknown" of: citation.title -> citation.alt_title -> material.verbatim_reference. Returns
    "Unknown" only when nothing usable exists. Pure/idempotent so it can both build new records and
    backfill existing ones in place.
    """
    for cand in (
        citation.get("title"),
        citation.get("alt_title"),
        material.get("verbatim_reference"),
    ):
        c = str(cand).strip() if cand is not None else ""
        if c and c != "Unknown":
            return c
    return "Unknown"


def clean_archive_reference(value: Any) -> Optional[str]:
    """An archive reference as text, or None: the LLM / a stringified None writes "None" / "null"
    for "no reference", which is not one."""
    text = str(value).strip() if value is not None else ""
    return None if text.casefold() in ("", "none", "null", "n/a") else text


def _build_bib_entry(material: Dict[str, Any]) -> Dict[str, Any]:
    """Build a new bibliography entry from a material. Its ``BibliographyID`` is derived from the
    same match key that names its file, so rebuilding the entry (each batch round, each task)
    gives the same id."""
    citation = material.get("citation") or {}
    title = _derive_bib_title(citation, material)
    return {
        "BibliographyID": bibliography_id(_bib_hash(_match_keys(material, title))),
        "title": title,
        "alt_title": citation.get("alt_title"),
        "citation": citation,
        "availability": material.get("availability", "unknown"),
        "resource_urls": material.get("resource_urls", []),
        "archive_reference_number": clean_archive_reference(
            material.get("archive_reference_number")
        ),
        "archive_physical_address": material.get("archive_physical_address"),
        "license": material.get("license", "unknown"),
        "license_notes": material.get("license_notes"),
        # the rule's mark only (copyright_calculator.apply_license); anything else is not ours
        "license_origin": (
            "rule" if material.get("license_origin") == "rule" else None
        ),
        "copyright_status": material.get("copyright_status"),
        "mentions": [],
    }


def backfill_bib_titles(bib_dir: Path) -> tuple:
    """Backfill titles on EXISTING bibliography records in place (A000 repair).

    Reuses the exact same :func:`_derive_bib_title` as the write path, so repaired records are
    identical to freshly-extracted ones. For each ``bib_*.json`` whose top-level ``title`` is
    missing/"Unknown", recompute from its ``citation`` + the first mention's ``verbatim_reference``
    (stored records keep the verbatim on the mention). Writes only when the title actually changes.
    Returns ``(scanned, fixed)``. Fail-safe per file.
    """
    import glob as _glob

    scanned = fixed = 0
    for f in _glob.glob(str(bib_dir / "*.json")):
        name = Path(f).name
        if not name.startswith("bib_"):
            continue
        scanned_inc, fixed_inc = _backfill_one_bib_file(f)
        scanned += scanned_inc
        fixed += fixed_inc
    observe(
        "bib",
        "title_backfill",
        status="ok",
        scanned=scanned,
        fixed=fixed,
    )
    return scanned, fixed


def _backfill_one_bib_file(f: str) -> tuple:
    """Backfill the title of one bib record file. Returns (scanned_inc, fixed_inc).

    Mirrors the original inline body exactly: ``scanned`` is counted once the record parses
    as a dict; ``fixed`` only when the title actually changes (and the record is rewritten).
    Fail-safe per file.
    """
    scanned = fixed = 0
    try:
        rec = load_record(Path(f), "bibliography")  # corrupt: alerted once per file
        if not isinstance(rec, dict):
            return scanned, fixed
        scanned += 1
        cur = rec.get("title")
        if cur and cur != "Unknown":
            return scanned, fixed  # already has a real title
        fixed += _repair_bib_title(f, rec, cur)
    except Exception as e:  # noqa: BLE001 - per-file best-effort
        observe_error(
            "bibliography",
            "title_backfill_failed",
            note="a bibliography record could not be read or rewritten while backfilling its "
            "title; check the file (disk, permissions, JSON) and re-run the backfill",
            file=os.path.basename(f),
            error=type(e).__name__,
            detail=str(e)[:200],
        )
    return scanned, fixed


def _repair_bib_title(f: str, rec: Dict[str, Any], cur: Any) -> int:
    """Recompute a bib record's title from its citation + first mention; rewrite in place
    when it actually changes. Returns 1 if the record was rewritten, else 0."""
    citation = rec.get("citation") or {}
    mention = (rec.get("mentions") or [{}])[0] or {}
    material = {"verbatim_reference": mention.get("verbatim_reference")}
    new_title = _derive_bib_title(citation, material)
    if not new_title or new_title in ("Unknown", cur):
        return 0
    return _set_title_locked(f, new_title)


def _set_title_locked(f: str, new_title: str) -> int:
    """Set the title under the record lock, re-reading first and changing ONLY the title fields,
    so a concurrent writer's change survives; the schema guard refuses an invalid record.
    Returns 1 when written."""
    from src.utils.file_lock import locked_json

    with locked_json(Path(f)) as (fresh, save):
        if not isinstance(fresh, dict) or fresh.get("title") not in (
            None,
            "",
            "Unknown",
        ):
            return 0  # changed meanwhile: nothing left to repair
        fresh["title"] = new_title
        fcit = fresh.get("citation") or {}
        if not fcit.get("title") or fcit.get("title") == "Unknown":
            fcit["title"] = new_title
            fresh["citation"] = fcit
        return 1 if save(fresh) else 0


def _has_mention(mentions: List[Dict], mention: Dict) -> bool:
    """Check if a mention already exists: the same citation (entity_records.citation_identity -
    same note; an unnumbered note by its quoted text, so distinct unnumbered notes are kept).
    """
    key = citation_identity(mention)
    return any(citation_identity(m) == key for m in mentions if isinstance(m, dict))


def _stamp_known_mention(mentions: List[Dict], mention: Dict) -> bool:
    """Give the already-stored copy of ``mention`` its BookID when it predates the field (records
    written before schema 2.39). True when a mention was changed (the shard must be rewritten).
    """
    bid = mention.get("BookID")
    if not bid:
        return False
    key = citation_identity(mention)
    changed = False
    for m in mentions:
        if isinstance(m, dict) and citation_identity(m) == key and not m.get("BookID"):
            if m.get("book") == mention.get("book"):
                m["BookID"] = bid
                changed = True
    return changed


def _append_mention_to_shard(
    shard_path: Path, bib_data: Dict[str, Any], mention: Dict[str, Any]
) -> Optional[str]:
    """Add ``mention`` to an existing shard without losing a concurrent writer's mention and
    without duplicating one: the duplicate check (same citation identity) and the append both run
    on the shard's FRESH content under the file lock (``locked_json``), so two threads adding the
    same citation store it once while different mentions both survive. ``bib_data`` is refreshed
    from what was saved. Returns the BibliographyID, or None when the schema guard refused the
    write (alerted centrally).
    """
    from src.utils.file_lock import locked_json

    with locked_json(Path(shard_path)) as (fresh, save):
        if not isinstance(fresh, dict) or not fresh:
            fresh = bib_data  # shard vanished/unreadable: write what we hold
        mentions = fresh.setdefault("mentions", [])
        dirty = _stamp_known_mention(mentions, mention)
        if not _has_mention(mentions, mention):
            mentions.append(mention)
            dirty = True
        if dirty and not save(fresh):
            return None
        bib_data.clear()
        bib_data.update(fresh)
    return bib_data.get("BibliographyID")


def store_bibliography_entry(
    bib_dir: Path,
    material: Dict[str, Any],
    book: str,
    chapter: str,
) -> Optional[str]:
    """Store a document reference, deduplicating by title.

    Dynamo-backed when the entity store is available (G3 / spec §3.3): the
    title index + entries live in DynamoEntityStore with atomic version-conditional
    writes, so concurrent books adding references are race-safe across Fargate
    hosts (the old flock-guarded S3 JSON writes were per-host = NOT safe) AND
    Phase 2 no longer bulk-downloads the 13,566-file bibliography dir. Falls back
    to the local-file implementation when no store (local/test mode).

    Returns the BibliographyID of the stored/updated entry, or None on error.
    """
    citation = material.get("citation") or {}
    title = _derive_bib_title(citation, material)
    mention = _build_mention(material, book, chapter)

    keys = _match_keys(material, title)

    # --- S3-authoritative file write (DynamoDB entity store removed) ---
    bib_dir.mkdir(parents=True, exist_ok=True)
    from src.utils.file_lock import write_json_with_lock

    # CONCURRENT-SAFE SHARDED WRITE (scoped reads): the single ``output/bibliography/`` S3
    # prefix is shared by all concurrently-running per-book Fargate tasks, so a writer must
    # NOT touch a filename another task could also write — an additive last-writer-wins S3
    # sync would otherwise silently drop the loser's mention. Each task therefore writes to
    # its OWN shard ``bib_<hash>__<writer_id>.json`` (writer_id = this task/process). The
    # ``<hash>`` groups the shard with every other write of the same citation; reconcile folds
    # all shards into the canonical ``bib_<hash>.json``, unioning mentions. Because the shard
    # is per-writer-stable, the write path never needs the whole (13k+ file) dir — only its own
    # shard — so Phase 2 can skip the bulk bibliography download. In-task same-citation mentions
    # union into the one local shard here; cross-task union happens in the full-corpus reconcile.
    shard_name = _bib_shard_filename(keys)
    shard_path = bib_dir / shard_name
    if shard_path.exists():
        bib_data = load_record(
            shard_path, "bibliography"
        )  # corrupt: alerted once per file
        if bib_data is None:
            return None  # left as it is (never rewritten): the book is held at the end of the run
        return _append_mention_to_shard(shard_path, bib_data, mention)

    bib_data = _build_bib_entry(material)
    bib_data["mentions"].append(mention)
    if not write_json_with_lock(shard_path, bib_data, entity="bibliography"):
        return None  # refused by the schema guard (alerted centrally): no shard, no id
    logger.debug("New bibliography shard: %s", shard_name)
    return bib_data["BibliographyID"]


def citation_key(d: Dict[str, Any]) -> str:
    """Dedup key: verbatim text, else alt_title, else author|title (lowercased).

    Deterministic bibliography records (source-url split) store the verbatim on the
    MENTION with top-level verbatim_reference=None and title='Unknown' — so without the
    mention/alt_title fallback EVERY such record keys to '|unknown' and 15/16 wrongly
    collapse in the resolver dedup (only one ever reaches NARA)."""
    cit = d.get("citation") or {}
    verbatim = _stripped_verbatim(d, cit)
    return (
        verbatim
        or str(cit.get("alt_title") or "").strip()
        or f"{cit.get('author', '')}|{cit.get('title', '')}".strip()
    ).lower()


def _stripped_verbatim(d: Dict[str, Any], cit: Dict[str, Any]) -> str:
    """Stripped verbatim text for the dedup key: top-level verbatim_reference / citation.verbatim,
    else the first non-empty mention verbatim_reference, else ""."""
    verbatim = str(d.get("verbatim_reference") or cit.get("verbatim") or "").strip()
    if verbatim:
        return verbatim
    for m in d.get("mentions") or []:
        mv = str(m.get("verbatim_reference") or "").strip()
        if mv:
            return mv
    return ""


def _store_pointers(id_aliases: Any, survivor: str, wanted: List[str]) -> int:
    """Point every id in ``wanted`` at ``survivor``; returns how many failed. Ids with no pointer
    yet go first, so an id absorbed earlier (A -> S1) is checked after its old survivor's own
    pointer (S1 -> survivor) exists and its chain already leads here."""
    end = id_aliases.resolve("bibliography", survivor)
    ends = {o: id_aliases.resolve("bibliography", o) for o in wanted}
    # an id whose chain already ends where the survivor's does needs nothing (a re-run: one read)
    todo = [o for o in wanted if end is None or ends[o] != end]
    fresh = [o for o in todo if ends[o] == o]
    rest = [o for o in todo if o not in fresh]
    failed = 0
    for o in fresh + rest:
        failed += not id_aliases.record("bibliography", o, survivor, "bib_reconcile")
    return failed


def record_merge_pointers(bib_dir: Path) -> bool:
    """Store a pointer (``src/utils/id_aliases``) from every BibliographyID a record absorbed
    (``merged_from``) to that record. Returns False when any could not be stored, or a record could
    not be read (it may be a survivor): then the merged-away files must not be deleted yet (the
    next run combines them again and retries)."""
    from src.utils import id_aliases
    from src.utils.observe import observe_error

    ok = stored = unreadable = 0
    for f in sorted(Path(bib_dir).glob("bib_*.json")):
        try:
            rec = read_json(f, default=None, on_corrupt=RAISE)
        except (OSError, ValueError, RecursionError):
            unreadable += 1
            observe_error(  # per file; rate-limited per scope.event, the summary below has the count
                "bib",
                "merge_pointers_unreadable",
                file=f.name,
                note="a bibliography record could not be read, so merged-away records are kept "
                "this run; fix it (restore its previous S3 version) or remove it, then re-run "
                "the reconcile",
            )
            continue
        absorbed = rec.get("merged_from") if isinstance(rec, dict) else None
        survivor = str(rec.get("BibliographyID") or "") if isinstance(rec, dict) else ""
        wanted = (
            [str(o) for o in absorbed]
            if isinstance(absorbed, list) and survivor
            else []
        )
        stored += len(wanted)
        ok += len(wanted) - _store_pointers(id_aliases, survivor, wanted)
    observe(
        "bib",
        "merge_pointers",
        status="ok",
        stored=ok,
        failed=(stored - ok),
        unreadable=unreadable,
    )
    return ok == stored and not unreadable


def _merge_bib_records(
    records: List[Dict[str, Any]], keep_id: Optional[str] = None
) -> Dict[str, Any]:
    """Merge records that share a match key into one: union mentions (entity_records
    .citation_identity), and prefer the most-enriched base fields (a real title over 'Unknown', non-empty
    alt_title/author/resource_urls). Deterministic: records sorted by BibliographyID so the
    outcome is stable regardless of listing order. ``keep_id`` is the id the result keeps (see
    ``_survivor_bib_id``); every other id goes to ``merged_from``."""
    records = sorted(records, key=lambda r: str(r.get("BibliographyID") or ""))
    base = dict(records[0])
    if keep_id:
        base["BibliographyID"] = keep_id
    merged_mentions: List[Dict[str, Any]] = []
    for rec in records:
        _merge_bib_fields(base, rec)
        merge_mentions(merged_mentions, rec.get("mentions"), citation_identity)
    base["mentions"] = merged_mentions
    _keep_manual_label(base, records)
    _note_merged_from(base, records)
    _align_alt_title(base)
    _align_citation_title(base)
    return base


def _keep_manual_label(base: Dict[str, Any], records: List[Dict[str, Any]]) -> None:
    """D8/D9: a sourcing label a person set survives the merge (a derived one is re-derived by
    Phase 3). Two different manual labels: the first is kept and the conflict alerted.
    """
    manual = [
        r["source_label"]
        for r in records
        if isinstance(r.get("source_label"), dict)
        and r["source_label"].get("method") == "manual"
    ]
    if not manual:
        return
    base["source_label"] = manual[0]
    if any(m.get("label") != manual[0].get("label") for m in manual[1:]):
        observe_warn(
            "bibliography",
            "manual_label_conflict",
            note="merged bibliography records carried different manual sourcing labels; the "
            "first was kept: check the record and set the right source_label by hand",
            BibliographyID=str(base.get("BibliographyID") or ""),
            labels=",".join(str(m.get("label")) for m in manual),
        )


def _note_merged_from(base: Dict[str, Any], records: List[Dict[str, Any]]) -> None:
    """Record on the surviving record every BibliographyID it absorbed (and those they had absorbed),
    so a reference to an absorbed id still finds its record: the merge's provenance. Each citing
    source keeps its own provenance on its mention."""
    own = str(base.get("BibliographyID") or "")
    absorbed = {
        str(i)
        for rec in records
        for i in [rec.get("BibliographyID"), *(rec.get("merged_from") or [])]
        # only a valid ULID can be referenced (the write guard repairs any other primary key)
        if isinstance(i, str) and ULID_REGEX.match(i) and i != own
    }
    if absorbed:
        base["merged_from"] = sorted(absorbed)


def _align_alt_title(rec: Dict[str, Any]) -> None:
    """Make the two copies of alt_title agree (the citation's wins, else the top level's): a
    record whose copies differ is rejected by the write guard, and its merge is lost."""
    raw = rec.get("citation")
    citation: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    if rec.get("alt_title") == citation.get("alt_title"):
        return
    from src.utils.entity_records import set_alt_title

    rec["citation"] = dict(citation)
    set_alt_title(rec, citation.get("alt_title") or rec.get("alt_title"))


def _merge_titles(base: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """A real title over "Unknown", and an alt_title when the base has none."""
    if base.get("title", "Unknown") in ("", "Unknown") and rec.get("title") not in (
        "",
        "Unknown",
        None,
    ):
        base["title"] = rec["title"]
    if not base.get("alt_title") and rec.get("alt_title"):
        from src.utils.entity_records import set_alt_title

        base["citation"] = dict(base.get("citation") or {})  # never alias the shard's
        set_alt_title(base, rec["alt_title"])  # both copies: the guard rejects a drift


# the licence determination: written together by one decision, so taken together
_LICENCE_FIELDS = ("license", "license_notes", "license_origin", "copyright_status")
# decided together: how the record's group was found goes with the group
_GROUP_FIELDS = ("record_group", "record_group_source")
# a nested block taken from one record (the furthest along), the other's filling what it lacks
_BLOCK_FIELDS = ("source_qualification", "held_in_corpus")


def _blank(value: Any) -> bool:
    """No information: absent, empty or the "Unknown" placeholder."""
    return value in (None, "", [], {}, "Unknown")


def _union_by(mine: Any, theirs: Any, identity) -> List[Any]:
    """``mine`` then each of ``theirs`` whose identity is not held yet (order kept)."""
    out = list(mine) if isinstance(mine, list) else []
    seen = {identity(x) for x in out}
    for item in theirs if isinstance(theirs, list) else []:
        if identity(item) not in seen:
            out.append(item)
            seen.add(identity(item))
    return out


def _item_identity(item: Any) -> str:
    return json.dumps(item, sort_keys=True, default=str)


def _merge_blocks(base: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """Field by field, never dropping what only one record holds: the citation block, the licence
    block (license, license_notes, license_origin, copyright_status), the record group and the
    nested blocks come from the record furthest along in resolution (the base on a tie), the
    other filling what it lacks; editions and copy_issues are unions."""
    ahead, behind = (
        (rec, base) if _resolution_rank(rec) > _resolution_rank(base) else (base, rec)
    )
    _merge_nested(base, "citation", ahead.get("citation"), behind.get("citation"))
    for group in (_LICENCE_FIELDS, _GROUP_FIELDS):
        src = ahead if any(ahead.get(k) for k in group) else behind
        # every key of the group from ONE record: a key it lacks is dropped, never kept
        # from the other record's (different) determination
        for k in group:
            if src.get(k) is None:
                base.pop(k, None)
            else:
                base[k] = src[k]
    for key in _BLOCK_FIELDS:
        _merge_nested(base, key, ahead.get(key), behind.get(key))
    for key in ("editions", "copy_issues"):
        union = _union_by(ahead.get(key), behind.get(key), _item_identity)
        if union:
            base[key] = union


def _fill_blanks(one: Dict[str, Any], two: Dict[str, Any]) -> Dict[str, Any]:
    """``one`` with each blank field filled from ``two`` (a field is never dropped)."""
    out = dict(one)
    out.update({k: v for k, v in two.items() if _blank(out.get(k)) and not _blank(v)})
    return out


def _merge_nested(base: Dict[str, Any], key: str, one: Any, two: Any) -> None:
    """A nested block: ``one`` (furthest along) wins, ``two`` fills the fields it lacks."""
    if isinstance(one, dict) and isinstance(two, dict):
        base[key] = _fill_blanks(one, two)
    elif one is not None or two is not None:
        base[key] = one if one is not None else two


def _align_citation_title(rec: Dict[str, Any]) -> None:
    """The citation's title is the record's real title, never "Unknown" beside a real one."""
    citation = rec.get("citation")
    if not isinstance(citation, dict) or _blank(rec.get("title")):
        return
    if _blank(citation.get("title")):
        rec["citation"] = {**citation, "title": rec["title"]}


def _merge_bib_fields(base: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """Prefer the most-enriched base fields from ``rec``: a real title, an archive reference,
    every copy, and the furthest resolution state."""
    _merge_titles(base, rec)
    _merge_blocks(base, rec)
    if not clean_archive_reference(
        base.get("archive_reference_number")
    ) and clean_archive_reference(rec.get("archive_reference_number")):
        base["archive_reference_number"] = clean_archive_reference(
            rec["archive_reference_number"]
        )
    _merge_copies(base, rec)
    if _resolution_rank(rec) > _resolution_rank(base):
        # as a unit: a stale field of the other record never mixes in
        base.update({k: rec.get(k) for k in _RESOLUTION_FIELDS})


# how far a record's own search got: a merge keeps the furthest (a resolved record's status,
# source and downloaded file must not be lost under a not-found survivor)
_RESOLUTION_ORDER = (
    None,
    "unresolved",
    "not_found",
    "pending",
    "reference_identified",
    "held_unprocessed",
    "resolved",
)
_RESOLUTION_FIELDS = (
    "search_status",
    "search_source",
    "availability",
    "download_status",
    "download_path",
)


def _resolution_rank(rec: Dict[str, Any]) -> int:
    status = rec.get("search_status")
    return _RESOLUTION_ORDER.index(status) if status in _RESOLUTION_ORDER else 0


def _findings(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    found = (rec.get("source_metadata") or {}).get("findings")
    return [f for f in found if isinstance(f, dict)] if isinstance(found, list) else []


def _merge_copies(base: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """Every copy URL of both records (order kept, no repeats), and both records' approved
    findings, so an approval on either holds for the combined record."""
    urls = list(base.get("resource_urls") or [])
    urls += [u for u in rec.get("resource_urls") or [] if u not in urls]
    if urls:
        base["resource_urls"] = urls
    _merge_findings(base, rec)


def _merge_findings(base: Dict[str, Any], rec: Dict[str, Any]) -> None:
    """Add ``rec``'s findings the base does not hold yet (by URL)."""
    theirs = _findings(rec)
    if not theirs:
        return
    mine = _findings(base)
    seen = {f.get("url") for f in mine}
    meta = dict(base.get("source_metadata") or {})
    meta["findings"] = mine + [f for f in theirs if f.get("url") not in seen]
    base["source_metadata"] = meta


def _group_title(items: List[tuple]) -> str:
    """Representative normalized title for a reconcile group (first record with a real
    title; falls back to verbatim). Empty string when the group is not title-bearing."""
    for _f, data in items:
        title = data.get("title", "") or ""
        if title and title != "Unknown":
            return _normalize_title(title)
    # fall back to a verbatim-derived normalized title
    for _f, data in items:
        verb = data.get("verbatim_reference", "") or (
            (data.get("mentions") or [{}])[0].get("verbatim_reference", "")
        )
        if verb:
            return _normalize_title(verb)
    return ""


# (The near-title automatic merge, _fuzzy_collapse_groups, was removed 2026-11-25: owner D3, exact
# matches only. Its candidates are listed for review by _near_title_candidates instead.)


# a verbatim shorter than this is too generic to say two records cite one work
_MIN_SHARED_VERBATIM = 12


def _citation_text(data: Dict[str, Any]) -> str:
    """The citation's own text (verbatim, else alt_title), lowercased: never the author|title
    fallback ("hodges|unknown" names no work)."""
    raw = data.get("citation")
    cit: Dict[str, Any] = raw if isinstance(raw, dict) else {}
    text = _stripped_verbatim(data, cit) or str(cit.get("alt_title") or "").strip()
    return text.lower()


def _points_elsewhere(plain: str) -> bool:
    """A note that is not a work of its own: too short, a stub or back-reference ("Ibid.", "op.
    cit."), a cross-reference ("See below, ch. III."), or only a date."""
    return bool(
        len(plain) < _MIN_SHARED_VERBATIM
        or is_stub_citation(plain)
        or _IBID_CONTENT_RE.match(plain)
        or _OPCIT_RE.search(plain)
        or _CROSS_REF_RE.match(plain)
        or not _names_a_work(plain)
    )


def _shared_citation_key(data: Dict[str, Any]) -> str:
    """The citation identity two records must share to be combined, or "" when this record's text
    cannot say which work it cites."""
    key = _citation_text(data)
    plain = re.sub(r"[*_`]+", "", key).strip()  # markdown emphasis hides "*Ibid.*"
    return "" if _points_elsewhere(plain) else key


# a note that points at another note ("See below, ch. III.", "Cf. n. 12"), not at a work
_CROSS_REF_RE = re.compile(
    r"^\s*(see|cf\.?)\s+(also\s+)?(above|below|n\.|nn\.|note|notes|ch\.|chapter|p\.|pp\.)",
    re.IGNORECASE,
)
_OPCIT_RE = re.compile(r"\b(op\.?\s*cit|loc\.?\s*cit)\b", re.IGNORECASE)
_DATE_WORDS = re.compile(rf"\b{_MONTH}|\b\d+(st|nd|rd|th|d)?\b", re.IGNORECASE)


def _names_a_work(text: str) -> bool:
    """Whether the text names something beyond a date (a bare "29 April 1944" is the tail of an
    earlier citation, not a work of its own)."""
    rest = re.sub(r"[^A-Za-z]+", " ", _DATE_WORDS.sub(" ", text))
    return any(len(w) >= 2 for w in rest.split())


def _fold_groups(
    groups: Dict[str, List[tuple]], owner: Dict[str, str], linked: set, target: str
) -> int:
    """Move every group in ``linked`` into ``target`` and re-point the keys they held."""
    folded = 0
    for other in sorted(linked - {target}):
        if other in groups:
            groups[target].extend(groups.pop(other))
            owner.update({k: target for k, g in owner.items() if g == other})
            folded += 1
    return folded


def _verbatim_collapse_groups(groups: Dict[str, List[tuple]]) -> int:
    """Fold groups whose records share a citation identity (the same footnote text) into one,
    mutating ``groups``. Phase 2 can write one footnote as several records (the deterministic pass
    titles it "Unknown", the Grok pass gives it a real title), so their title-based groups differ.
    Groups chained through shared texts all end in the smallest group key (deterministic, one
    pass). Returns the number of groups folded away."""
    owner: Dict[str, str] = {}  # citation key -> the group key that holds it
    folded = 0
    for gkey in sorted(groups):
        if gkey not in groups:
            continue
        keys = {_shared_citation_key(d) for _f, d in groups[gkey]} - {""}
        linked = {owner[k] for k in keys if k in owner} | {gkey}
        target = min(linked)
        folded += _fold_groups(groups, owner, linked, target)
        owner.update({k: target for k in keys})
    return folded


def _guarded_grouping(step: str, fn: Any, *args: Any, default: Any) -> Any:
    """Run one grouping pass of the reconcile. A bug or a malformed record in it must not break
    the reconcile's "never raises" contract: it is alerted (the duplicates it would have folded
    stay as separate records until fixed) and the reconcile goes on with the groups as they are.
    Run-stop exceptions (BaseException) still propagate."""
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001 - reconcile never raises
        observe_error(
            "bibliography",
            "reconcile_grouping_failed",
            note=f"the {step} pass of the bibliography reconcile failed, so its duplicates were "
            "not folded this run (every record was kept); fix the cause shown in err, then "
            "re-run bibliography reconcile",
            step=step,
            err=f"{type(e).__name__}: {e}"[:200],
        )
        return default


def reconcile_bibliography_dir(
    bib_dir: Path,
    removed: Optional[List[str]] = None,
    held: Optional[List[str]] = None,
) -> int:
    """Rebuild-time reconcile (Option B): union mentions across all bibliography records that
    belong to the same citation, collapsing per-writer shards (``bib_<hash>__<writer>.json``),
    cross-task duplicates, AND legacy random-ULID duplicates into ONE canonical deterministic
    file (``bib_<hash>.json``). Groups primarily by the ``<hash>`` embedded in the filename
    (stable across shards even if one shard's title got enriched differently), falling back to a
    hash recomputed from the record's match key for legacy/non-conforming names; records citing
    the same footnote text are combined (the survivor lists the absorbed ids in ``merged_from``).

    Exact matches only (owner 2026-11-25, D3): groups whose titles are merely SIMILAR are never
    merged here; they are listed in ``merge_review.json`` for a person to approve or deny.
    Every record is brought to the current schema first (D2): one that cannot be used is left out,
    left unchanged and listed in ``held``; one citation that fails to merge keeps its files and
    is said, never stopping the merge of the rest (D1-R1).

    ``removed`` collects the file names merged away, so the caller can delete them where they are
    stored too. Rebuilds the derived index. Idempotent; never raises. Returns the number of
    duplicate files merged away. Run at end-of-run / full-corpus reconcile phase -
    S3-authoritative, no Dynamo."""
    bib_dir = Path(bib_dir)
    if not bib_dir.exists():
        return 0

    # Group record files by citation hash (filename hash preferred; recomputed match-key hash as
    # a legacy fallback); near-title pairs go to review; same-footnote groups are combined.
    groups = _group_bib_files_by_hash(bib_dir, held)
    review: List[Dict[str, Any]] = []
    title_folded = _guarded_grouping(
        "exact_title_collapse", _exact_title_collapse_groups, groups, review, default=0
    )
    review += _guarded_grouping(
        "near_title_candidates", _near_title_candidates, groups, default=[]
    )
    _write_merge_review(bib_dir, review)
    folded = (
        _guarded_grouping(
            "verbatim_collapse", _verbatim_collapse_groups, groups, default=0
        )
        + title_folded
    )

    merged_away = 0
    failed = 0
    new_index: Dict[str, Dict[str, str]] = {"titles": {}, "refs": {}, "authors": {}}
    for canon_name, items in groups.items():
        got = _reconcile_bib_group_guarded(
            bib_dir, canon_name, items, new_index, removed
        )
        if got is None:
            failed += 1
        else:
            merged_away += got
    try:
        _save_index(bib_dir, new_index)
    except OSError as e:
        observe_error(
            "bibliography",
            "index_write_failed",
            note="the rebuilt bibliography index.json could not be written, so the old index "
            "stays and may point at merged-away records; check disk space and permissions on "
            f"{bib_dir.name}, then re-run bibliography reconcile",
            err=type(e).__name__,
        )
    observe(
        "bib",
        "reconcile",
        status="ok",
        groups=len(groups),
        merged_away=merged_away,
        same_citation_folded=folded,
        near_title_for_review=len(review),
        groups_failed=failed,
        held=(len(held) if held is not None else 0),
        periodic_date_residue=_periodic_date_residue(groups),
    )
    return merged_away


MERGE_REVIEW_FILE = "bibliography_merge_review.json"


def merge_review_path(bib_dir: Path) -> Path:
    """Where the merge candidates for review are written: ``output/review/``, beside (not in) the
    bibliography dir, so nothing that lists the entity dir can take it for a record."""
    return Path(bib_dir).parent / "review" / MERGE_REVIEW_FILE


def _group_identity(items: List[tuple]) -> Dict[str, set]:
    """The author keys and archive references of a group's records (non-empty only)."""
    authors: set = set()
    refs: set = set()
    for _f, data in items:
        cit = data.get("citation") if isinstance(data.get("citation"), dict) else {}
        authors.add(_author_key(cit))
        refs.add(
            _normalize_ref(
                data.get("archive_reference_number")
                or cit.get("archive_reference_number")
                or ""
            )
        )
    return {"author": authors - {""}, "ref": refs - {""}}


# a title shorter than this ("Report", "Diary", "Unit Journal") names no one work by itself
_MIN_SPECIFIC_TITLE_TOKENS = 3


def _same_work_evidence(one: Dict[str, set], two: Dict[str, set], title: str) -> bool:
    """Whether two groups with the SAME title are one work. A shared author key or archive
    reference says yes. Two different authors (or references) say no. With no evidence on one
    side, only a specific title (3+ words) is enough: "Report" of two units is not."""
    if one["author"] & two["author"] or one["ref"] & two["ref"]:
        return True
    for field in ("author", "ref"):
        if one[field] and two[field]:  # both known and disjoint: different works
            return False
    return len(title.split()) >= _MIN_SPECIFIC_TITLE_TOKENS


def _exact_title_collapse_groups(
    groups: Dict[str, List[tuple]], review: Optional[List[Dict[str, Any]]] = None
) -> int:
    """Fold groups whose normalized titles are IDENTICAL into one (the smallest group key),
    mutating ``groups``; returns the number folded away. Identical by ``_group_title``: case,
    punctuation and, for a journal / KTB / diary, the entry date are ignored (the existing
    "one record, many citations" rule). A title alone is not enough ("Report" of two units):
    the groups must also share an author key or archive reference (or, with none recorded,
    the title must be specific). Same-title groups without that evidence are NOT merged; each is appended to ``review`` (when given) for a person.
    """
    by_title: Dict[str, List[str]] = {}
    for key in sorted(groups):
        title = _group_title(groups[key])
        if title:
            by_title.setdefault(title, []).append(key)
    return sum(
        _fold_same_title(groups, title, keys, review)
        for title, keys in by_title.items()
    )


def _fold_same_title(
    groups: Dict[str, List[tuple]],
    title: str,
    keys: List[str],
    review: Optional[List[Dict[str, Any]]],
) -> int:
    """Fold the groups titled ``title`` that are the same work; list the rest for review."""
    ident = {k: _group_identity(groups[k]) for k in keys}
    kept: List[str] = []
    folded = 0
    for other in keys:
        home = next(
            (k for k in kept if _same_work_evidence(ident[k], ident[other], title)),
            None,
        )
        if home is None:
            if kept and review is not None:
                review.append(
                    _review_pair(
                        groups,
                        kept[0],
                        title,
                        other,
                        title,
                        "same_title_no_shared_author_or_ref",
                    )
                )
            kept.append(other)
            continue
        groups[home].extend(groups.pop(other))
        ident[home]["author"] |= ident[other]["author"]
        ident[home]["ref"] |= ident[other]["ref"]
        folded += 1
    return folded


def _reconcile_bib_group_guarded(
    bib_dir: Path,
    canon_name: str,
    items: "List[tuple]",
    new_index: "Dict[str, Dict[str, str]]",
    removed: Optional[List[str]],
) -> Optional[int]:
    """``_reconcile_bib_group``, or None when it raised: that citation keeps its files unmerged
    and is said; the merge of every other citation goes on (D1-R1)."""
    from src.utils.observe import observe_error

    try:
        return _reconcile_bib_group(bib_dir, canon_name, items, new_index, removed)
    except (
        Exception
    ) as e:  # noqa: BLE001 - one citation must never stop the corpus merge
        observe_error(
            "bib",
            "group_merge_failed",
            canon=canon_name[:80],
            files=len(items),
            error=type(e).__name__,
            note="this citation's files were not merged and are left as they are; the rest of "
            "the bibliography merged. See the traceback logged with this line, fix the cause, then "
            "re-run the reconcile",
        )
        logger.error(
            "bib group merge traceback canon=%r", canon_name[:80], exc_info=True
        )
        return None


def _near_title_candidates(groups: Dict[str, List[tuple]]) -> List[Dict[str, Any]]:
    """Pairs of groups whose titles name the same document by the near-title rule
    (``_same_document``: same start, same identifiers, similarity >= 0.85) but are not EXACT
    matches. They are NOT merged (owner 2026-11-25, D3): each pair is a candidate for a person to
    approve or deny in the Dedup Review UI. Deterministic order; ``groups`` is not changed.
    """
    titled = sorted(
        (k, t) for k, t in ((k, _group_title(v)) for k, v in groups.items()) if t
    )
    pairs: List[Dict[str, Any]] = []
    for i, (key_i, title_i) in enumerate(titled):
        for key_j, title_j in titled[i + 1 :]:
            if title_i != title_j and _same_document(title_i, title_j):
                pairs.append(_review_pair(groups, key_i, title_i, key_j, title_j))
    return pairs


def _review_pair(
    groups, key_i, title_i, key_j, title_j, rule: str = "near_title"
) -> Dict[str, Any]:
    """One merge candidate for review: both groups' canonical names, titles and record ids."""

    def ids(key):
        return sorted(
            {str(d.get("BibliographyID") or "") for _f, d in groups[key]} - {""}
        )

    return {
        "rule": rule,
        "a": {"canon": key_i, "title": title_i, "ids": ids(key_i)},
        "b": {"canon": key_j, "title": title_j, "ids": ids(key_j)},
    }


def _write_merge_review(bib_dir: Path, pairs: List[Dict[str, Any]]) -> None:
    """Write the merge candidates for human review (the whole list, rebuilt each run)."""
    from src.utils.file_lock import atomic_write_bytes

    path = merge_review_path(bib_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(
            path,
            json.dumps(
                {"pairs": pairs}, indent=2, ensure_ascii=False, sort_keys=True
            ).encode("utf-8"),
        )
    except OSError as e:
        observe_error(
            "bib",
            "merge_review_unwritten",
            error=type(e).__name__,
            note="the near-title merge candidates were not written (nothing was merged): check "
            "the disk, then re-run the reconcile",
        )


_MONTH_WORD = re.compile(rf"\b{_MONTH}", re.IGNORECASE)


def _periodic_date_residue(groups: Dict[str, List[tuple]]) -> int:
    """Groups whose periodic-record key (journal / KTB / diary) still ENDS with a month (within
    its last 4 tokens): an entry date ``_ENTRY_DATE`` did not recognise, so that journal may be
    split across records (the owner's "one record, many citations" rule). A month deep inside a
    long key is a hybrid note's prose (reference + commentary, left to the Grok split), not a
    date residue. >0 -> extend _ENTRY_DATE / _ENTRY_DATE_US for that date form."""
    count = 0
    for items in groups.values():
        key = _group_title(items)
        if not _PERIODIC_RECORD.search(key):
            continue
        if _MONTH_WORD.search(" ".join(key.split()[-4:])):
            count += 1
    return count


def _group_bib_files_by_hash(
    bib_dir: Path, held: Optional[List[str]] = None
) -> "Dict[str, List[tuple]]":
    """Group bibliography record files by their canonical citation filename. Prefer the <hash>
    embedded in the filename (shards + canonical share it); fall back to a hash recomputed from
    the record's match key for legacy random-ULID names. Only usable records are grouped
    (``_usable_bib_record``); the names of those left out are added to ``held``.
    """
    groups: Dict[str, List[tuple]] = {}
    for f in sorted(bib_dir.glob("*.json")):
        data = _usable_bib_record(f, held)
        if data is None:
            continue
        canon = _canonical_bib_name(f, data)
        groups.setdefault(canon, []).append((f, data))
    return groups


def _usable_bib_record(f: Path, held: Optional[List[str]]) -> Optional[Dict[str, Any]]:
    """The record in ``f`` brought to the current schema (src/schemas/schema_contract
    .bring_forward), or None: a non-record file is skipped quietly; an unreadable file or a record
    that cannot be used (wrong shape, needs the upgrade release, newer code) is said, left
    unchanged and listed in ``held`` - kept out of this merge, never silently skipped, and never
    able to stop the merge of the rest (owner 2026-11-25, D1/D2)."""
    from src.schemas.schema_contract import bring_forward, say_unusable
    from src.utils.entity_records import is_record_file
    from src.utils.observe import observe_error

    if not is_record_file(f):
        return None
    try:
        data = read_json(f, default=None, on_corrupt=RAISE)
    except (OSError, ValueError, RecursionError) as e:
        observe_error(
            "bib",
            "record_unreadable",
            file=f.name[:120],
            error=type(e).__name__,
            note="the file is not readable JSON: it is left out of the merge and left as it is. "
            "Restore its previous version from S3 (the bucket is versioned) or delete it, then "
            "re-run the reconcile",
        )
        if held is not None:
            held.append(f.name)
        return None
    if not isinstance(data, dict) or "BibliographyID" not in data:
        return None  # not a bibliography record (a sidecar written by another step)
    out = bring_forward(data, "bibliography")
    if not out.usable:
        say_unusable(logger, "bibliography", f.name, out)
        if held is not None:
            held.append(f.name)
        return None
    return out.record


def _canonical_bib_name(f: Path, data: Dict[str, Any]) -> str:
    """Canonical ``bib_<hash>.json`` name for a record: prefer the filename hash; else
    recompute from the record's match key (title, falling back to verbatim)."""
    file_hash = _hash_from_bib_filename(f.name)
    if file_hash:
        return f"bib_{file_hash}.json"
    title = data.get("title", "") or ""
    if not title or title == "Unknown":
        title = data.get("verbatim_reference", "") or (
            (data.get("mentions") or [{}])[0].get("verbatim_reference", "")
        )
    return _deterministic_bib_filename(_match_keys(data, title))


def _survivor_bib_id(canon_name: str, items: "List[tuple]") -> Optional[str]:
    """The id a merged citation group keeps. It must be the id the canonical file has (or will
    have) everywhere, or the shared-record upload refuses the file as ``record_lock.key_collision``
    (a Phase 2 task reconciles only its own shards and derives the deterministic id):

    1. the id of the record already in the canonical file - an id already published never changes
       (records written before ids were deterministic keep theirs);
    2. else the deterministic id of the canonical file's hash - also when other stored groups are
       folded in (a same-footnote fold): their files are merged away, and their ids go to
       ``merged_from`` (and from there to the id-alias pointers), so a reference to one still
       finds the record.

    None when the canonical name carries no hash (the merge keeps its sorted-first id).
    """
    for f, d in items:
        bid = str(d.get("BibliographyID") or "")
        if f.name == canon_name and ULID_REGEX.match(bid):
            return bid
    group_hash = _hash_from_bib_filename(canon_name)
    return bibliography_id(group_hash) if group_hash else None


def _reconcile_bib_group(
    bib_dir: Path,
    canon_name: str,
    items: "List[tuple]",
    new_index: "Dict[str, Dict[str, str]]",
    removed: Optional[List[str]] = None,
) -> int:
    """Merge one citation group's records into the canonical file, delete the non-canonical ones,
    and index the result. Returns the count merged away. Fail-safe (never raises)."""
    files = [f for f, _ in items]
    records = [d for _, d in items]
    merged = (
        _merge_bib_records(records, _survivor_bib_id(canon_name, items))
        if len(records) > 1
        else records[0]
    )
    canon_path = bib_dir / canon_name
    merged_away = _persist_merged_bib(canon_path, canon_name, merged, files, removed)
    if merged_away < 0:
        return 0  # canonical write blocked/failed — shards kept (no data loss)
    for rec in [merged, *records]:
        title = rec.get("title", "") or ""
        if title in (
            "",
            "Unknown",
        ):  # the placeholder names no work: index the text instead
            title = rec.get("verbatim_reference", "") or _citation_text(rec)
        _index_entry(new_index, _match_keys(rec, title), canon_name)
    return merged_away


def _persist_merged_bib(canon_path, canon_name, merged, files, removed=None) -> int:
    """Write the canonical record, then (only on a CONFIRMED write) unlink the non-canonical source
    shards. Returns the count merged away, or -1 if the write was blocked/failed (caller keeps the
    shards — never unlink on an unconfirmed canonical write = no silent data loss). Fail-safe.
    """
    from src.utils.file_lock import write_json_with_lock

    merged_away = 0
    unlink_failed: List[str] = []
    try:
        if not write_json_with_lock(canon_path, merged, entity="bibliography"):
            observe_error(
                "bib",
                "reconcile_blocked",
                canon=canon_name,
                shards=len(files),
                note="canonical write refused by the schema guard; all source shards are kept "
                "(merge aborted, no data deleted). Fix the schema error in the preceding refusal "
                "alert and re-run the bibliography merge",
            )
            return -1
        for f in files:
            if f.name != canon_name:
                try:
                    f.unlink()
                    merged_away += 1
                    if removed is not None:
                        removed.append(f.name)
                except OSError:
                    unlink_failed.append(f.name)
    except Exception as e:  # noqa: BLE001 - reconcile must never break the run
        observe_error(
            "bib",
            "reconcile_failed",
            canon=canon_name,
            shards=len(files),
            error=type(e).__name__,
            action="shards_kept",
            note="the canonical write raised; all source shards are kept (no data deleted). "
            "Fix the error named here and re-run the bibliography merge",
        )
        return -1
    if unlink_failed:
        observe_error(
            "bib",
            "reconcile_shard_left",
            canon=canon_name,
            left=len(unlink_failed),
            first=",".join(unlink_failed[:5]),
            action="canonical_written_shards_left",
            note="the merged record is written but these source shards could not be deleted; "
            "they will be merged again (harmless) until removed: check the folder's "
            "permissions / S3 mount and delete them",
        )
    return merged_away
