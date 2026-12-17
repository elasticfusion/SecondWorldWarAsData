"""Read-only dry run of the paragraph rejoin (src/ingestion/paragraph_join) over parsed chapters.

    python scripts/paragraph_join_dryrun.py SRC_DIR OUT_DIR

Reads every ``*full-parsed.json`` in SRC_DIR (never modified), applies the join, writes the result
to OUT_DIR and prints per chapter: joins, skipped (too many blocks), paragraphs ending
mid-sentence before/after, and example joins.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent)
)  # run from anywhere: repo root

from src.ingestion.paragraph_join import ends_mid_sentence, is_head, join_paragraphs
from src.models import Footnote, Image, Map, MarkdownDocument, PageMarker, Paragraph
from src.utils.observe import observe, observe_warn


def _rows(model, rows) -> list:
    """``model`` built from each JSON row, ignoring keys it has no field for."""
    fields = model.__dataclass_fields__
    return [model(**{k: v for k, v in r.items() if k in fields}) for r in rows or []]


def to_document(data: Dict[str, Any]) -> MarkdownDocument:
    """The parsed JSON of one chapter as the document the join works on."""
    doc = MarkdownDocument(
        book=data.get("book", ""),
        chapter_number=data.get("chapter_number") or 0,
        chapter_title=data.get("chapter_title", ""),
        section_id=data.get("section_id") or "",
        author="",
        series="",
        license="",
    )
    doc.paragraphs = _rows(Paragraph, data["paragraphs"])
    doc.images = _rows(Image, data.get("images"))
    doc.footnotes = _rows(Footnote, data.get("footnotes"))
    doc.maps = _rows(Map, data.get("maps"))
    doc.page_markers = _rows(PageMarker, data.get("page_markers"))
    return doc


def apply_to_json(data: Dict[str, Any]):
    """(joined parsed JSON, JoinLog): ``data`` itself is not modified."""
    doc = to_document(data)
    log = join_paragraphs(doc)
    out = dict(data)
    out["paragraphs"] = [_paragraph_json(p) for p in doc.paragraphs]
    out["images"] = [i.to_dict() for i in doc.images]
    out["footnotes"] = [f.to_dict() for f in doc.footnotes]
    out["maps"] = [
        {
            **orig,
            "paragraph_number": m.paragraph_number,
            "references": m.references,
        }
        for orig, m in zip(data.get("maps") or [], doc.maps)
    ]
    out["page_markers"] = [
        {
            "page_number": pm.page_number,
            "paragraph_number": pm.paragraph_number,
            "marker_type": pm.marker_type,
        }
        for pm in doc.page_markers
    ]
    return out, log


def _paragraph_json(p: Paragraph) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "absolute_number": p.absolute_number,
        "text": p.text,
        "page_number": p.page_number,
    }
    if p.page_end is not None:
        out["page_end"] = p.page_end
    if p.page_numbers:
        out["page_numbers"] = p.page_numbers
    out.update(section_id=p.section_id, source_file=p.source_file)
    for key in ("is_quote", "quote_attribution", "translated_from"):
        if getattr(p, key):
            out[key] = getattr(p, key)
    return out


def _heads(doc: MarkdownDocument) -> int:
    """Paragraphs that are prose ending mid-sentence (the ones the join can act on)."""
    return sum(1 for p in doc.paragraphs if is_head(p, set()))


def _mid(paragraphs: List[dict]) -> int:
    return sum(1 for p in paragraphs if ends_mid_sentence(p["text"]))


def _one_file(f: Path, dest: Path) -> List[int]:
    """Join one parsed chapter, write it to ``dest`` and print its line; [joins, too_many,
    mid_before, mid_after]."""
    data = json.loads(f.read_text(encoding="utf-8"))
    before = _mid(data["paragraphs"])
    heads_before = _heads(to_document(data))
    out, log = apply_to_json(data)
    after = _mid(out["paragraphs"])
    heads_after = _heads(to_document(out))
    (dest / f.name).write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"{f.name}: joins={log.joins} skipped_too_many={len(log.skipped_too_many)} "
        f"glued_label={len(log.glued_label)} hyphen_unsafe={len(log.hyphen_unsafe)} "
        f"attribution_differs={len(log.attribution_differs)} "
        f"mid_sentence {before}->{after} (prose heads {heads_before}->{heads_after})"
    )
    for head_end, tail_start in log.examples[:10]:
        print(f"    ...{head_end!r} + {tail_start!r}...")
    return [log.joins, len(log.skipped_too_many), before, after]


def main(src: Path, dest: Path) -> int:
    if dest.resolve() == src.resolve():
        print(
            f"refusing: OUT_DIR {dest} is SRC_DIR; the source files are never overwritten",
            file=sys.stderr,
        )
        return 2
    dest.mkdir(parents=True, exist_ok=True)
    totals = [0, 0, 0, 0]
    skipped: List[str] = []
    for f in sorted(src.glob("*full-parsed.json")):
        try:
            counts = _one_file(f, dest)
        except (KeyError, ValueError, RecursionError) as e:
            skipped.append(f.name)
            print(f"SKIPPED {f.name}: {type(e).__name__}: {str(e)[:120]}")
            observe_warn(
                "paragraph_join_dryrun",
                "file_skipped",
                file=f.name,
                error=type(e).__name__,
                note="not a parsed chapter (or malformed); nothing was written for it - "
                "re-run phase 1 for it or remove it from SRC_DIR",
            )
            continue
        totals = [t + c for t, c in zip(totals, counts)]
    observe(
        "paragraph_join_dryrun",
        "total",
        status="warn" if skipped else "ok",
        joins=totals[0],
        skipped_too_many=totals[1],
        mid_before=totals[2],
        mid_after=totals[3],
        files_skipped=len(skipped),
    )
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(
            "usage: paragraph_join_dryrun.py SRC_DIR OUT_DIR  (SRC_DIR read-only; OUT_DIR new)"
        )
    sys.exit(main(Path(sys.argv[1]), Path(sys.argv[2])))
