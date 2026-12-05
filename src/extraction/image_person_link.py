"""Link document photos to the PersonIDs they depict (M3, multimodal epic).

M2 captured figure captions onto parsed images (``Image.caption``), e.g. "ALLIED INVASION CHIEFS.
Left to right: General Bradley, Admiral Ramsay, ...". This module closes the richest multimodal
loss: it resolves those depicted names to EXISTING PersonIDs (via the people name-index) and writes
a document-sourced entry into each person's ``images[]`` — so a named person is linked to the photo
that depicts them.

Design (reuse-first, caption-driven):
  parsed image + caption -> parse_caption_person_names -> resolve name -> PersonID (people index,
  full-name then surname) -> append {url, title=caption, source="document:<book>"} to people.images[]
  via the central guarded writer (schema-validated). No new vision call is made (cost): an
  image already classified "map"/"diagram" by an earlier step (its own ``classification`` field) is
  skipped; otherwise the caption's parsed names are the signal.

Pure of side effects beyond the people.images[] writes; fail-safe (never raises into the pipeline).
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.extraction.caption_names import parse_caption_person_names
from src.utils.text_utils import normalize_name

logger = logging.getLogger(__name__)

from src.utils.observe import (  # noqa: E402
    observe,
    observe_warn,
    observe_warn_counted,
)


def _build_people_index(people_dir: Path) -> Tuple[Dict[str, Path], Dict[str, Path]]:
    """(full-name -> file, surname -> file) indexes over existing people records. A key maps only
    when UNAMBIGUOUS: shared by >1 DISTINCT person (different PersonID) it is dropped to avoid
    mislinking. Several records of ONE person (same PersonID, e.g. merged duplicates) are not
    ambiguous. Fail-safe.
    """
    full_ids: Dict[str, set] = {}
    surname_ids: Dict[str, set] = {}
    full: Dict[str, Path] = {}
    surname: Dict[str, Path] = {}
    try:
        for pf in sorted(people_dir.glob("*.json")):
            norm, ident = _read_person_norm_name(pf)
            if not norm:
                continue
            ident = ident or pf.name  # no PersonID: the file is its own identity
            last = norm.split()[-1]
            for ids, idx, key in ((full_ids, full, norm), (surname_ids, surname, last)):
                ids.setdefault(key, set()).add(ident)
                idx.setdefault(key, pf)
    except Exception as e:  # noqa: BLE001
        observe_warn(
            "image_person",
            "people_index_failed",
            note="the people directory could not be indexed so no photo was linked to a "
            "person; check the directory and re-run the image-person step",
            err=type(e).__name__,
            detail=str(e)[:120],
        )
        return {}, {}
    full = {k: v for k, v in full.items() if len(full_ids[k]) == 1}
    surname = {k: v for k, v in surname.items() if len(surname_ids[k]) == 1}
    return full, surname


def _read_person_norm_name(pf: Path) -> Tuple[str, str]:
    """(normalized name, PersonID or "") from a person record file, or ("", "") (skip
    index/report/non-dict/no-name)."""
    if pf.name in ("index.json", "duplicate_report.json"):
        return "", ""
    try:
        rec = json.loads(pf.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        observe_warn_counted(
            "image_person",
            "person_unreadable",
            key=(type(e).__name__,),
            note="a people record could not be read, so photos are not linked to that person; "
            "repair the file and re-run the image-person step",
            file=pf.name,
            err=type(e).__name__,
        )
        return "", ""
    name = rec.get("name") if isinstance(rec, dict) else None
    if not isinstance(name, str) or not name.strip():
        return "", ""
    norm = normalize_name(name)
    if not (norm and norm.split()):
        return "", ""
    pid = rec.get("PersonID")
    return norm, pid if isinstance(pid, str) else ""


def _resolve_person_file(
    name: str, full: Dict[str, Path], surname: Dict[str, Path]
) -> Optional[Path]:
    """Resolve a caption name to an existing person file: exact normalized full-name match first;
    the UNAMBIGUOUS surname fallback applies ONLY to a bare one-token caption ("Bradley" ->
    "Omar Bradley"). A multi-token caption must match the full name ("John Bradley" never
    resolves to "Omar Bradley"). None if no confident match."""
    norm = normalize_name(name)
    if not norm:
        return None
    if norm in full:
        return full[norm]
    toks = norm.split()
    if len(toks) == 1:
        return surname.get(toks[0])
    return None


def link_images_to_people(
    parsed_docs: List[Dict[str, Any]],
    people_dir: Path,
    *,
    grok_client: Any = None,  # unused (no vision call is made); phase3_enrich_data still passes it, so kept
) -> Dict[str, int]:
    """For each parsed doc's captioned images, link depicted people to their PersonID by appending a
    document-sourced entry to people.images[]. Returns a summary. Fail-safe; OBSERV image_person.*.
    """
    summary = {"images": 0, "people_photos": 0, "names": 0, "linked": 0, "skipped": 0}
    full, surname = _build_people_index(people_dir)
    if not full:
        observe(
            "image_person",
            "summary",
            status="ok",
            people_index="0",
            note="nothing to link against",
        )
        return summary
    # CRITICAL provenance: map book -> SourceSectionID ULID so every link is ULID-attributed
    # (reuses the M5 index builder; people_dir.parent is the run output dir holding source_section/).
    from src.extraction.image_place_link import _build_book_section_index

    book_to_section = _build_book_section_index(people_dir.parent)
    for doc in parsed_docs:
        if isinstance(doc, dict):
            _link_doc_images(doc, full, surname, book_to_section, summary)
    observe(
        "image_person",
        "summary",
        status="ok",
        images=summary["images"],
        people_photos=summary["people_photos"],
        names=summary["names"],
        linked=summary["linked"],
        skipped=summary["skipped"],
    )
    return summary


def _link_doc_images(
    doc: Dict[str, Any],
    full: Dict[str, Path],
    surname: Dict[str, Path],
    book_to_section: Dict[str, str],
    summary: Dict[str, int],
) -> None:
    """Iterate one parsed doc's captioned images and link each (mutates ``summary``)."""
    book = str(doc.get("book", ""))
    section_id = book_to_section.get(book.strip().lower()) if book else None
    for img in doc.get("images") or []:
        if not isinstance(img, dict):
            continue
        caption = (img.get("caption") or "").strip()
        url = (img.get("url") or "").strip()
        if not caption or not url:
            continue
        summary["images"] += 1
        _link_one_image(img, caption, url, book, section_id, full, surname, summary)


_NON_PEOPLE_CLASSES = frozenset({"map", "diagram"})


def _is_people_photo(img: Dict[str, Any]) -> bool:
    """False only when an EARLIER step already classified this image as a map/diagram: images.py
    writes ``vision_classification`` (the vision verdict) and ``content_type`` (the map/image
    decision) on each parsed image. No vision call is made here: the caption's parsed names are
    the signal otherwise, so an unclassified image is treated as a people photo."""
    for field in ("vision_classification", "content_type"):
        if str(img.get(field) or "").strip().lower() in _NON_PEOPLE_CLASSES:
            return False
    return True


def _link_one_image(
    img: Dict[str, Any],
    caption: str,
    url: str,
    book: str,
    section_id: Optional[str],
    full: Dict[str, Path],
    surname: Dict[str, Path],
    summary: Dict[str, int],
) -> None:
    """Resolve depicted names in one image's caption and link the image into each person. Fail-safe."""
    try:
        names = parse_caption_person_names(caption)
        if not names:
            observe(
                "image_person",
                "no_names",
                status="ok",
                url=url,
            )
            return
        if not _is_people_photo(img):
            summary["skipped"] += 1
            observe(
                "image_person",
                "skipped",
                status="ok",
                reason="not_people_photo",
                url=url,
            )
            return
        summary["people_photos"] += 1
        summary["names"] += len(names)
        for name in names:
            pf = _resolve_person_file(name, full, surname)
            if pf is None:
                summary["skipped"] += 1
                observe(
                    "image_person",
                    "unresolved",
                    status="ok",
                    name=name,
                    book=book,
                )
                continue
            if _append_person_image(pf, url, caption, book, section_id):
                summary["linked"] += 1
            else:
                summary["skipped"] += 1
    except Exception as e:  # noqa: BLE001 - linking must never crash the pipeline
        observe_warn(
            "image_person",
            "error",
            reason=str(e)[:120],
            note="linking one image failed and it was skipped; check the image and people "
            "records and re-run the image-person step",
            url=url,
        )


def _append_person_image(
    person_file: Path,
    url: str,
    caption: str,
    book: str,
    source_section_id: Optional[str] = None,
) -> bool:
    """Append a document-sourced image entry to a person's images[]
    (``_entity_common.append_entity_image``). Fail-safe; True iff written."""
    from src.extraction._entity_common import append_entity_image

    try:
        return append_entity_image(
            person_file, "image_person", url, caption, book, source_section_id
        )
    except Exception as e:  # noqa: BLE001
        observe_warn(
            "image_person",
            "append_failed",
            note="an image was not added to its person record, so the person lacks that "
            "image; check the people directory and re-run the image-person step",
            file=person_file.name,
            err=type(e).__name__,
        )
        return False
