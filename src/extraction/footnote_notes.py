"""One notes-event sub-event and one ``narrative_notes`` pointer record per footnote (owner 2026-12-16).

Every footnote/endnote of a parsed FILE (``chapter4full``, a chunk ``chapter4c01``, a section
``chapter4a``: the ``chapter`` value its bibliography mentions already use) is ONE addressable record
with ONE deterministic id (``deterministic_ids.footnote_id``: book + file stem + ref_type + number).
That id is

* the ``Sub-eventID`` of the footnote's sub-event in ``<chapter>-notes-event.json`` - whose
  ``Sub-event_fulltext`` is the FULL footnote text exactly as parsed (never the half left after a
  citation was split off) and whose ``source_reference`` names the narrative paragraph, page, anchor
  sentence and annotated narrative sub-event it belongs to and the bibliography records of the
  citations it holds;
* the ``NarrativeNoteID`` of the pointer record in ``output/narrative_notes/`` (an index entry: where
  the note is, what it annotates, which bibliography records it cites);
* the ``NoteSubEventID`` of every bibliography mention made from the note (the way back).

So narrative and bibliography are both kept and linked both ways, for citation-only, prose and hybrid
footnotes alike (``source_reference.kind``). The Grok entity extractors read the notes-event like any
event file (the notes entity pass, ``batch_parallel.process_notes_events``), so an entity named in a
footnote is mentioned in the footnote's own sub-event: provenance leads to the footnote and, through
``source_reference``, to the narrative sub-event and the page.

Everything here is deterministic (no Grok call): the parsed chapter, the narrative event and the
bibliography records' mentions decide the output, so a re-run rewrites the same records.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

from src.utils.observe import (
    observe,
    observe_error,
    observe_info,
    observe_warn,
    observe_warn_counted,
)
from src.utils.url_hygiene import http_url_or_none

logger = logging.getLogger(__name__)

CITATION_CLASSES = ("citation", "document_reference", "hybrid")
PROSE_CLASSES = ("prose", "factual_content", "hybrid")

# ``<sup>[26]</sup>`` (optionally with a link: ``<sup>[26](url)</sup>``): the marker in the narrative
_MARK = re.compile(r"<sup>\[(\d{1,6})\](?:\([^)]*\))?</sup>")
_SUP = re.compile(r"<sup>.*?</sup>", re.DOTALL)
# a sentence ends at . ! ? (plus closing quote/emphasis) before an upper-case/quote start, or right
# after another note marker
_SENTENCE_END = re.compile(r"(?:[.!?][\"')*\]]*|</sup>)\s+(?=[A-Z0-9\"'(*\[])")
_ABBREVIATIONS = frozenset(
    "gen col lt capt maj mr mrs dr st no vol div brig adm sgt pvt co cpl maj cmdr gens "
    "lts u.s sec fig ch chap par para jr sr".split()
)


# the text before a marker that is scanned for its sentence start (bounds the regex work on a huge
# or hostile paragraph; a sentence is far shorter)
_ANCHOR_SCAN = 4000


def _kind_from_classes(classes: Optional[Set[str]]) -> str:
    """The kind the model's classes of a note's items give ("" when they give none)."""
    cites = any(c in CITATION_CLASSES for c in classes or ())
    prose = any(c in PROSE_CLASSES for c in classes or ())
    if cites and prose:
        return "hybrid"
    return "citation" if cites else "prose" if prose else ""


def kind_of(classes: Optional[Set[str]], bib_ids: List[str], text: str) -> str:
    """``citation`` | ``prose`` | ``hybrid``: from the Grok classification of the note's items when
    there is one (``classes``: their ``content_class`` values), else from the data - a note with a
    bibliography record (or that is only a cross-reference stub, "Ibid.") is a citation, any other
    is prose."""
    from src.extraction.bibliography import is_stub_citation

    given = _kind_from_classes(classes)
    if given:
        return given
    return "citation" if bib_ids or is_stub_citation(text) else "prose"


def anchor_sentence(paragraph_text: str, number: Any) -> str:
    """The sentence of a narrative paragraph that carries the marker of note ``number`` (without
    any note markers); "" when the paragraph holds no such marker."""
    want = str(number).strip()
    for m in _MARK.finditer(paragraph_text or ""):
        if m.group(1) != want:
            continue
        before = paragraph_text[max(0, m.start() - _ANCHOR_SCAN) : m.start()]
        start = 0
        for b in _SENTENCE_END.finditer(before):
            if not _is_abbreviation(before[: b.start() + 1]):
                start = b.end()
        return re.sub(r"\s+", " ", _SUP.sub("", before[start:])).strip()
    return ""


def _is_abbreviation(upto: str) -> bool:
    """True when the text ends in an abbreviation ("Gen.", "Lt.") rather than a sentence end."""
    tail = re.search(r"([A-Za-z.]+)\.$", upto)
    return tail is not None and tail.group(1).lower().rstrip(".") in _ABBREVIATIONS


def note_key(number: Any) -> str:
    """A note number as one comparable key ("26", 26 and " 26 " are one note)."""
    from src.extraction.footnote_sub_events import note_key as _key

    return _key(number)


_FILE_SUFFIXES = (
    "-notes-event.json",
    "-event.json",
    "-parsed.json",
    "-endnotes.json",
    "-footnotes.json",
)
_CHUNK = re.compile(
    r"-c(\d+)$"
)  # a chunk file's section_id (phase1_parse._save_split_chapter)
_CHUNK_FILE = re.compile(r"c(\d+)-parsed\.json$")


def file_stem(path: Path) -> str:
    """The stem a chapter file is named by (``chapter4c01`` of ``chapter4c01-parsed.json``): the
    ``chapter`` of its bibliography mentions and the chapter part of its footnote ids.
    """
    name = Path(path).name
    for suffix in _FILE_SUFFIXES:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return Path(path).stem


def notes_section(stem: str) -> str:
    """The ``section`` the notes-event's ``EventID`` is derived with: one per parsed file, so the
    notes of two chunks / sections of a chapter are two events (``chapter_key`` alone is
    ``chapter4`` for both)."""
    return f"notes {stem}"


def _paragraph_numbers(parsed: Optional[Dict[str, Any]]) -> Set[Any]:
    return {
        p.get("absolute_number")
        for p in (parsed or {}).get("paragraphs") or []
        if isinstance(p, dict)
    }


def _previous_chunk_paragraphs(parsed_file: Path, index: int) -> Set[Any]:
    """The paragraph numbers of the chunk before chunk ``index`` (empty when it is unreadable)."""
    from src.utils.json_io import read_json

    found = _CHUNK_FILE.search(parsed_file.name)
    if not found or index < 1:
        return set()
    digits = found.group(1)
    before = f"c{index - 1:0{len(digits)}d}-parsed.json"
    prev = read_json(
        parsed_file.with_name(parsed_file.name[: found.start()] + before),
        default=None,
        on_corrupt="alert",
        scope="footnote_notes",
        note="the previous chunk's parsed file cannot be read, so notes anchored in the chunks' "
        "shared paragraphs may be listed twice; repair it (re-run Phase 1 for the chapter)",
    )
    return _paragraph_numbers(prev if isinstance(prev, dict) else None)


def owned_note_filter(
    parsed: Dict[str, Any], parsed_file: Path
) -> Callable[[Dict[str, Any]], bool]:
    """Which of a parsed file's notes belong to THIS file. A chunk of a split chapter
    (``phase1_parse._save_split_chapter``: ``section_id`` ``full-c01``) carries the chapter's WHOLE
    note list and shares three paragraphs with its neighbours, so a note belongs to the chunk that
    holds its paragraph first (a note anchored in the paragraphs shared with the previous chunk is
    that chunk's); a note with no anchoring paragraph belongs to the first chunk. Any other file
    (whole chapter, one section ``chapter4a``/``chapter4b``) owns its own list, which is never
    shared: numbering that restarts per section stays inside its section's ids."""
    chunk = _CHUNK.search(str(parsed.get("section_id") or ""))
    if not chunk:
        return lambda n: True
    index = int(chunk.group(1))
    mine = _paragraph_numbers(parsed)
    earlier = _previous_chunk_paragraphs(parsed_file, index)

    def owned(n: Dict[str, Any]) -> bool:
        para = n.get("paragraph_number")
        if para in mine:
            return para not in earlier
        return index == 0 and not para

    return owned


# --------------------------------------------------------------------------- the notes of a chapter


def _note_row(
    n: Dict[str, Any], paragraphs: Dict[Any, Dict[str, Any]]
) -> Dict[str, Any]:
    """One parsed note as a row: its number key, kind, full text and place in the narrative."""
    number = note_key(n.get("number"))
    para = paragraphs.get(n.get("paragraph_number")) or {}
    para_no = n.get("paragraph_number")
    page = para.get("page_number")
    return {
        "id": n.get("_note_id") or "",
        "number": number,
        "ref_type": str(n.get("_ref_type") or "footnote"),
        "text": str(n.get("text") or "").strip(),
        "url": http_url_or_none(n.get("url")) or "",
        "paragraph_number": para_no if isinstance(para_no, int) else None,
        "page_number": page if isinstance(page, int) else None,
        "anchor_text": anchor_sentence(str(para.get("text") or ""), number),
    }


def _observe_skipped(parsed: Dict[str, Any], skipped: int) -> None:
    """OBSERV warning: notes that could not get a sub-event (no text, or no book to derive an id)."""
    if skipped:
        observe_warn_counted(
            "footnote_notes",
            "note_skipped",
            key=(str(parsed.get("book") or ""),),
            note="a parsed footnote has no text or no id, so it gets no notes sub-event (no "
            "provenance for it); fix the chapter's parsed footnotes (re-run Phase 1 for the book)",
            book=str(parsed.get("book") or "")[:60],
            skipped=skipped,
        )


def chapter_note_rows(
    parsed: Dict[str, Any], parsed_file: Path
) -> List[Dict[str, Any]]:
    """The file's notes in print order, each with its id and place in the narrative: ``id``,
    ``number`` (a key; may be empty), ``ref_type``, ``text`` (full, as parsed), ``url``,
    ``paragraph_number``, ``page_number`` and ``anchor_text``. A note without text is skipped and
    counted; a repeated or missing number is kept under an occurrence id (``tag_parsed_notes``).
    """
    from src.extraction.bibliography import tag_parsed_notes

    paragraphs = {
        p.get("absolute_number"): p
        for p in (parsed.get("paragraphs") or [])
        if isinstance(p, dict)
    }
    rows: List[Dict[str, Any]] = []
    skipped = 0
    for n in tag_parsed_notes(parsed, parsed_file):
        row = _note_row(n, paragraphs)
        if not row["text"] or not row["id"]:
            skipped += 1
            continue
        rows.append(row)
    _observe_skipped(parsed, skipped)
    return rows


def _narrative_places(
    narrative: Dict[str, Any],
) -> Tuple[Dict[int, str], Dict[str, str]]:
    """(paragraph -> Sub-eventID, note number -> Sub-eventID of Footnote_References) of the chapter's
    narrative event: the two rules ``footnote_sub_events`` places notes by."""
    from src.extraction.footnote_sub_events import footnote_map, paragraph_sub_events

    event = narrative.get("Event") if isinstance(narrative, dict) else None
    event = event if isinstance(event, dict) else {}
    return paragraph_sub_events(event), footnote_map(event)


def annotated_sub_event(
    row: Dict[str, Any], places: Tuple[Dict[int, str], Dict[str, str]]
) -> str:
    """The narrative Sub-eventID the note annotates: the sub-event holding the paragraph of its
    marker, else the one listing it in Footnote_References; "" when neither does."""
    by_paragraph, listed = places
    sub = by_paragraph.get(row["paragraph_number"]) if row["paragraph_number"] else ""
    return sub or listed.get(row["number"], "")


# ---------------------------------------------------------------------------- bibliography links


def _bib_record(f: Path, book: str) -> Optional[Dict[str, Any]]:
    """A bibliography record of ``book`` (an unreadable one is the reconcile/resolver's alert)."""
    try:
        text = f.read_text(encoding="utf-8")
        rec = json.loads(text) if book in text else None
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) and rec.get("BibliographyID") else None


def _mention_keys(m: Dict[str, Any]) -> List[str]:
    """The index keys of one mention: its NoteSubEventID, and its note number (sub-note dropped)."""
    from src.utils.quote_match import base_note

    keys = [f"id:{m['NoteSubEventID']}"] if m.get("NoteSubEventID") else []
    number = base_note(m.get("reference_number"))[0]
    return keys + ([f"n:{note_key(number)}"] if number else [])


def bib_note_index(bib_dir: Path, book: str, chapter: str) -> Dict[str, List[str]]:
    """``{key: [BibliographyID]}`` of the bibliography records that cite a note of one chapter, from
    their mentions (the truth, whichever producer wrote the mention): key ``id:<NoteSubEventID>``
    for a mention carrying it, ``n:<note number>`` (sub-note letter dropped) for one that names only
    the note. A record is listed once per key."""
    from src.utils.entity_records import is_record_file, iter_mentions

    index: Dict[str, List[str]] = {}
    for f in sorted(Path(bib_dir).glob("bib_*.json")):
        rec = _bib_record(f, book) if is_record_file(f) else None
        if rec is None:
            continue
        bid = rec["BibliographyID"]
        for m in iter_mentions(rec):
            if m.get("book") != book or m.get("chapter") != chapter:
                continue
            for key in _mention_keys(m):
                if bid not in index.setdefault(key, []):
                    index[key].append(bid)
    return index


def bib_ids_of(note_id: str, number: str, index: Dict[str, List[str]]) -> List[str]:
    """The BibliographyIDs citing one note: by its id, else by its number."""
    ids = index.get(f"id:{note_id}")
    return sorted(ids if ids else index.get(f"n:{number}", []))


# ------------------------------------------------------------------------------------ the records


def _source_reference(row: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """The sub-event's ``source_reference``: the field names the entity extractors and the old
    notes-event used (reference_type/number, source_EventID/Sub-eventID, BibliographyID - the
    first of BibliographyIDs) plus the page, paragraph, anchor sentence, kind and every
    BibliographyID."""
    ref = {
        "reference_type": row["ref_type"],
        "reference_number": row["number"],
        "kind": row["kind"],
        "source_EventID": ctx["narrative_event_id"] or None,
        "source_Sub-eventID": row["annotated"] or None,
        "paragraph_number": row["paragraph_number"],
        "page_number": row["page_number"],
        "anchor_text": row["anchor_text"],
        "BibliographyID": row["bib_ids"][0] if row["bib_ids"] else None,
        "BibliographyIDs": row["bib_ids"],
    }
    if row["url"]:
        ref["source_url"] = row["url"]
    return ref


def notes_sub_event(row: Dict[str, Any], ordinal: int, ctx: Dict[str, Any]) -> dict:
    """One notes-event sub-event: the footnote's full text under ``Paragraph_<ordinal>``."""
    from src.utils.paragraph_numbers import paragraph_key

    return {
        "Sub-eventID": row["id"],
        "Sub-event_Name": f"{row['ref_type'].capitalize()} {row['number']}",
        "Sub-event_summary": row["text"][:200],
        "Sub-event_fulltext": {paragraph_key(ordinal): row["text"]},
        "source_reference": _source_reference(row, ctx),
        "Endnote_References": [],
        "Footnote_References": [],
    }


_POINTER_PREFIX = 80  # characters of a note a pointer's mention repeats


def _mention(row: Dict[str, Any], ctx: Dict[str, Any], event_id: str, sub: str) -> dict:
    """A pointer record's mention of one sub-event (the narrative one, or the note's own)."""
    from src.utils.deterministic_ids import book_id

    m = {
        "book": ctx["book"],
        "chapter": ctx["chapter"],
        "reference_type": row["ref_type"],
        "reference_number": row["number"],
        # only the start of the note: its full text lives in the notes sub-event (``row["id"]``)
        "verbatim_reference": row["text"][:_POINTER_PREFIX],
        "BookID": book_id(ctx["book"]),
        "EventID": event_id,
        "Sub-eventID": sub,
    }
    if ctx.get("section_id"):
        m["SourceSectionID"] = ctx["section_id"]
    return m


def pointer_record(row: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    """The ``narrative_notes`` pointer of one footnote: no text of its own (the notes sub-event
    holds it), its place, what it annotates, what it cites. Mentions: the annotated narrative
    sub-event (when placed) and the note's own sub-event, so every sub-event lists the note.
    """
    mentions = []
    if row["annotated"]:
        mentions.append(_mention(row, ctx, ctx["narrative_event_id"], row["annotated"]))
    mentions.append(_mention(row, ctx, ctx["notes_event_id"], row["id"]))
    rec = {
        "NarrativeNoteID": row["id"],
        "book": ctx["book"],
        "chapter": ctx["chapter"],
        "reference_type": row["ref_type"],
        "reference_number": row["number"],
        "kind": row["kind"],
        "NoteSubEventID": row["id"],
        "NoteEventID": ctx["notes_event_id"],
        "EventID": ctx["narrative_event_id"] if row["annotated"] else None,
        "Sub-eventID": row["annotated"] or None,
        "paragraph_number": row["paragraph_number"],
        "page_number": row["page_number"],
        "BibliographyIDs": row["bib_ids"],
        "source_url": row["url"] or None,
        "mentions": mentions,
        "origin": "footnote_pointer",
    }
    return rec


def build_rows(
    parsed: Dict[str, Any],
    parsed_file: Path,
    narrative: Dict[str, Any],
    bib_index: Dict[str, List[str]],
    classes: Optional[Dict[str, Set[str]]] = None,
    previous_kinds: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """Every note of the file with its id, place, annotated sub-event, BibliographyIDs and kind.
    ``previous_kinds`` ({id: kind} of the existing notes-event) is what a rewrite without the
    model's classes (``classes`` None) keeps, so a kind the Phase 3 relocation set is not lost.
    """
    book, chapter = str(parsed.get("book") or ""), file_stem(parsed_file)
    places = _narrative_places(narrative)
    rows = chapter_note_rows(parsed, parsed_file)
    unplaced = 0
    for row in rows:
        row["annotated"] = annotated_sub_event(row, places)
        row["bib_ids"] = bib_ids_of(row["id"], row["number"], bib_index)
        row["kind"] = (previous_kinds or {}).get(row["id"]) if classes is None else None
        row["kind"] = row["kind"] or kind_of(
            (classes or {}).get(row["number"]), row["bib_ids"], row["text"]
        )
        unplaced += not row["annotated"]
    if unplaced:
        observe_warn_counted(
            "footnote_notes",
            "note_not_in_any_sub_event",
            key=(book, chapter),
            note="these notes sit in a paragraph no narrative sub-event holds (and no sub-event "
            "lists them): their pointer links only to the note's own sub-event; check the events "
            "coverage of the chapter",
            book=book[:60],
            chapter=chapter,
            notes=unplaced,
        )
    return rows


def _carry_links(old: Dict[str, Any], new: Dict[str, Any]) -> None:
    """Keep what the entity passes wrote into a sub-event of the previous notes-event file (the
    entity id lists, ``source_label``, ``cited_sources``): the note's id is stable, so a rewrite
    must not lose its links."""
    for key, value in old.items():
        if key not in new:
            new[key] = value


def notes_event_data(
    rows: List[Dict[str, Any]],
    ctx: Dict[str, Any],
    previous: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """The notes-event file content for the chapter's rows."""
    old = {
        se.get("Sub-eventID"): se
        for se in ((previous or {}).get("Event") or {}).get("Sub-events") or []
        if isinstance(se, dict)
    }
    subs = []
    for ordinal, row in enumerate(rows, start=1):
        se = notes_sub_event(row, ordinal, ctx)
        _carry_links(old.get(se["Sub-eventID"], {}), se)
        subs.append(se)
    return {
        "Event": {
            "EventID": ctx["notes_event_id"],
            "Event_Name": f"Notes: {ctx['chapter']}",
            "book": ctx["book"],
            "author": ctx.get("author", ""),
            "series": ctx.get("series", ""),
            "Sub-events": subs,
        }
    }


def pointer_path(output_root: Path, note_id: str) -> Path:
    """Where a footnote's pointer record lives (``output/narrative_notes/note_<id>.json``)."""
    return Path(output_root) / "narrative_notes" / f"note_{note_id}.json"


def notes_event_path(event_file: Path) -> Path:
    """``<chapter>-notes-event.json`` beside the chapter's ``<chapter>-event.json``."""
    return event_file.with_name(
        event_file.name.replace("-event.json", "-notes-event.json")
    )


def _read(path: Path) -> Optional[Dict[str, Any]]:
    from src.utils.json_io import ALERT, read_json

    data = read_json(
        path,
        default=None,
        on_corrupt=ALERT,
        scope="footnote_notes",
        note=f"{path.name} cannot be read, so the footnotes derived from it are not written; "
        "repair the file (re-run the stage that wrote it), then re-run Phase 2",
    )
    return data if isinstance(data, dict) else None


def _chapter_context(
    event_file: Path, parsed: Dict[str, Any], narrative: Dict[str, Any]
) -> Dict[str, Any]:
    """What every row, sub-event and pointer of one chapter shares: the book, the chapter (the file
    stem), the notes event's id and the narrative event's id."""
    from src.utils.deterministic_ids import chapter_key, event_id

    book = str(parsed["book"])
    event = narrative.get("Event") or {}
    stem = file_stem(event_file)
    return {
        "book": book,
        "chapter": stem,
        "notes_event_id": event_id(book, chapter_key(parsed), notes_section(stem)),
        "narrative_event_id": str(event.get("EventID") or ""),
        "section_id": event.get("SourceSectionID") or "",
        "author": parsed.get("author", ""),
        "series": parsed.get("series", ""),
    }


def _write_pointers(
    rows: List[Dict[str, Any]], ctx: Dict[str, Any], output_root: Path
) -> int:
    """Write each row's pointer record; returns how many the schema guard accepted."""
    from src.utils.file_lock import write_json_with_lock

    return sum(
        bool(
            write_json_with_lock(
                pointer_path(output_root, r["id"]),
                pointer_record(r, ctx),
                entity="narrative_notes",
            )
        )
        for r in rows
    )


def write_chapter_notes(
    event_file: Path,
    output_root: Path,
    classes: Optional[Dict[str, Set[str]]] = None,
) -> Optional[Path]:
    """Write the chapter's notes-event (one sub-event per footnote) and one pointer record per
    footnote. ``event_file`` is the narrative ``<chapter>-event.json`` (its parsed file sits
    beside it). Idempotent: ids are deterministic, the entity links of an existing notes-event
    are carried over. Returns the notes-event path, or None when nothing could be written.
    """
    from src.utils.file_lock import write_json_with_lock

    parsed_file = event_file.with_name(
        event_file.name.replace("-event.json", "-parsed.json")
    )
    parsed = _read(parsed_file)
    narrative = _read(event_file)
    if parsed is None or narrative is None or not parsed.get("book"):
        observe_error(
            "footnote_notes",
            "chapter_not_readable",
            note="the chapter's parsed file or event file is missing or has no book, so its "
            "footnotes get no sub-events and no pointer records; run Phase 1/2 for the chapter",
            event_file=event_file.name,
        )
        return None
    ctx = _chapter_context(event_file, parsed, narrative)
    bib_index = bib_note_index(
        Path(output_root) / "bibliography", ctx["book"], ctx["chapter"]
    )
    notes_file = notes_event_path(event_file)
    previous = _read(notes_file) if notes_file.exists() else None
    rows = build_rows(
        parsed,
        parsed_file,
        narrative,
        bib_index,
        classes,
        _previous_kinds(previous),
    )
    if not rows:
        return None
    if not write_json_with_lock(
        notes_file, notes_event_data(rows, ctx, previous), entity="events"
    ):
        return None  # refused by the schema guard (alerted centrally)
    _observe_written(notes_file, rows, _write_pointers(rows, ctx, Path(output_root)))
    return notes_file


def _previous_kinds(previous: Optional[Dict[str, Any]]) -> Dict[str, str]:
    """``{Sub-eventID: source_reference.kind}`` of an existing notes-event."""
    out: Dict[str, str] = {}
    for se in ((previous or {}).get("Event") or {}).get("Sub-events") or []:
        ref = se.get("source_reference") if isinstance(se, dict) else None
        if isinstance(ref, dict) and ref.get("kind") and se.get("Sub-eventID"):
            out[se["Sub-eventID"]] = ref["kind"]
    return out


def _observe_written(
    notes_file: Path, rows: List[Dict[str, Any]], written: int
) -> None:
    """OBSERV: footnotes covered, by kind, with bibliography links; error when a pointer was refused."""
    kinds: Dict[str, int] = {}
    for r in rows:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    observe(
        "footnote_notes",
        "written",
        status="ok" if written == len(rows) else "error",
        file=notes_file.name,
        notes=len(rows),
        pointers=written,
        with_bibliography=sum(1 for r in rows if r["bib_ids"]),
        citation=kinds.get("citation", 0),
        prose=kinds.get("prose", 0),
        hybrid=kinds.get("hybrid", 0),
        note=(
            ""
            if written == len(rows)
            else "pointer records were refused by the schema guard "
            "(see the update_refused alert); fix the record shape and re-run Phase 2"
        ),
    )


# ----------------------------------------------------------------- Phase 3: confirm before relocation


def confirm_note(
    output_root: Path,
    book: str,
    chapter: str,
    number: Any,
    bib_id: str,
    ref_type: str = "footnote",
    note_id: str = "",
) -> bool:
    """Phase 3 relocation of a ``not_citation`` bibliography record: confirm the footnote's notes
    sub-event holds the FULL note text (rebuilding the chapter's notes when it is missing), then drop
    the misfiled record's id from the note and its pointer (kind becomes ``prose`` when no
    bibliography record is left). The note is found by ``note_id`` (the mention's ``NoteSubEventID``)
    else by (``ref_type``, number). True when the note is confirmed and BOTH records are updated;
    False keeps the bibliography record (the caller must not delete it), also for a ``book`` /
    ``chapter`` that is no safe file name (mention fields are data, never a path)."""
    from src.extraction.footnote_sub_events import note_key as _key
    from src.utils.file_lock import locked_json
    from src.utils.quote_match import base_note

    base = _key(base_note(number)[0] or number)
    root = Path(output_root)
    event_file = _chapter_event_file(root, book, chapter)
    if event_file is None:
        return False
    notes_file = notes_event_path(event_file)
    want = (str(ref_type or "footnote"), base)
    if (
        not _note_present(notes_file, want, note_id)
        and write_chapter_notes(event_file, root) is None
    ):
        return False
    with locked_json(notes_file) as (data, save):
        sub = _find_note(data, want, note_id)
        if sub is None or not _has_text(sub):
            return False
        confirmed_id = sub["Sub-eventID"]
        if not _drop_pointer_bib(root, confirmed_id, bib_id):
            return False  # the pointer was not saved: keep the bibliography record
        _drop_bib_id(sub["source_reference"], bib_id)
        return bool(save(data))


def _safe_segment(value: Any) -> bool:
    """A book slug / chapter stem that is one plain file-name segment."""
    from src.ingestion.book_slug import is_safe_slug

    return isinstance(value, str) and ".." not in value and is_safe_slug(value)


def _chapter_event_file(root: Path, book: str, chapter: str) -> Optional[Path]:
    """``<root>/content/<book>/<chapter>-event.json`` when it exists and lies under ``root/content``
    (``book`` / ``chapter`` come from a stored mention: a separator, ``..`` or NUL is refused and
    alerted)."""
    base = (root / "content").resolve()
    f = (
        base / str(book) / f"{chapter}-event.json"
        if _safe_segment(book) and _safe_segment(chapter)
        else None
    )
    if f is None or not f.resolve().is_relative_to(base):
        observe_error(
            "footnote_notes",
            "unsafe_chapter_reference",
            note="a bibliography mention names a book or chapter that is not a plain file name, so "
            "its record was not relocated; inspect the record's mentions and repair or remove "
            "the bad value",
            book=str(book)[:60],
            chapter=str(chapter)[:60],
        )
        return None
    return f if f.is_file() else None


def _note_subs(data: Any) -> List[Dict[str, Any]]:
    """The notes-event's sub-events that carry a ``source_reference``."""
    return [
        se
        for se in ((data or {}).get("Event") or {}).get("Sub-events") or []
        if isinstance(se, dict) and isinstance(se.get("source_reference"), dict)
    ]


def _find_note(
    data: Any, want: Tuple[str, str], note_id: str = ""
) -> Optional[Dict[str, Any]]:
    """The notes-event sub-event with id ``note_id``, else the first of (ref_type, number) ``want``."""
    subs = _note_subs(data)
    by_id = [se for se in subs if note_id and se.get("Sub-eventID") == note_id]
    by_number = [se for se in subs if _ref_of(se) == want]
    found = by_id or by_number
    return found[0] if found else None


def _ref_of(se: Dict[str, Any]) -> Tuple[str, str]:
    ref = se["source_reference"]
    return ref.get("reference_type"), note_key(ref.get("reference_number"))


def _note_present(notes_file: Path, want: Tuple[str, str], note_id: str = "") -> bool:
    data = _read(notes_file) if notes_file.exists() else None
    sub = _find_note(data, want, note_id)
    return sub is not None and _has_text(sub)


def _has_text(sub: Dict[str, Any]) -> bool:
    return any(
        str(t or "").strip() for t in (sub.get("Sub-event_fulltext") or {}).values()
    )


def _drop_bib_id(ref: Dict[str, Any], bib_id: str) -> None:
    ids = [i for i in ref.get("BibliographyIDs") or [] if i != bib_id]
    ref["BibliographyIDs"] = ids
    ref["BibliographyID"] = ids[0] if ids else None
    if not ids:  # no citation left: the note is narrative only
        ref["kind"] = "prose"


def _drop_pointer_bib(root: Path, note_id: str, bib_id: str) -> bool:
    """Drop ``bib_id`` from a note's pointer record. False when the pointer could not be saved (the
    schema guard refused it); a note with no pointer file has nothing to update."""
    from src.utils.file_lock import locked_json

    path = pointer_path(root, note_id)
    if not path.exists():
        return True
    with locked_json(path) as (rec, save):
        if not rec:
            return True
        rec["BibliographyIDs"] = [
            i for i in rec.get("BibliographyIDs") or [] if i != bib_id
        ]
        if not rec["BibliographyIDs"]:  # no citation left: the note is narrative only
            rec["kind"] = "prose"
        return bool(save(rec))


def notes_events_of(parsed_files: Iterable[Path]) -> List[Path]:
    """The existing ``<chapter>-notes-event.json`` beside each parsed chapter file."""
    out = []
    for pf in parsed_files:
        f = pf.with_name(pf.name.replace("-parsed.json", "-notes-event.json"))
        if f.is_file():
            out.append(f)
    return sorted(out)


def _listed(parsed: Dict[str, Any], key: str) -> List[Any]:
    listed = parsed.get(key)
    return listed if isinstance(listed, list) else []


def _has_owned_notes(parsed_file: Path) -> bool:
    """True when the parsed file lists at least one note it owns (see ``owned_note_filter``)."""
    from src.utils.json_io import read_json

    parsed = read_json(
        parsed_file, default=None, on_corrupt="alert", scope="footnote_notes"
    )
    if not isinstance(parsed, dict):
        return False
    owned = owned_note_filter(parsed, parsed_file)
    return any(
        isinstance(n, dict) and owned(n)
        for key in ("footnotes", "endnotes")
        for n in _listed(parsed, key)
    )


def observe_unwritten_notes(parsed_files: Iterable[Path], reason: str) -> int:
    """OBSERV warning (once per run): parsed files that list notes but have no notes-event beside
    them - ``reason`` says why none was written (supplemental disabled / optional pass skipped).
    Returns how many files."""
    missing = [
        pf
        for pf in sorted(parsed_files)
        if not pf.with_name(
            pf.name.replace("-parsed.json", "-notes-event.json")
        ).is_file()
        and _has_owned_notes(pf)
    ]
    if missing:
        observe_warn_counted(
            "footnote_notes",
            "notes_not_written",
            key=("run",),
            note="footnotes exist but the notes were not written ("
            + reason
            + "): enable "
            "supplemental_material / run the optional pass, then re-run Phase 2",
            files=len(missing),
            first=missing[0].name,
        )
    return len(missing)


def _notes_paragraphs(event: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The notes-event's footnotes as parsed "paragraphs": the number of each ``Sub-event_fulltext``
    key and its text."""
    from src.utils.paragraph_numbers import paragraph_number

    paragraphs = []
    for se in event.get("Sub-events") or []:
        for key, text in (se.get("Sub-event_fulltext") or {}).items():
            n = paragraph_number(key)
            if n is not None and str(text or "").strip():
                paragraphs.append({"absolute_number": n, "text": str(text)})
    return paragraphs


def notes_parsed(notes_file: Path) -> Optional[Dict[str, Any]]:
    """A synthetic parsed chapter for the entity extractors: each footnote is a "paragraph" with
    the number its ``Sub-event_fulltext`` key carries, so the window machinery (``windows``) asks
    about the notes' text and attributes every answer to the footnote's own sub-event.
    """
    data = _read(notes_file)
    event = (data or {}).get("Event")
    if not isinstance(event, dict):
        return None
    name = notes_file.name.replace("-notes-event.json", "-parsed.json")
    parsed = _read(notes_file.with_name(name)) or {}
    return {
        "book": event.get("book") or parsed.get("book", ""),
        "author": event.get("author") or parsed.get("author", ""),
        "series": event.get("series") or parsed.get("series", ""),
        "chapter_number": parsed.get("chapter_number"),
        "chapter_title": parsed.get("chapter_title", ""),
        "section_id": notes_section(file_stem(notes_file)),
        "paragraphs": _notes_paragraphs(event),
    }
